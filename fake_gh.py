#!/usr/bin/env python3
"""A stateful stand-in for the `gh` CLI, for the publish and recovery tests.

It models only what publish_release.sh, release_checkpoint.py,
resolve_release_chain_head.py and 22_generate_changelog.sh call: releases
(drafts included) with their assets, tag refs created on publish, and the
Actions run/attempt/jobs reads.  `--jq` filters are applied by the real `jq`
(gh's own --jq prints strings raw, like `jq -r`).  Every call is appended to
calls.jsonl, so tests can compare the exact gh traffic of two scripts.

State lives in the directory named by FAKE_GH_STATE: state.json and blobs/.
Faults are injected through state["faults"]:
  upload_fail_after: N   upload N assets of a `release upload`, then exit 1
  upload_fail_late       upload everything, then exit 1 (a response lost)
  edit_fail              `release edit` fails without effect
  edit_lost              `release edit` takes effect, then exits 1
  delete_noop            DELETE of a release answers 0 without deleting
  download_fail          every `release download` fails
Not a test module: unittest discovery only loads test*.py.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(os.environ.get("FAKE_GH_STATE", "."))
STATE = ROOT / "state.json"
BLOBS = ROOT / "blobs"


def load() -> dict:
    return json.loads(STATE.read_text())


def save(state: dict) -> None:
    STATE.write_text(json.dumps(state, indent=1, sort_keys=True))


def new_state(repo: str = "o/r") -> dict:
    return {"repo": repo, "next_id": 1000, "releases": [], "refs": {}, "runs": {},
            "attempts": {}, "jobs": {}, "faults": {}}


def init(root: Path, repo: str = "o/r") -> dict:
    root.mkdir(parents=True, exist_ok=True)
    (root / "blobs").mkdir(exist_ok=True)
    state = new_state(repo)
    (root / "state.json").write_text(json.dumps(state, indent=1, sort_keys=True))
    return state


def add_asset(root: Path, state: dict, release: dict, name: str, data: bytes) -> None:
    asset_id = state["next_id"]
    state["next_id"] += 1
    (root / "blobs" / str(asset_id)).write_bytes(data)
    release["assets"].append({"id": asset_id, "name": name, "size": len(data),
                              "digest": "sha256:" + hashlib.sha256(data).hexdigest()})


def add_release(root: Path, state: dict, tag: str, target: str, files: dict[str, bytes],
                draft: bool = False) -> dict:
    """Test helper: a release as GitHub would hold it after create/upload/edit."""
    release = {"id": state["next_id"], "tag": tag, "draft": draft, "target": target,
               "name": f"Sefaria Export {tag}", "notes": "", "assets": []}
    state["next_id"] += 1
    state["releases"].append(release)
    for name, data in files.items():
        add_asset(root, state, release, name, data)
    if not draft:
        state["refs"][tag] = target
    return release


def fail(message: str, code: int = 1) -> None:
    sys.stderr.write(message + "\n")
    sys.exit(code)


def apply_jq(value, expression: str | None) -> None:
    if expression is None:
        sys.stdout.write(json.dumps(value))
        return
    completed = subprocess.run(["jq", "-r", "-c", expression], input=json.dumps(value),
                               capture_output=True, text=True)
    if completed.returncode != 0:
        fail(completed.stderr, 4)
    sys.stdout.write(completed.stdout)


def find(state: dict, tag: str) -> dict | None:
    # gh resolves a tag to its published release first, then to a draft.
    matches = [r for r in state["releases"] if r["tag"] == tag]
    published = [r for r in matches if not r["draft"]]
    return (published or matches or [None])[0]


def api_release(release: dict) -> dict:
    return {"id": release["id"], "tag_name": release["tag"], "draft": release["draft"],
            "target_commitish": release["target"], "name": release["name"],
            "assets": [{k: a[k] for k in ("id", "name", "size", "digest")} for a in release["assets"]]}


def release_command(state: dict, args: list[str]) -> None:
    verb, tag, rest = args[1], args[2], args[3:]
    release = find(state, tag)
    if verb == "view":
        if release is None:
            fail("release not found")
        fields, expression = None, None
        if "--json" in rest:
            fields = rest[rest.index("--json") + 1]
        if "--jq" in rest:
            expression = rest[rest.index("--jq") + 1]
        view = {"tagName": tag, "isDraft": release["draft"], "targetCommitish": release["target"],
                "name": release["name"], "assets": [{"name": a["name"], "size": a["size"]}
                                                     for a in release["assets"]]}
        if fields is None:
            sys.stdout.write(f"{release['name']}\n")
            return
        apply_jq({f: view[f] for f in fields.split(",")}, expression)
        return
    if verb == "create":
        if "--draft" not in rest:
            fail("release.yml only ever creates drafts", 3)
        rest = [r for r in rest if r != "--draft"]
        options = dict(zip(rest[0::2], rest[1::2]))
        if set(options) != {"--target", "--title", "--notes-file"}:
            fail(f"unexpected create options {rest}", 3)
        release = {"id": state["next_id"], "tag": tag, "draft": True, "target": options["--target"],
                   "name": options["--title"], "notes": Path(options["--notes-file"]).read_text(),
                   "assets": []}
        state["next_id"] += 1
        state["releases"].append(release)
        save(state)
        return
    if verb == "upload":
        if release is None:
            fail("release not found")
        limit = state["faults"].get("upload_fail_after")
        for index, name in enumerate(rest):
            if limit is not None and index >= limit:
                save(state)
                fail("upload interrupted")
            if any(a["name"] == Path(name).name for a in release["assets"]):
                save(state)
                fail(f"asset {name} already exists")
            add_asset(ROOT, state, release, Path(name).name, Path(name).read_bytes())
        save(state)
        if state["faults"].get("upload_fail_late"):
            fail("connection reset after upload")
        return
    if verb == "download":
        if state["faults"].get("download_fail"):
            fail("download failed")
        if release is None:
            fail("release not found")
        patterns, directory, i = [], ".", 0
        while i < len(rest):
            if rest[i] in ("-p", "--pattern"):
                patterns.append(rest[i + 1])
            elif rest[i] in ("-D", "--dir"):
                directory = rest[i + 1]
            else:
                fail(f"unexpected download option {rest[i]}", 3)
            i += 2
        chosen = [a for a in release["assets"]
                  if not patterns or any(fnmatch.fnmatchcase(a["name"], p) for p in patterns)]
        if not chosen:
            fail("no assets to download")
        Path(directory).mkdir(parents=True, exist_ok=True)
        for asset in chosen:
            target = Path(directory) / asset["name"]
            if target.exists():
                fail(f"{target} already exists")
            shutil.copyfile(BLOBS / str(asset["id"]), target)
        return
    if verb == "edit":
        if rest != ["--draft=false", "--latest"]:
            fail(f"unexpected edit options {rest}", 3)
        if release is None:
            fail("release not found")
        if state["faults"].get("edit_fail"):
            fail("edit failed")
        release["draft"] = False
        state["refs"][tag] = release["target"]
        save(state)
        if state["faults"].get("edit_lost"):
            fail("connection reset after edit")
        return
    fail(f"unsupported release verb {verb}", 3)


def api_command(state: dict, args: list[str]) -> None:
    rest, method, expression, headers, endpoint = args[1:], "GET", None, [], None
    i = 0
    while i < len(rest):
        if rest[i] == "--paginate":
            i += 1
        elif rest[i] == "--jq":
            expression = rest[i + 1]
            i += 2
        elif rest[i] == "-H":
            headers.append(rest[i + 1])
            i += 2
        elif rest[i] == "-X":
            method = rest[i + 1]
            i += 2
        elif endpoint is None:
            endpoint = rest[i]
            i += 1
        else:
            fail(f"unexpected api argument {rest[i]}", 3)
    repo = state["repo"]
    prefix = f"repos/{repo}/"
    if not endpoint.startswith(prefix):
        fail(f"HTTP 404: {endpoint}")
    path = endpoint[len(prefix):]
    if path == "releases?per_page=100":
        apply_jq([api_release(r) for r in reversed(state["releases"])], expression)
        return
    if path.startswith("releases/assets/"):
        asset_id = path.rsplit("/", 1)[1]
        blob = BLOBS / asset_id
        if not blob.is_file():
            fail("HTTP 404")
        sys.stdout.buffer.write(blob.read_bytes())
        return
    if path.startswith("releases/") and method == "DELETE":
        release_id = int(path.rsplit("/", 1)[1])
        if not state["faults"].get("delete_noop"):
            state["releases"] = [r for r in state["releases"] if r["id"] != release_id]
            save(state)
        return
    if path.startswith("git/ref/tags/"):
        tag = path[len("git/ref/tags/"):]
        if tag not in state["refs"]:
            fail("HTTP 404: Not Found")
        apply_jq({"ref": f"refs/tags/{tag}", "object": {"sha": state["refs"][tag]}}, expression)
        return
    if path.startswith("git/matching-refs/tags/"):
        tag = path[len("git/matching-refs/tags/"):]
        refs = [{"ref": f"refs/tags/{name}", "object": {"sha": sha}}
                for name, sha in sorted(state["refs"].items()) if name.startswith(tag)]
        apply_jq(refs, expression)
        return
    if path.startswith("actions/runs/"):
        parts = path[len("actions/runs/"):].split("?")[0].split("/")
        if len(parts) == 1 and parts[0] in state["runs"]:
            apply_jq(state["runs"][parts[0]], expression)
            return
        if len(parts) == 3 and parts[1] == "attempts" and f"{parts[0]}/{parts[2]}" in state["attempts"]:
            apply_jq(state["attempts"][f"{parts[0]}/{parts[2]}"], expression)
            return
        if len(parts) == 4 and parts[3] == "jobs" and f"{parts[0]}/{parts[2]}" in state["jobs"]:
            apply_jq(state["jobs"][f"{parts[0]}/{parts[2]}"], expression)
            return
        fail("HTTP 404: Not Found")
    fail(f"unsupported api endpoint {endpoint}", 3)


def main() -> None:
    args = sys.argv[1:]
    with (ROOT / "calls.jsonl").open("a") as log:
        log.write(json.dumps(args) + "\n")
    state = load()
    if args[:1] == ["release"] and len(args) >= 3:
        release_command(state, args)
    elif args[:1] == ["api"]:
        api_command(state, args)
    else:
        fail(f"unsupported gh call {args}", 3)


if __name__ == "__main__":
    main()
