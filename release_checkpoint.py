#!/usr/bin/env python3
"""Checkpoint and resume the publish half of release.yml (issue #8, E15).

Everything after the ~35-minute export (changelog, metadata, intent, draft,
upload, read-back, publish, dispatch) used to have one remedy when it failed: a
full re-run that restored, indexed, exported and compressed again, under a new
tag.  On that failure path only, release.yml now saves the release inputs it
had already produced, with their digests, as a `release-checkpoint-<run>-<attempt>`
Actions artifact; publish-recovery.yml resumes from it.  The happy path saves
nothing.

Subcommands:

  create         (release.yml, failure path) hard-link the produced inputs into
                 a directory and describe them in checkpoint.json
  inspect-run    (recovery) prove, from the Actions API and not from the
                 artifact, that the run is a failed release.yml run of this
                 repository whose export succeeded and whose publish did not
  verify         (recovery) check checkpoint.json against that run and every
                 file against its size and sha256, then move the reusable
                 inputs into the workspace
  check-head     (recovery) require the freshly resolved chain head to be
                 byte-for-byte the previous release the run had resolved
  prepare-release (recovery) read what exists under the tag before writing:
                 refuse on a published release, a stray tag or an ambiguous
                 state; delete this run's own unpublished draft

Every refusal exits non-zero with a message saying why; none of them writes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from release_contract import TAG_RE, ContractError, canonical_bytes, parse_json_bytes, sha256_file


SCHEMA_VERSION = 1
KIND = "sefaria-release-publish-checkpoint"
CHECKPOINT_NAME = "checkpoint.json"
WORKFLOW_PATH = ".github/workflows/release.yml"
JOB_NAME = "export_release"
ARTIFACT_PREFIX = "release-checkpoint"
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
INTENT_RE = re.compile(r"^downstream-intent-([0-9a-f]{64})\.json$")
ORCHESTRATION_RE = re.compile(r"^weekly:[1-9][0-9]*:[1-9][0-9]*$")
SINGLE_ARCHIVE_RE = re.compile(r"^sefaria-exports-[^/]+\.tar\.zst$")
PART_ARCHIVE_RE = re.compile(r"^sefaria-exports-[^/]+\.tar\.zst\.part-[0-9]+$")

# The release.yml step names the recovery reads back through the Actions API.
# Renaming one of them in release.yml without updating this table makes every
# recovery refuse (test_release_checkpoint checks they exist in release.yml).
EXPORT_STEP = "Run export pipeline via Docker Compose"
COLLECT_STEP = "Collect required release inputs"
PUBLISH_STEP = "Publish verified release last"
CHECKPOINT_UPLOAD_STEP = "Upload the publish checkpoint"
RUN_NAME_PREFIX = "Sefaria immutable export orchestration="

# Steps whose outcome is recorded; `completed` is derived from three of them.
OUTCOME_STEPS = ("export", "collect", "changelog", "metadata", "downstream_intent",
                 "upload", "verify", "publish")
OUTCOMES = {"success", "failure", "cancelled", "skipped"}

# Produced by 22_generate_changelog.sh; prev_titles.json only with a previous
# release (the script removes it and moves the downloaded copy in place).
CHANGELOG_FILES = ("changelog_diff.json", "CHANGELOG.md", "forum_changelog_diff.json",
                   "RELEASE_NOTES.md")
PREVIOUS_TITLES = "prev_titles.json"
RESOLUTION = "previous-resolution.json"
PREVIOUS_METADATA = "previous-release/release_metadata.json"
METADATA = "release_metadata.json"

# What the recovery moves back into its workspace and consumes as-is.  The
# metadata, the intent and the previous-release copies stay in the checkpoint
# directory: the recovery rebuilds or re-resolves each of them and requires
# the result to equal these bytes.
REUSED_GROUPS = ("archive", "inputs", "changelog")


class CheckpointError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# File set
# --------------------------------------------------------------------------

def archive_parts(directory: Path) -> list[str]:
    """The same selection as release.yml's metadata step: split parts if there
    are any, otherwise the single archive."""
    names = sorted((p.name for p in directory.iterdir() if p.is_file()), key=os.fsencode)
    parts = [n for n in names if PART_ARCHIVE_RE.fullmatch(n)]
    if not parts:
        parts = [n for n in names if SINGLE_ARCHIVE_RE.fullmatch(n)]
    if not parts:
        raise CheckpointError("no sefaria-exports-*.tar.zst archive in the workspace")
    return parts


def expected_groups(checkpoint: dict, parts: list[str]) -> dict[str, list[str]]:
    """Relative path of every file a checkpoint with these facts must hold."""
    is_initial = checkpoint["is_initial"]
    completed = checkpoint["completed"]
    groups = {
        "archive": list(parts),
        "inputs": ["manifest.txt", "titles.json"],
        "resolution": [RESOLUTION] + ([] if is_initial else [PREVIOUS_METADATA]),
        "changelog": [],
        "metadata": [],
        "intent": [],
    }
    if completed["changelog"]:
        groups["changelog"] = list(CHANGELOG_FILES) + ([] if is_initial else [PREVIOUS_TITLES])
    if completed["metadata"]:
        groups["metadata"] = [METADATA]
    if completed["downstream_intent"]:
        groups["intent"] = [checkpoint["intent_asset"]]
    return groups


def describe(path: Path) -> dict:
    if not path.is_file() or path.is_symlink():
        raise CheckpointError(f"not a regular file: {path}")
    return {"size": path.stat().st_size, "sha256": sha256_file(path)}


# --------------------------------------------------------------------------
# create
# --------------------------------------------------------------------------

def parse_outcomes(pairs: list[str]) -> dict[str, str]:
    outcomes = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or name not in OUTCOME_STEPS or name in outcomes:
            raise CheckpointError(f"invalid --outcome {pair!r}")
        # A step that never ran did not complete, whatever GitHub renders for
        # it; an empty value is recorded as `skipped` rather than rejected,
        # because a rejection here would lose the checkpoint itself.
        value = value or "skipped"
        if value not in OUTCOMES:
            raise CheckpointError(f"invalid outcome {pair!r}")
        outcomes[name] = value
    if set(outcomes) != set(OUTCOME_STEPS):
        raise CheckpointError(f"--outcome must name exactly {', '.join(OUTCOME_STEPS)}")
    return outcomes


def parse_bool(value: str, field: str) -> bool:
    if value not in ("true", "false"):
        raise CheckpointError(f"{field} must be true or false, got {value!r}")
    return value == "true"


def link_or_copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Same filesystem on the runner: a hard link costs no disk and no time
        # for the ~1 GB archive.
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)


def create(args: argparse.Namespace) -> int:
    workspace = Path(args.workspace)
    out = Path(args.dir)
    if out.exists() or out.is_symlink():
        raise CheckpointError(f"refusing to reuse an existing checkpoint directory: {out}")
    outcomes = parse_outcomes(args.outcome)
    if outcomes["export"] != "success" or outcomes["collect"] != "success":
        raise CheckpointError("no checkpoint without a successful export and collect")
    if outcomes["publish"] == "success":
        raise CheckpointError("the release was published; recovery belongs to the reconciler")
    if not TAG_RE.fullmatch(args.tag) or not args.tag.endswith(f"-{args.run_id}-{args.run_attempt}"):
        raise CheckpointError(f"tag {args.tag!r} is not this run's immutable tag")
    if not SHA1_RE.fullmatch(args.target_sha):
        raise CheckpointError("target sha must be a full lowercase commit")
    if args.orchestration_id and not ORCHESTRATION_RE.fullmatch(args.orchestration_id):
        raise CheckpointError("invalid orchestration id")
    is_initial = parse_bool(args.is_initial, "is_initial")
    if is_initial:
        if args.previous_tag or args.previous_metadata_sha256:
            raise CheckpointError("an initial baseline has no previous release")
        previous = None
    else:
        if not TAG_RE.fullmatch(args.previous_tag) or not SHA256_RE.fullmatch(args.previous_metadata_sha256):
            raise CheckpointError("previous tag and metadata sha are required after the baseline")
        previous = {"tag": args.previous_tag, "metadata_sha256": args.previous_metadata_sha256}
    completed = {
        "changelog": outcomes["changelog"] == "success",
        "metadata": outcomes["metadata"] == "success",
        "downstream_intent": outcomes["downstream_intent"] == "success",
    }
    intent_asset = args.intent_asset if completed["downstream_intent"] else ""
    if completed["downstream_intent"] and not INTENT_RE.fullmatch(intent_asset):
        raise CheckpointError("the intent step succeeded without a valid asset name")
    checkpoint = {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND,
        "repository": args.repo,
        "workflow": WORKFLOW_PATH,
        "run_id": args.run_id,
        "run_attempt": args.run_attempt,
        "tag": args.tag,
        "target_sha": args.target_sha,
        "is_initial": is_initial,
        "previous": previous,
        "post_to_forum": parse_bool(args.post_to_forum, "post_to_forum"),
        "orchestration_id": args.orchestration_id,
        "step_outcomes": outcomes,
        "completed": completed,
        "metadata_sha256": "",
        "intent_asset": intent_asset,
        "files": [],
    }
    groups = expected_groups(checkpoint, archive_parts(workspace))
    files = []
    for group in groups.values():
        for relative in group:
            source = workspace / relative
            files.append({"path": relative, **describe(source)})
    by_path = {f["path"]: f for f in files}
    if completed["metadata"]:
        checkpoint["metadata_sha256"] = by_path[METADATA]["sha256"]
    if not is_initial and by_path[PREVIOUS_METADATA]["sha256"] != previous["metadata_sha256"]:
        raise CheckpointError("previous-release/release_metadata.json differs from the resolved previous")
    out.mkdir(parents=True)
    for entry in files:
        link_or_copy(workspace / entry["path"], out / entry["path"])
    checkpoint["files"] = sorted(files, key=lambda f: os.fsencode(f["path"]))
    # What is uploaded is what is recorded: a hard link is the same inode;
    # a copy (other filesystem) is hashed again.
    for entry in checkpoint["files"]:
        if os.path.samefile(workspace / entry["path"], out / entry["path"]):
            continue
        if describe(out / entry["path"]) != {"size": entry["size"], "sha256": entry["sha256"]}:
            raise CheckpointError(f"checkpoint copy differs from its source: {entry['path']}")
    (out / CHECKPOINT_NAME).write_bytes(canonical_bytes(checkpoint))
    total = sum(f["size"] for f in files)
    print(f"checkpoint: {len(files)} files, {total} bytes, completed={completed}", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------
# verify
# --------------------------------------------------------------------------

CHECKPOINT_KEYS = {
    "schema_version", "kind", "repository", "workflow", "run_id", "run_attempt", "tag",
    "target_sha", "is_initial", "previous", "post_to_forum", "orchestration_id",
    "step_outcomes", "completed", "metadata_sha256", "intent_asset", "files",
}


def load_checkpoint(directory: Path) -> dict:
    path = directory / CHECKPOINT_NAME
    if not path.is_file() or path.is_symlink():
        raise CheckpointError(f"{path} is missing")
    data = path.read_bytes()
    try:
        value = parse_json_bytes(data, path)
    except ContractError as exc:
        raise CheckpointError(str(exc)) from exc
    if not isinstance(value, dict) or set(value) != CHECKPOINT_KEYS:
        raise CheckpointError("checkpoint.json has unexpected keys")
    if data != canonical_bytes(value):
        raise CheckpointError("checkpoint.json is not canonical")
    return value


def is_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


def validate_checkpoint(cp: dict, repo: str, run_id: int, run_attempt: int,
                        target_sha: str, display_title: str) -> None:
    if cp["schema_version"] != SCHEMA_VERSION or type(cp["schema_version"]) is not int:
        raise CheckpointError("unsupported checkpoint schema_version")
    if cp["kind"] != KIND or cp["workflow"] != WORKFLOW_PATH:
        raise CheckpointError("not a release.yml publish checkpoint")
    if cp["repository"] != repo:
        raise CheckpointError(f"checkpoint belongs to {cp['repository']!r}, not {repo!r}")
    if not is_int(cp["run_id"]) or not is_int(cp["run_attempt"]):
        raise CheckpointError("checkpoint run identity is invalid")
    if (cp["run_id"], cp["run_attempt"]) != (run_id, run_attempt):
        raise CheckpointError(
            f"checkpoint is for run {cp['run_id']} attempt {cp['run_attempt']}, "
            f"not run {run_id} attempt {run_attempt}")
    tag = cp["tag"]
    if not isinstance(tag, str) or not TAG_RE.fullmatch(tag) or not tag.endswith(f"-{run_id}-{run_attempt}"):
        raise CheckpointError(f"checkpoint tag {tag!r} is not run {run_id} attempt {run_attempt}'s tag")
    if cp["target_sha"] != target_sha or not SHA1_RE.fullmatch(target_sha):
        raise CheckpointError("checkpoint target differs from the run's head commit")
    if not isinstance(cp["is_initial"], bool) or not isinstance(cp["post_to_forum"], bool):
        raise CheckpointError("checkpoint flags must be booleans")
    previous = cp["previous"]
    if cp["is_initial"]:
        if previous is not None:
            raise CheckpointError("an initial baseline checkpoint has a previous release")
    elif (not isinstance(previous, dict) or set(previous) != {"tag", "metadata_sha256"}
          or not isinstance(previous["tag"], str) or not TAG_RE.fullmatch(previous["tag"])
          or not isinstance(previous["metadata_sha256"], str)
          or not SHA256_RE.fullmatch(previous["metadata_sha256"])):
        raise CheckpointError("checkpoint previous release is invalid")
    orchestration = cp["orchestration_id"]
    if not isinstance(orchestration, str) or (orchestration and not ORCHESTRATION_RE.fullmatch(orchestration)):
        raise CheckpointError("checkpoint orchestration id is invalid")
    # The run name is GitHub's record of the dispatch input, independent of
    # the artifact.  release.yml: `Sefaria immutable export orchestration=`
    # followed by the id, or `standalone:<run>:<attempt>`.
    expected_title = RUN_NAME_PREFIX + (orchestration or f"standalone:{run_id}:")
    if orchestration and display_title != expected_title:
        raise CheckpointError(f"run name {display_title!r} does not carry orchestration {orchestration!r}")
    if not orchestration and not display_title.startswith(expected_title):
        raise CheckpointError(f"run name {display_title!r} is not a standalone export of run {run_id}")
    outcomes = cp["step_outcomes"]
    if not isinstance(outcomes, dict) or set(outcomes) != set(OUTCOME_STEPS) or not set(outcomes.values()) <= OUTCOMES:
        raise CheckpointError("checkpoint step outcomes are invalid")
    if outcomes["export"] != "success" or outcomes["collect"] != "success" or outcomes["publish"] == "success":
        raise CheckpointError("checkpoint step outcomes do not describe a resumable failure")
    completed = cp["completed"]
    expected_completed = {
        "changelog": outcomes["changelog"] == "success",
        "metadata": outcomes["metadata"] == "success",
        "downstream_intent": outcomes["downstream_intent"] == "success",
    }
    if completed != expected_completed:
        raise CheckpointError("checkpoint completed steps differ from their outcomes")
    if completed["metadata"] and not completed["changelog"]:
        raise CheckpointError("metadata cannot precede its changelog")
    if completed["downstream_intent"] and (cp["is_initial"] or not completed["metadata"]):
        raise CheckpointError("an intent needs metadata and a previous release")
    intent = cp["intent_asset"]
    if completed["downstream_intent"]:
        match = INTENT_RE.fullmatch(intent) if isinstance(intent, str) else None
        if match is None or match.group(1) != cp["metadata_sha256"]:
            raise CheckpointError("checkpoint intent asset does not pin its metadata")
    elif intent != "":
        raise CheckpointError("checkpoint names an intent its run never built")
    if completed["metadata"]:
        if not isinstance(cp["metadata_sha256"], str) or not SHA256_RE.fullmatch(cp["metadata_sha256"]):
            raise CheckpointError("checkpoint metadata sha is invalid")
    elif cp["metadata_sha256"] != "":
        raise CheckpointError("checkpoint names metadata its run never built")


def verify_files(cp: dict, directory: Path) -> dict[str, list[str]]:
    files = cp["files"]
    if not isinstance(files, list):
        raise CheckpointError("checkpoint files must be a list")
    listed = {}
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"path", "size", "sha256"}:
            raise CheckpointError("checkpoint file entry has unexpected keys")
        path = entry["path"]
        if not isinstance(path, str) or path in listed:
            raise CheckpointError(f"duplicate or invalid checkpoint path {path!r}")
        if (isinstance(entry["size"], bool) or not isinstance(entry["size"], int) or entry["size"] < 0
                or not isinstance(entry["sha256"], str) or not SHA256_RE.fullmatch(entry["sha256"])):
            raise CheckpointError(f"checkpoint descriptor of {path} is invalid")
        listed[path] = entry
    parts = sorted((p for p in listed if "/" not in p
                    and (PART_ARCHIVE_RE.fullmatch(p) or SINGLE_ARCHIVE_RE.fullmatch(p))), key=os.fsencode)
    if any(PART_ARCHIVE_RE.fullmatch(p) for p in parts) and any(SINGLE_ARCHIVE_RE.fullmatch(p) for p in parts):
        raise CheckpointError("checkpoint mixes a single archive with split parts")
    if not parts:
        raise CheckpointError("checkpoint holds no archive")
    tag = cp["tag"]
    if any(not p.startswith(f"sefaria-exports-{tag}.tar.zst") for p in parts):
        raise CheckpointError("checkpoint archive is not this tag's archive")
    groups = expected_groups(cp, parts)
    expected = [path for group in groups.values() for path in group]
    # The allow-list is the whole defence against a path like ../x or an
    # absolute path in an artifact: only names derived above are ever opened.
    if sorted(expected) != sorted(listed):
        raise CheckpointError(
            f"checkpoint files differ from what its completed steps produce: "
            f"missing={sorted(set(expected) - set(listed))} extra={sorted(set(listed) - set(expected))}")
    on_disk = set()
    for root, dirs, names in os.walk(directory):
        for name in dirs + names:
            full = Path(root) / name
            if full.is_symlink():
                raise CheckpointError(f"checkpoint contains a symlink: {full}")
        for name in names:
            on_disk.add(str((Path(root) / name).relative_to(directory)).replace(os.sep, "/"))
    on_disk.discard(CHECKPOINT_NAME)
    if on_disk != set(listed):
        raise CheckpointError(
            f"checkpoint directory differs from checkpoint.json: "
            f"unlisted={sorted(on_disk - set(listed))} absent={sorted(set(listed) - on_disk)}")
    for path, entry in sorted(listed.items()):
        if describe(directory / path) != {"size": entry["size"], "sha256": entry["sha256"]}:
            raise CheckpointError(f"checkpoint file differs from its recorded size/sha256: {path}")
    if cp["metadata_sha256"] and listed[METADATA]["sha256"] != cp["metadata_sha256"]:
        raise CheckpointError("checkpoint metadata sha differs from its release_metadata.json")
    if not cp["is_initial"] and listed[PREVIOUS_METADATA]["sha256"] != cp["previous"]["metadata_sha256"]:
        raise CheckpointError("checkpoint previous-release metadata differs from its previous sha")
    return groups


def restore(directory: Path, workspace: Path, groups: dict[str, list[str]]) -> None:
    reused = [path for group in REUSED_GROUPS for path in groups[group]]
    for path in reused:
        if (workspace / path).exists() or (workspace / path).is_symlink():
            raise CheckpointError(f"refusing to overwrite {workspace / path}")
    for path in reused:
        os.replace(directory / path, workspace / path)


def write_outputs(lines: list[str], output: str) -> None:
    text = "".join(f"{line}\n" for line in lines)
    sys.stdout.write(text)
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(text)


def verify(args: argparse.Namespace) -> int:
    directory = Path(args.dir)
    cp = load_checkpoint(directory)
    validate_checkpoint(cp, args.repo, args.run_id, args.run_attempt, args.target_sha, args.display_title)
    groups = verify_files(cp, directory)
    if args.restore_to:
        restore(directory, Path(args.restore_to), groups)
    previous = cp["previous"] or {"tag": "", "metadata_sha256": ""}
    write_outputs([
        f"tag={cp['tag']}",
        f"run_id={cp['run_id']}",
        f"run_attempt={cp['run_attempt']}",
        f"target_sha={cp['target_sha']}",
        f"is_initial={'true' if cp['is_initial'] else 'false'}",
        f"previous_tag={previous['tag']}",
        f"previous_metadata_sha256={previous['metadata_sha256']}",
        f"post_to_forum={'true' if cp['post_to_forum'] else 'false'}",
        f"has_changelog={'true' if cp['completed']['changelog'] else 'false'}",
        f"has_metadata={'true' if cp['completed']['metadata'] else 'false'}",
        f"has_intent={'true' if cp['completed']['downstream_intent'] else 'false'}",
    ], args.github_output)
    return 0


# --------------------------------------------------------------------------
# check-head
# --------------------------------------------------------------------------

def check_head(args: argparse.Namespace) -> int:
    directory = Path(args.dir)
    cp = load_checkpoint(directory)
    fresh = Path(args.resolution).read_bytes()
    recorded = (directory / RESOLUTION).read_bytes()
    try:
        current = parse_json_bytes(fresh, Path(args.resolution))
    except ContractError as exc:
        raise CheckpointError(str(exc)) from exc
    if not isinstance(current, dict):
        raise CheckpointError("the fresh chain-head resolution is not an object")
    previous = cp["previous"] or {"tag": "", "metadata_sha256": ""}
    identity = (current.get("tag"), current.get("metadata_sha256"))
    if identity[0] == cp["tag"]:
        raise CheckpointError(
            f"release {cp['tag']} is already published and is the chain head.  Published releases "
            "are immutable and are never rewritten; a missing downstream dispatch is recovered by "
            "reconcile-downstream.yml.")
    if identity != (previous["tag"], previous["metadata_sha256"]) or fresh != recorded:
        raise CheckpointError(
            f"the immutable chain head is now {identity[0] or '<none>'} "
            f"({identity[1] or '-'}), but run {cp['run_id']} built on "
            f"{previous['tag'] or '<initial baseline>'}; publishing its snapshot now would fork the "
            "chain or put an old snapshot after a newer one.  Refusing: start a new export instead.")
    if not cp["is_initial"]:
        if Path(args.head_metadata).read_bytes() != (directory / PREVIOUS_METADATA).read_bytes():
            raise CheckpointError("the resolved head's release_metadata.json differs from the checkpoint copy")
    print(f"chain head unchanged: {previous['tag'] or '<initial baseline>'}", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------
# GitHub reads (inspect-run, prepare-release)
# --------------------------------------------------------------------------

def gh_json(arguments: list[str]):
    completed = subprocess.run(["gh", *arguments], check=False, capture_output=True, text=True)
    if completed.returncode != 0:
        raise CheckpointError(f"gh {' '.join(arguments)} failed: {completed.stderr.strip()[:500]}")
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise CheckpointError(f"gh {' '.join(arguments)} returned invalid JSON") from exc


def gh_json_lines(arguments: list[str]) -> list:
    completed = subprocess.run(["gh", *arguments], check=False, capture_output=True, text=True)
    if completed.returncode != 0:
        raise CheckpointError(f"gh {' '.join(arguments)} failed: {completed.stderr.strip()[:500]}")
    rows = []
    for line in completed.stdout.splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise CheckpointError(f"gh {' '.join(arguments)} returned an invalid row") from exc
    return rows


def workflow_path(value: object) -> str:
    # The API reports `.github/workflows/release.yml`, and for some triggers
    # `.github/workflows/release.yml@refs/heads/<branch>`.
    return value.split("@", 1)[0] if isinstance(value, str) else ""


def inspect_run(args: argparse.Namespace) -> int:
    repo, run_id = args.repo, args.run_id
    attempt = args.run_attempt
    if attempt is None:
        latest = gh_json(["api", f"repos/{repo}/actions/runs/{run_id}"])
        attempt = latest.get("run_attempt") if isinstance(latest, dict) else None
        if not is_int(attempt):
            raise CheckpointError(f"run {run_id} has no readable attempt number")
    run = gh_json(["api", f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}"])
    if not isinstance(run, dict):
        raise CheckpointError("the run API returned an unexpected shape")
    if run.get("id") != run_id or run.get("run_attempt") != attempt:
        raise CheckpointError(f"the API answered for a different run than {run_id} attempt {attempt}")
    if (run.get("repository") or {}).get("full_name") != repo:
        raise CheckpointError(f"run {run_id} does not belong to {repo}")
    head_repo = (run.get("head_repository") or {}).get("full_name")
    if head_repo is not None and head_repo != repo:
        raise CheckpointError(f"run {run_id} ran code from {head_repo}, not {repo}")
    if workflow_path(run.get("path")) != WORKFLOW_PATH:
        raise CheckpointError(f"run {run_id} is a {run.get('path')!r} run, not {WORKFLOW_PATH}")
    if run.get("event") != "workflow_dispatch":
        raise CheckpointError(f"run {run_id} was triggered by {run.get('event')!r}")
    if run.get("status") != "completed" or run.get("conclusion") != "failure":
        raise CheckpointError(
            f"run {run_id} attempt {attempt} is {run.get('status')}/{run.get('conclusion')}; "
            "only a completed, failed run can be resumed")
    head_sha = run.get("head_sha")
    if not isinstance(head_sha, str) or not SHA1_RE.fullmatch(head_sha):
        raise CheckpointError("run head_sha is invalid")
    title = run.get("display_title")
    if not isinstance(title, str) or "\n" in title or "\r" in title:
        raise CheckpointError("run display_title is missing or not one line")
    jobs = gh_json(["api", f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"])
    matches = [job for job in (jobs.get("jobs") if isinstance(jobs, dict) else None) or []
               if isinstance(job, dict) and job.get("name") == JOB_NAME]
    if len(matches) != 1:
        raise CheckpointError(f"run {run_id} attempt {attempt} has {len(matches)} {JOB_NAME} jobs")
    steps = {}
    for step in matches[0].get("steps") or []:
        if isinstance(step, dict) and isinstance(step.get("name"), str):
            if step["name"] in steps:
                raise CheckpointError(f"step {step['name']!r} appears twice")
            steps[step["name"]] = step.get("conclusion")
    for required in (EXPORT_STEP, COLLECT_STEP, CHECKPOINT_UPLOAD_STEP):
        if steps.get(required) != "success":
            raise CheckpointError(f"step {required!r} concluded {steps.get(required)!r}, not success")
    if steps.get(PUBLISH_STEP) == "success":
        raise CheckpointError("the run already published its release; delivery is the reconciler's job")
    write_outputs([
        f"run_attempt={attempt}",
        f"head_sha={head_sha}",
        f"display_title={title}",
        f"artifact={ARTIFACT_PREFIX}-{run_id}-{attempt}",
    ], args.github_output)
    return 0


def releases_for_tag(repo: str, tag: str) -> list[dict]:
    rows = gh_json_lines([
        "api", "--paginate", f"repos/{repo}/releases?per_page=100", "--jq",
        ".[] | {id:.id,tag:.tag_name,draft:.draft,target:.target_commitish,name:.name} | @json",
    ])
    out = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "tag", "draft", "target", "name"}:
            raise CheckpointError("release listing row has an unexpected shape")
        if row["tag"] == tag:
            out.append(row)
    return out


def tag_refs(repo: str, tag: str) -> list[dict]:
    # matching-refs answers [] for an absent tag instead of a 404, so "absent"
    # and "the read failed" cannot be confused.
    refs = gh_json(["api", f"repos/{repo}/git/matching-refs/tags/{tag}"])
    if not isinstance(refs, list):
        raise CheckpointError("matching-refs returned an unexpected shape")
    return [ref for ref in refs if isinstance(ref, dict) and ref.get("ref") == f"refs/tags/{tag}"]


def prepare_release(args: argparse.Namespace) -> int:
    repo, tag, target = args.repo, args.tag, args.target_sha
    if not TAG_RE.fullmatch(tag) or not SHA1_RE.fullmatch(target):
        raise CheckpointError("invalid tag or target")
    releases = releases_for_tag(repo, tag)
    refs = tag_refs(repo, tag)
    published = [r for r in releases if r["draft"] is not True]
    if published:
        raise CheckpointError(
            f"release {tag} is already published.  Published releases are immutable and are "
            "never rewritten; a missing downstream dispatch is recovered by reconcile-downstream.yml.")
    if refs:
        raise CheckpointError(f"tag {tag} exists without a published release; refusing to guess its owner")
    if len(releases) > 1:
        raise CheckpointError(f"{len(releases)} draft releases carry tag {tag}; resolve them by hand")
    if not releases:
        print(f"release {tag}: absent", file=sys.stderr)
        return 0
    draft = releases[0]
    if draft["target"] != target or draft["name"] != f"Sefaria Export {tag}":
        raise CheckpointError(
            f"draft {draft['id']} for {tag} targets {draft['target']!r} as {draft['name']!r}; "
            "it is not this run's draft")
    # A draft has no git tag, no consumer (the resolver and the reconciler
    # list `select(.draft|not)` only) and is visible only to writers, so
    # deleting it erases nothing anyone depends on.  Adopting it instead
    # would mean trusting assets whose upload ended in an unknown state; the
    # upload step re-sends them (~39 s for ~1 GB, run 47136540548) and the
    # read-back verification then checks every byte as on the weekly.
    subprocess.run(["gh", "api", "-X", "DELETE", f"repos/{repo}/releases/{draft['id']}"], check=True)
    if releases_for_tag(repo, tag) or tag_refs(repo, tag):
        raise CheckpointError(f"release {tag} still exists after deleting draft {draft['id']}")
    print(f"release {tag}: deleted unpublished draft {draft['id']} of this run", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = root.add_subparsers(dest="command", required=True)

    c = sub.add_parser("create")
    c.add_argument("--dir", required=True)
    c.add_argument("--workspace", default=".")
    c.add_argument("--repo", required=True)
    c.add_argument("--run-id", type=int, required=True)
    c.add_argument("--run-attempt", type=int, required=True)
    c.add_argument("--tag", required=True)
    c.add_argument("--target-sha", required=True)
    c.add_argument("--is-initial", required=True)
    c.add_argument("--previous-tag", default="")
    c.add_argument("--previous-metadata-sha256", default="")
    c.add_argument("--post-to-forum", required=True)
    c.add_argument("--orchestration-id", default="")
    c.add_argument("--intent-asset", default="")
    c.add_argument("--outcome", action="append", default=[], help="STEP=OUTCOME, once per recorded step")
    c.set_defaults(func=create)

    r = sub.add_parser("inspect-run")
    r.add_argument("--repo", required=True)
    r.add_argument("--run-id", type=int, required=True)
    r.add_argument("--run-attempt", type=int)
    r.add_argument("--github-output", default="")
    r.set_defaults(func=inspect_run)

    v = sub.add_parser("verify")
    v.add_argument("--dir", required=True)
    v.add_argument("--repo", required=True)
    v.add_argument("--run-id", type=int, required=True)
    v.add_argument("--run-attempt", type=int, required=True)
    v.add_argument("--target-sha", required=True)
    v.add_argument("--display-title", required=True)
    v.add_argument("--restore-to", default="")
    v.add_argument("--github-output", default="")
    v.set_defaults(func=verify)

    h = sub.add_parser("check-head")
    h.add_argument("--dir", required=True)
    h.add_argument("--resolution", required=True)
    h.add_argument("--head-metadata", default=PREVIOUS_METADATA)
    h.set_defaults(func=check_head)

    p = sub.add_parser("prepare-release")
    p.add_argument("--repo", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--target-sha", required=True)
    p.set_defaults(func=prepare_release)
    return root


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
        return args.func(args)
    except (CheckpointError, ContractError, OSError, subprocess.CalledProcessError) as exc:
        print(f"release checkpoint error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
