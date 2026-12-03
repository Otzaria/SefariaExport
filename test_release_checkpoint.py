"""release_checkpoint.py: what a checkpoint holds, and every refusal (issue #8, E15).

The end-to-end fault-injection runs are in test_publish_release.py; these are
the fast, focused checks of each guard, including the GitHub reads through the
fake `gh` (fake_gh.py).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import release_checkpoint as rc
import release_test_harness as h
from release_contract import canonical_bytes

PREVIOUS_SHA = "a" * 64
OUTCOMES = {"export": "success", "collect": "success", "changelog": "success", "metadata": "success",
            "downstream_intent": "success", "upload": "failure", "verify": "skipped", "publish": "skipped"}


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rc.main(argv)
    return code, out.getvalue(), err.getvalue()


class CheckpointFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()

    def put(self, relative, data):
        path = self.ws / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def workspace(self, *, initial=False, parts=1, outcomes=None):
        outcomes = dict(OUTCOMES if outcomes is None else outcomes)
        if parts == 1:
            self.put(f"sefaria-exports-{h.TAG}.tar.zst", b"archive")
        else:
            for index in range(parts):
                self.put(f"sefaria-exports-{h.TAG}.tar.zst.part-{index:02d}", b"part %d" % index)
        self.put("manifest.txt", b"manifest")
        self.put("titles.json", b"{}")
        previous_metadata = b"previous metadata"
        self.previous_sha = hashlib.sha256(previous_metadata).hexdigest()
        resolution = {"schema_version": 1, "has_immutable_chain": not initial, "is_initial": initial,
                      "tag": "" if initial else h.PREV_TAG, "metadata_sha256": "" if initial else self.previous_sha}
        self.put("previous-resolution.json", canonical_bytes(resolution))
        if not initial:
            self.put("previous-release/release_metadata.json", previous_metadata)
            self.put("prev_titles.json", b"{}")
        for name in rc.CHANGELOG_FILES:
            self.put(name, name.encode())
        metadata = self.put("release_metadata.json", b"metadata")
        self.metadata_sha = hashlib.sha256(metadata.read_bytes()).hexdigest()
        self.intent = f"downstream-intent-{self.metadata_sha}.json"
        self.put(self.intent, b"intent")
        # Unrelated workspace files never enter a checkpoint.
        self.put("CHANGELOG.machine.md", b"x")
        self.put("exports/json/a.json", b"x")
        if initial:
            outcomes["downstream_intent"] = "skipped"
        return outcomes

    def create(self, outcomes, *, initial=False, directory="cp", **overrides):
        args = {
            "--dir": str(self.root / directory), "--workspace": str(self.ws), "--repo": h.REPO,
            "--run-id": str(h.RUN_ID), "--run-attempt": str(h.RUN_ATTEMPT), "--tag": h.TAG,
            "--target-sha": h.TARGET, "--is-initial": "true" if initial else "false",
            "--previous-tag": "" if initial else h.PREV_TAG,
            "--previous-metadata-sha256": "" if initial else self.previous_sha,
            "--post-to-forum": "true", "--orchestration-id": h.ORCHESTRATION,
            "--intent-asset": "" if initial else self.intent,
        }
        args.update(overrides)
        argv = ["create"]
        for key, value in args.items():
            argv += [key, value]
        for step, outcome in outcomes.items():
            argv += ["--outcome", f"{step}={outcome}"]
        return run_main(argv)

    def verify(self, directory="cp", restore=None, **overrides):
        args = {"--dir": str(self.root / directory), "--repo": h.REPO, "--run-id": str(h.RUN_ID),
                "--run-attempt": str(h.RUN_ATTEMPT), "--target-sha": h.TARGET, "--display-title": h.RUN_TITLE}
        args.update(overrides)
        argv = ["verify"]
        for key, value in args.items():
            argv += [key, value]
        if restore:
            argv += ["--restore-to", str(restore)]
        return run_main(argv)

    def checkpoint(self, directory="cp"):
        return json.loads((self.root / directory / "checkpoint.json").read_text())

    def rewrite(self, mutate, directory="cp"):
        path = self.root / directory / "checkpoint.json"
        value = json.loads(path.read_text())
        mutate(value)
        path.write_bytes(canonical_bytes(value))


class CreateTest(CheckpointFixture):
    def test_everything_completed_is_recorded_with_digests(self):
        outcomes = self.workspace()
        code, _, err = self.create(outcomes)
        self.assertEqual(0, code, err)
        cp = self.checkpoint()
        paths = [f["path"] for f in cp["files"]]
        self.assertEqual(sorted(paths, key=os.fsencode), paths)
        self.assertEqual(sorted([
            f"sefaria-exports-{h.TAG}.tar.zst", "manifest.txt", "titles.json", "previous-resolution.json",
            "previous-release/release_metadata.json", "changelog_diff.json", "CHANGELOG.md",
            "forum_changelog_diff.json", "RELEASE_NOTES.md", "prev_titles.json", "release_metadata.json",
            self.intent]), sorted(paths))
        for entry in cp["files"]:
            data = (self.ws / entry["path"]).read_bytes()
            self.assertEqual({"size": len(data), "sha256": hashlib.sha256(data).hexdigest()},
                             {"size": entry["size"], "sha256": entry["sha256"]})
        self.assertEqual(self.metadata_sha, cp["metadata_sha256"])
        self.assertEqual({"tag": h.PREV_TAG, "metadata_sha256": self.previous_sha}, cp["previous"])
        self.assertEqual((h.RUN_ID, h.RUN_ATTEMPT, h.TAG, h.TARGET),
                         (cp["run_id"], cp["run_attempt"], cp["tag"], cp["target_sha"]))
        self.assertTrue(cp["post_to_forum"])
        self.assertEqual(h.ORCHESTRATION, cp["orchestration_id"])
        # Hard links: the ~1 GB archive costs no copy.
        archive = f"sefaria-exports-{h.TAG}.tar.zst"
        self.assertEqual(os.stat(self.ws / archive).st_ino, os.stat(self.root / "cp" / archive).st_ino)
        self.assertEqual(canonical_bytes(cp), (self.root / "cp" / "checkpoint.json").read_bytes())

    def test_outputs_of_steps_that_did_not_succeed_are_left_out(self):
        outcomes = self.workspace(outcomes={**OUTCOMES, "metadata": "failure",
                                            "downstream_intent": "skipped", "upload": "skipped"})
        code, _, err = self.create(outcomes)
        self.assertEqual(0, code, err)
        cp = self.checkpoint()
        paths = {f["path"] for f in cp["files"]}
        self.assertNotIn("release_metadata.json", paths)
        self.assertNotIn(self.intent, paths)
        self.assertIn("changelog_diff.json", paths)
        self.assertEqual({"changelog": True, "metadata": False, "downstream_intent": False}, cp["completed"])
        self.assertEqual(("", ""), (cp["metadata_sha256"], cp["intent_asset"]))

    def test_split_archive_and_initial_baseline(self):
        outcomes = self.workspace(initial=True, parts=3)
        code, _, err = self.create(outcomes, initial=True)
        self.assertEqual(0, code, err)
        paths = {f["path"] for f in self.checkpoint()["files"]}
        self.assertEqual({f"sefaria-exports-{h.TAG}.tar.zst.part-0{i}" for i in range(3)},
                         {p for p in paths if p.startswith("sefaria-exports-")})
        self.assertNotIn("previous-release/release_metadata.json", paths)
        self.assertNotIn("prev_titles.json", paths)
        self.assertIsNone(self.checkpoint()["previous"])

    def test_refusals(self):
        outcomes = self.workspace()
        cases = {
            "export failed": ({**outcomes, "export": "failure"}, {}),
            "already published": ({**outcomes, "publish": "success"}, {}),
            "foreign tag": (outcomes, {"--tag": "2026-12-03_17-18-1-1"}),
            "short target": (outcomes, {"--target-sha": "abc"}),
            "bad forum flag": (outcomes, {"--post-to-forum": "yes"}),
            "bad orchestration": (outcomes, {"--orchestration-id": "weekly:x"}),
            "previous mismatch": (outcomes, {"--previous-metadata-sha256": "b" * 64}),
            "missing outcome": ({k: v for k, v in outcomes.items() if k != "verify"}, {}),
        }
        for index, (name, (case_outcomes, overrides)) in enumerate(cases.items()):
            with self.subTest(name):
                code, _, err = self.create(case_outcomes, directory=f"cp{index}", **overrides)
                self.assertEqual(2, code)
                self.assertIn("release checkpoint error", err)
                self.assertFalse((self.root / f"cp{index}" / "checkpoint.json").exists())

    def test_a_required_input_missing_is_refused(self):
        outcomes = self.workspace()
        (self.ws / "titles.json").unlink()
        code, _, err = self.create(outcomes)
        self.assertEqual(2, code)
        self.assertIn("titles.json", err)

    def test_an_existing_directory_is_never_reused(self):
        outcomes = self.workspace()
        (self.root / "cp").mkdir()
        code, _, err = self.create(outcomes)
        self.assertEqual(2, code)
        self.assertIn("existing checkpoint directory", err)


class VerifyTest(CheckpointFixture):
    def setUp(self):
        super().setUp()
        outcomes = self.workspace()
        code, _, err = self.create(outcomes)
        self.assertEqual(0, code, err)
        self.cp = self.root / "cp"

    def assert_refused(self, fragment, **overrides):
        code, out, err = self.verify(**overrides)
        self.assertEqual(2, code, out)
        self.assertIn(fragment, err)
        self.assertEqual("", out)

    def test_an_intact_checkpoint_restores_only_the_reused_inputs(self):
        target = self.root / "recovery"
        target.mkdir()
        output = self.root / "out"
        code, out, err = self.verify(restore=target, **{"--github-output": str(output)})
        self.assertEqual(0, code, err)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual({
            "tag": h.TAG, "run_id": str(h.RUN_ID), "run_attempt": str(h.RUN_ATTEMPT), "target_sha": h.TARGET,
            "is_initial": "false", "previous_tag": h.PREV_TAG, "previous_metadata_sha256": self.previous_sha,
            "post_to_forum": "true", "has_changelog": "true", "has_metadata": "true", "has_intent": "true",
        }, values)
        restored = {p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()}
        self.assertEqual({f"sefaria-exports-{h.TAG}.tar.zst", "manifest.txt", "titles.json",
                          "changelog_diff.json", "CHANGELOG.md", "forum_changelog_diff.json",
                          "RELEASE_NOTES.md", "prev_titles.json"}, restored)
        # Rebuilt or re-resolved by the recovery, then compared with these.
        for kept in ("release_metadata.json", self.intent, "previous-resolution.json",
                     "previous-release/release_metadata.json"):
            self.assertTrue((self.cp / kept).is_file(), kept)

    def test_restore_never_overwrites(self):
        target = self.root / "recovery"
        target.mkdir()
        (target / "manifest.txt").write_bytes(b"other")
        code, _, err = self.verify(restore=target)
        self.assertEqual(2, code)
        self.assertIn("refusing to overwrite", err)
        self.assertEqual(b"other", (target / "manifest.txt").read_bytes())
        self.assertFalse((target / "titles.json").exists())

    def test_a_tampered_file_is_refused(self):
        (self.cp / "manifest.txt").unlink()
        (self.cp / "manifest.txt").write_bytes(b"manifesT")
        self.assert_refused("differs from its recorded size/sha256: manifest.txt")

    def test_a_missing_file_is_refused(self):
        (self.cp / "RELEASE_NOTES.md").unlink()
        self.assert_refused("absent=['RELEASE_NOTES.md']")

    def test_an_unlisted_file_is_refused(self):
        (self.cp / "evil.sh").write_bytes(b"#!/bin/sh")
        self.assert_refused("unlisted=['evil.sh']")

    def test_a_symlink_is_refused(self):
        (self.cp / "titles.json").unlink()
        (self.cp / "titles.json").symlink_to(self.ws / "titles.json")
        self.assert_refused("symlink")

    def test_a_path_outside_the_allow_list_is_refused(self):
        def escape(cp):
            cp["files"].append({"path": "../outside", "size": 0, "sha256": "e" * 64})
        self.rewrite(escape)
        self.assert_refused("extra=['../outside']")

    def test_a_non_canonical_checkpoint_is_refused(self):
        path = self.cp / "checkpoint.json"
        path.write_text(json.dumps(json.loads(path.read_text()), indent=1))
        self.assert_refused("not canonical")

    def test_another_run_or_attempt_is_refused(self):
        self.assert_refused("not run 1 attempt 1", **{"--run-id": "1"})
        self.assert_refused("attempt 1, not run", **{"--run-attempt": "2"})

    def test_a_tag_of_another_run_is_refused(self):
        self.rewrite(lambda cp: cp.update(tag="2026-12-03_17-18-1-1"))
        self.assert_refused("is not run")

    def test_a_target_other_than_the_run_head_is_refused(self):
        self.assert_refused("target differs", **{"--target-sha": "b" * 40})

    def test_the_run_name_must_carry_the_orchestration(self):
        self.assert_refused("does not carry orchestration",
                            **{"--display-title": "Sefaria immutable export orchestration=weekly:901:1"})

    def test_outcomes_must_describe_a_resumable_failure(self):
        self.rewrite(lambda cp: cp["step_outcomes"].update(publish="success"))
        self.assert_refused("resumable failure")

    def test_completed_flags_must_follow_the_outcomes(self):
        self.rewrite(lambda cp: cp["completed"].update(metadata=False))
        self.assert_refused("completed steps differ")

    def test_the_intent_must_pin_the_metadata(self):
        self.rewrite(lambda cp: cp.update(metadata_sha256="c" * 64))
        self.assert_refused("intent asset does not pin its metadata")

    def test_previous_metadata_copy_must_match_the_previous_sha(self):
        def previous(cp):
            cp["previous"]["metadata_sha256"] = "d" * 64
        self.rewrite(previous)
        self.assert_refused("previous-release metadata differs")


class CheckHeadTest(CheckpointFixture):
    def setUp(self):
        super().setUp()
        self.assertEqual(0, self.create(self.workspace())[0])
        self.fresh = self.root / "fresh"
        self.fresh.mkdir()
        shutil.copy2(self.ws / "previous-resolution.json", self.fresh / "previous-resolution.json")
        (self.fresh / "previous-release").mkdir()
        shutil.copy2(self.ws / "previous-release/release_metadata.json",
                     self.fresh / "previous-release/release_metadata.json")

    def check(self):
        return run_main(["check-head", "--dir", str(self.root / "cp"),
                         "--resolution", str(self.fresh / "previous-resolution.json"),
                         "--head-metadata", str(self.fresh / "previous-release/release_metadata.json")])

    def resolve_to(self, tag, digest):
        (self.fresh / "previous-resolution.json").write_bytes(canonical_bytes(
            {"schema_version": 1, "has_immutable_chain": True, "is_initial": False,
             "tag": tag, "metadata_sha256": digest}))

    def test_an_unchanged_head_passes(self):
        code, _, err = self.check()
        self.assertEqual(0, code, err)

    def test_a_newer_head_is_refused(self):
        newer = "2026-12-10_17-18-47999999999-1"
        self.resolve_to(newer, "e" * 64)
        code, _, err = self.check()
        self.assertEqual(2, code)
        self.assertIn(newer, err)
        self.assertIn("would fork", err)

    def test_this_runs_own_published_release_is_refused(self):
        self.resolve_to(h.TAG, "e" * 64)
        code, _, err = self.check()
        self.assertEqual(2, code)
        self.assertIn("already published", err)

    def test_same_identity_but_other_bytes_is_refused(self):
        (self.fresh / "previous-release/release_metadata.json").write_bytes(b"other")
        code, _, err = self.check()
        self.assertEqual(2, code)
        self.assertIn("differs from the checkpoint copy", err)


class GitHubReadTest(unittest.TestCase):
    """inspect-run and prepare-release through the fake gh."""

    GOOD_STEPS = {rc.EXPORT_STEP: "success", rc.COLLECT_STEP: "success", rc.PUBLISH_STEP: "skipped",
                  rc.CHECKPOINT_UPLOAD_STEP: "success"}

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.runner = h.Runner(Path(self.temporary.name))
        patcher = mock.patch.dict(os.environ, {"PATH": f"{self.runner.bin}{os.pathsep}{os.environ['PATH']}",
                                               "FAKE_GH_STATE": str(self.runner.gh_root)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def inspect(self, *extra):
        output = Path(self.temporary.name) / "inspect-output"
        output.write_text("")
        code, out, err = run_main(["inspect-run", "--repo", h.REPO, "--run-id", str(h.RUN_ID),
                                   "--github-output", str(output), *extra])
        return code, dict(line.split("=", 1) for line in output.read_text().splitlines()), err

    def test_a_failed_release_run_with_a_checkpoint_is_accepted(self):
        self.runner.set_run(self.GOOD_STEPS)
        code, outputs, err = self.inspect()
        self.assertEqual(0, code, err)
        self.assertEqual({"run_attempt": "1", "head_sha": h.TARGET, "display_title": h.RUN_TITLE,
                          "artifact": f"release-checkpoint-{h.RUN_ID}-1"}, outputs)

    def test_the_latest_attempt_is_the_default_and_an_explicit_one_is_honoured(self):
        self.runner.set_run(self.GOOD_STEPS, attempt=2)
        self.assertEqual("2", self.inspect()[1]["run_attempt"])
        code, _, err = self.inspect("--run-attempt", "1")
        self.assertEqual(2, code)
        self.assertIn("failed", err)

    def test_refusals(self):
        cases = {
            "other workflow": ({"path": ".github/workflows/export-benchmark.yml"}, {}, "not .github/workflows/release.yml"),
            "succeeded": ({"conclusion": "success"}, {}, "only a completed, failed run"),
            "still running": ({"status": "in_progress", "conclusion": None}, {}, "only a completed, failed run"),
            "other repository": ({"repository": {"full_name": "x/y"}}, {}, "does not belong"),
            "fork code": ({"head_repository": {"full_name": "x/y"}}, {}, "ran code from"),
            "not dispatched": ({"event": "push"}, {}, "triggered by"),
            "export failed": ({}, {rc.EXPORT_STEP: "failure"}, "not success"),
            "no checkpoint uploaded": ({}, {rc.CHECKPOINT_UPLOAD_STEP: "skipped"}, "not success"),
            "already published": ({}, {rc.PUBLISH_STEP: "success"}, "already published"),
        }
        for name, (run_overrides, step_overrides, fragment) in cases.items():
            with self.subTest(name):
                self.runner.set_run({**self.GOOD_STEPS, **step_overrides}, **run_overrides)
                code, outputs, err = self.inspect()
                self.assertEqual(2, code)
                self.assertIn(fragment, err)
                self.assertEqual({}, outputs)

    def prepare(self, target=h.TARGET):
        return run_main(["prepare-release", "--repo", h.REPO, "--tag", h.TAG, "--target-sha", target])

    def add(self, draft=True, target=h.TARGET, name=None, tag=h.TAG):
        state = self.runner.state()
        release = h.fake_gh.add_release(self.runner.gh_root, state, tag, target, {"a": b"a"}, draft=draft)
        if name is not None:
            release["name"] = name
        self.runner.save(state)
        return release

    def test_nothing_under_the_tag_is_left_alone(self):
        code, _, err = self.prepare()
        self.assertEqual(0, code, err)
        self.assertIn("absent", err)

    def test_this_runs_draft_is_deleted(self):
        self.add(tag="2026-11-01_00-00-1-1", draft=False)   # unrelated, untouched
        draft = self.add()
        code, _, err = self.prepare()
        self.assertEqual(0, code, err)
        self.assertEqual([], self.runner.releases(h.TAG))
        self.assertEqual(1, len(self.runner.state()["releases"]))
        self.assertIn(["api", "-X", "DELETE", f"repos/{h.REPO}/releases/{draft['id']}"], self.runner.calls())

    def test_refusals_write_nothing(self):
        cases = {
            "published": (lambda: self.add(draft=False), "already published"),
            "foreign draft target": (lambda: self.add(target="b" * 40), "not this run's draft"),
            "foreign draft title": (lambda: self.add(name="Something else"), "not this run's draft"),
            "two drafts": (lambda: (self.add(), self.add()), "2 draft releases"),
            "bare tag": (lambda: self.runner.save({**self.runner.state(), "refs": {h.TAG: h.TARGET}}),
                         "exists without a published release"),
        }
        for name, (arrange, fragment) in cases.items():
            with self.subTest(name):
                state = self.runner.state()
                state.update(releases=[], refs={})
                self.runner.save(state)
                arrange()
                before = self.runner.state()
                self.runner.reset_calls()
                code, _, err = self.prepare()
                self.assertEqual(2, code)
                self.assertIn(fragment, err)
                self.assertEqual(before, self.runner.state())
                self.assertEqual([], [c for c in self.runner.calls() if "DELETE" in c])

    def test_a_delete_that_did_not_happen_is_caught(self):
        self.add()
        self.runner.fault(delete_noop=True)
        code, _, err = self.prepare()
        self.assertEqual(2, code)
        self.assertIn("still exists", err)


class StepNameContractTest(unittest.TestCase):
    """The recovery reads these release.yml steps back by name."""

    def test_every_step_name_the_recovery_reads_exists_in_release_yml(self):
        names = [s["name"] for s in h.parse_steps(
            (h.HERE / ".github/workflows/release.yml").read_text(encoding="utf-8"))]
        for name in (rc.EXPORT_STEP, rc.COLLECT_STEP, rc.PUBLISH_STEP, rc.CHECKPOINT_UPLOAD_STEP):
            self.assertEqual(1, names.count(name), name)
        self.assertLess(names.index(rc.EXPORT_STEP), names.index(rc.COLLECT_STEP))
        self.assertLess(names.index(rc.PUBLISH_STEP), names.index(rc.CHECKPOINT_UPLOAD_STEP))


if __name__ == "__main__":
    unittest.main()
