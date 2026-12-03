"""release.yml's publish half and publish-recovery.yml, end to end (issue #8, E15).

Both workflow files are executed step by step from their own YAML (see
release_test_harness.WorkflowRun) against a stateful fake GitHub:

* BaselineDifferentialTest: release.yml now calls publish_release.sh where it
  used to carry inline blocks.  The pre-E15 workflow (BASELINE_COMMIT) and the
  current one run on identical inputs and must make the same gh calls, write
  the same step outputs and leave the same release and the same files.  The
  one intended difference is the previous-release metadata download, which the
  resolver now writes itself from the bytes it verified.
* RecoveryTest: faults injected before, during and after the upload, the
  read-back and the publish; every failed run that had finished its export
  leaves a checkpoint, and publish-recovery.yml turns it into exactly the
  release an unfaulted run publishes, byte for byte, once, without exporting
  again.  Where the state is not safe to continue (already published, chain
  head moved) it refuses without writing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import issue8_baseline
import release_checkpoint as rc
import release_test_harness as h

RECOVERY_SHA = "f" * 40          # the recovery's own checkout: never the release target
RECOVERY_RUN_ID = 5555

RELEASE_REAL = {
    "Validate optional orchestration identity",
    "Resolve the exact previous immutable release",
    "Generate full machine changelog and filtered forum copy",
    "Build canonical release metadata",
    "Build immutable downstream intent",
    "Create draft and upload immutable assets",
    "Download and verify every uploaded asset",
    "Publish verified release last",
    "Save the publish checkpoint",
}
RECOVERY_REAL = {
    "Verify the failed run through the Actions API",
    "Verify every checkpoint file and restore the reusable inputs",
    "Resolve the exact previous immutable release",
    "Require the chain head the failed run built on",
    "Read the release under the tag before writing",
    "Generate full machine changelog and filtered forum copy",
    "Build canonical release metadata",
    "Build immutable downstream intent",
    "Create draft and upload immutable assets",
    "Download and verify every uploaded asset",
    "Require the same chain head immediately before publishing",
    "Publish verified release last",
}
FORUM = "Announce new books and new versions on the forum"
DISPATCH = "Dispatch exact manual-link synchronization"


def bash_has_mapfile() -> bool:
    return h.tool_works(["bash", "-c", "mapfile -t x < /dev/null"])


def tar_has_zstd() -> bool:
    return h.tool_works(["bash", "-c", "set -o pipefail; tar -cf - -T /dev/null | zstd -q | tar --zstd -tf -"])


def writes(calls):
    """The gh calls that change a release."""
    return [c for c in calls
            if c[:2] in (["release", "create"], ["release", "upload"], ["release", "edit"])
            or c[:3] == ["api", "-X", "DELETE"]]


class Scenario:
    """One Runner: a previous published release, then release.yml, then maybe recovery."""

    def __init__(self, root: Path, name: str):
        self.root = root / name
        self.root.mkdir()
        self.runner = h.Runner(self.root)
        self.previous_sha = self.runner.publish_previous()
        self.artifacts: dict[str, Path] = {}
        self.side_effects: list[tuple[str, str]] = []   # (workflow, FORUM|DISPATCH)

    def _record(self, label):
        def handler(run, step, env):
            self.side_effects.append((label, step["name"]))
            return 0, {}
        return handler

    def release(self, hooks=None, *, inputs=None, text=None, real=RELEASE_REAL, dispatch_code=0):
        ws = self.runner.workspace("release-ws")

        def collect(run, step, env):
            self.runner.place_export(ws)
            return 0, {}

        def upload_checkpoint(run, step, env):
            name = run.substitute(step["with"]["name"])
            self.artifacts[name] = self.root / "artifacts" / name
            shutil.copytree(ws / step["with"]["path"], self.artifacts[name])
            return 0, {}

        def dispatch(run, step, env):
            self.side_effects.append(("release", step["name"]))
            return dispatch_code, {}

        handlers = {
            "Compute immutable tag": lambda run, step, env: (0, {"tag": h.TAG}),
            "Collect required release inputs": collect,
            "Upload the publish checkpoint": upload_checkpoint,
            FORUM: self._record("release"),
            DISPATCH: dispatch,
        }
        github = {"token": "fake", "repository": h.REPO, "run_id": h.RUN_ID,
                  "run_attempt": h.RUN_ATTEMPT, "sha": h.TARGET}
        inputs = inputs or {"post_to_forum": True, "allow_initial_baseline": False,
                            "orchestration_id": h.ORCHESTRATION, "timezone": "Asia/Jerusalem"}
        run = h.WorkflowRun(self.runner, ".github/workflows/release.yml", ws, github=github,
                            inputs=inputs, handlers=handlers, run_for_real=real, hooks=hooks, text=text)
        run.run()
        self.ws = ws
        self.release_run = run
        if run.failed:
            outcomes = dict(run.log)
            self.runner.set_run({name: outcomes.get(name, "skipped") for name in (
                rc.EXPORT_STEP, rc.COLLECT_STEP, rc.PUBLISH_STEP, rc.CHECKPOINT_UPLOAD_STEP, DISPATCH)})
        return run

    def recover(self, hooks=None, run_attempt=""):
        ws = self.runner.workspace("recovery-ws")

        def download(run, step, env):
            name = run.substitute(step["with"]["name"])
            if run.substitute(step["with"]["run-id"]) != str(h.RUN_ID) or name not in self.artifacts:
                return 1, {}
            shutil.copytree(self.artifacts[name], ws / step["with"]["path"])
            return 0, {}

        handlers = {"Download the checkpoint": download, FORUM: self._record("recovery"),
                    DISPATCH: self._record("recovery")}
        github = {"token": "fake", "repository": h.REPO, "run_id": RECOVERY_RUN_ID,
                  "run_attempt": 1, "sha": RECOVERY_SHA}
        inputs = {"run_id": str(h.RUN_ID), "run_attempt": run_attempt}
        self.runner.fault()
        run = h.WorkflowRun(self.runner, ".github/workflows/publish-recovery.yml", ws, github=github,
                            inputs=inputs, handlers=handlers, run_for_real=RECOVERY_REAL, hooks=hooks)
        self.recovery_ws = ws
        return run.run()

    def published(self) -> dict[str, bytes]:
        releases = self.runner.releases(h.TAG)
        assert len(releases) == 1 and releases[0]["draft"] is False, releases
        return self.runner.release_files(h.TAG)


@unittest.skipUnless(bash_has_mapfile() and shutil.which("jq") and tar_has_zstd(),
                     "needs bash >= 4, jq, zstd and tar --zstd")
class RecoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        reference = Scenario(cls.root, "reference")
        run = reference.release()
        assert not run.failed, run.log
        cls.reference = reference.published()
        cls.reference_release = reference.runner.releases(h.TAG)[0]
        cls.reference_effects = reference.side_effects

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def scenario(self, name):
        return Scenario(self.root, name)

    def assert_recovered(self, s: Scenario, recovery):
        self.assertFalse(recovery.failed, "\n".join(
            f"{name}: {outcome}\n{recovery.output.get(name, '')}" for name, outcome in recovery.log))
        self.assertEqual(self.reference, s.published())
        release = s.runner.releases(h.TAG)[0]
        self.assertEqual(h.TARGET, release["target"])
        self.assertEqual(self.reference_release["notes"], release["notes"])
        self.assertEqual(h.TARGET, s.runner.state()["refs"][h.TAG])
        # The archive the export compressed, never a recomputed one.
        self.assertEqual(s.runner.archive_bytes, s.published()[f"sefaria-exports-{h.TAG}.tar.zst"])
        metadata = json.loads(s.published()["release_metadata.json"])
        self.assertEqual((h.RUN_ID, h.RUN_ATTEMPT, h.TARGET),
                         (metadata["run_id"], metadata["run_attempt"], metadata["source_commit"]))
        # Forum and dispatch exactly once, by the recovery.
        self.assertEqual([("recovery", FORUM), ("recovery", DISPATCH)], s.side_effects)

    def fail_and_recover(self, name, hooks):
        s = self.scenario(name)
        run = s.release(hooks)
        self.assertTrue(run.failed)
        self.assertEqual("success", run.outcome("Save the publish checkpoint"))
        self.assertEqual([f"release-checkpoint-{h.RUN_ID}-{h.RUN_ATTEMPT}"], list(s.artifacts))
        self.assertEqual([], s.side_effects)
        return s, s.recover()

    def test_changelog_failure_is_regenerated_from_the_archive(self):
        def fail_download(run):
            run.runner.fault(download_fail=True)
        s, recovery = self.fail_and_recover(
            "changelog", {"Generate full machine changelog and filtered forum copy": fail_download})
        cp = json.loads((s.artifacts[next(iter(s.artifacts))] / "checkpoint.json").read_text())
        self.assertEqual({"changelog": False, "metadata": False, "downstream_intent": False}, cp["completed"])
        self.assertEqual("success", recovery.outcome("Generate full machine changelog and filtered forum copy"))
        self.assert_recovered(s, recovery)
        # The exact edition title is only inside the export: without the
        # unpacked archive the changelog would have fallen back to the filename.
        self.assertIn("Some (Exact) Edition",
                      json.dumps(json.loads(s.published()["changelog_diff.json"]), ensure_ascii=False))

    def test_metadata_failure_leaves_no_half_written_input_behind(self):
        def block(run):
            (run.ws / "release_metadata.json").mkdir()

        def unblock(run):
            (run.ws / "release_metadata.json").rmdir()
        s, recovery = self.fail_and_recover("metadata", {
            "Build canonical release metadata": block, "Save the publish checkpoint": unblock})
        self.assertEqual("failure", s.release_run.outcome("Build canonical release metadata"))
        self.assertEqual("skipped", recovery.outcome("Generate full machine changelog and filtered forum copy"))
        self.assert_recovered(s, recovery)

    def test_partial_upload_draft_is_replaced(self):
        s = self.scenario("partial")
        run = s.release({"Create draft and upload immutable assets":
                         lambda run: run.runner.fault(upload_fail_after=3)})
        self.assertTrue(run.failed)
        (draft,) = s.runner.releases(h.TAG)
        self.assertTrue(draft["draft"])
        self.assertEqual(3, len(draft["assets"]))
        recovery = s.recover()
        self.assert_recovered(s, recovery)
        deletes = [c for c in s.runner.calls() if c[:3] == ["api", "-X", "DELETE"]]
        self.assertEqual(1, len(deletes))

    def test_upload_with_a_lost_response_is_read_before_it_is_redone(self):
        def late(run):
            run.runner.fault(upload_fail_late=True)
        s = self.scenario("late")
        run = s.release({"Create draft and upload immutable assets": late})
        self.assertTrue(run.failed)
        draft = s.runner.releases(h.TAG)
        self.assertEqual(1, len(draft))
        self.assertTrue(draft[0]["draft"])
        self.assertEqual(len(self.reference), len(draft[0]["assets"]))
        self.assert_recovered(s, s.recover())

    def test_read_back_mismatch_is_recovered_from_the_checkpoint(self):
        def corrupt(run):
            run.runner.fault()
            (release,) = run.runner.releases(h.TAG)
            (asset,) = [a for a in release["assets"] if a["name"] == "CHANGELOG.md"]
            (run.runner.gh_root / "blobs" / str(asset["id"])).write_bytes(b"corrupted in transit")
        s, recovery = self.fail_and_recover("verify", {"Download and verify every uploaded asset": corrupt})
        self.assertEqual("failure", s.release_run.outcome("Download and verify every uploaded asset"))
        self.assert_recovered(s, recovery)

    def test_publish_failure_before_taking_effect(self):
        s, recovery = self.fail_and_recover(
            "publish", {"Publish verified release last": lambda run: run.runner.fault(edit_fail=True)})
        self.assert_recovered(s, recovery)

    def test_publish_that_took_effect_is_never_rewritten(self):
        s = self.scenario("published")
        run = s.release({"Publish verified release last": lambda run: run.runner.fault(edit_lost=True)})
        self.assertTrue(run.failed)
        before = s.runner.state()["releases"]
        s.runner.reset_calls()
        recovery = s.recover()
        self.assertTrue(recovery.failed)
        self.assertEqual("failure", recovery.outcome("Require the chain head the failed run built on"))
        self.assertIn("already published", recovery.output["Require the chain head the failed run built on"])
        self.assertEqual(before, s.runner.state()["releases"])
        self.assertEqual([], writes(s.runner.calls()))
        self.assertEqual([], s.side_effects)

    def test_a_moved_chain_head_stops_the_recovery_before_any_write(self):
        s = self.scenario("moved")
        run = s.release({"Create draft and upload immutable assets":
                         lambda run: run.runner.fault(upload_fail_after=2)})
        self.assertTrue(run.failed)
        # A newer weekly published on top of the same previous release.
        newer = "2026-12-10_17-18-47999999999-1"
        s.runner.fault()
        s.runner.publish_previous(tag=newer, previous=(h.PREV_TAG, s.previous_sha), run_id=47999999999)
        before = s.runner.state()["releases"]
        s.runner.reset_calls()
        recovery = s.recover()
        self.assertTrue(recovery.failed)
        self.assertEqual("failure", recovery.outcome("Require the chain head the failed run built on"))
        self.assertIn(newer, recovery.output["Require the chain head the failed run built on"])
        self.assertEqual(before, s.runner.state()["releases"])
        self.assertEqual([], writes(s.runner.calls()))
        self.assertEqual([], s.side_effects)

    def test_a_failed_dispatch_after_publish_leaves_no_checkpoint(self):
        s = self.scenario("dispatch")
        run = s.release(dispatch_code=1)
        self.assertTrue(run.failed)
        self.assertEqual("skipped", run.outcome("Save the publish checkpoint"))
        self.assertEqual({}, s.artifacts)
        self.assertEqual(self.reference, s.published())

    def test_an_export_failure_leaves_no_checkpoint(self):
        s = self.scenario("export")
        real = set(RELEASE_REAL)
        text = (h.HERE / ".github/workflows/release.yml").read_text(encoding="utf-8")
        # Make the export step itself fail: it is a no-op handler otherwise.
        text = text.replace("run: docker compose up --abort-on-container-exit --no-attach mongodb",
                            "run: exit 1")
        real.add("Run export pipeline via Docker Compose")
        run = s.release(text=text, real=real)
        self.assertTrue(run.failed)
        self.assertEqual("skipped", run.outcome("Save the publish checkpoint"))
        self.assertEqual({}, s.artifacts)

    def test_a_successful_run_saves_nothing(self):
        s = self.scenario("green")
        run = s.release()
        self.assertFalse(run.failed)
        self.assertEqual("skipped", run.outcome("Save the publish checkpoint"))
        self.assertEqual("skipped", run.outcome("Upload the publish checkpoint"))
        self.assertFalse((s.ws / "release-checkpoint").exists())


@unittest.skipUnless(bash_has_mapfile() and shutil.which("jq") and tar_has_zstd(),
                     "needs bash >= 4, jq, zstd and tar --zstd")
class BaselineDifferentialTest(unittest.TestCase):
    """Pre-E15 inline blocks vs publish_release.sh, through the same fake GitHub."""

    def setUp(self):
        source = issue8_baseline.baseline_source(".github/workflows/release.yml")
        if source is None:
            self.skipTest("baseline commit is not available in this checkout")
        self.baseline_text = source.decode("utf-8")
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def run_both(self, name, hooks=None):
        results = {}
        for label, text in (("baseline", self.baseline_text), ("current", None)):
            s = Scenario(self.root, f"{name}-{label}")
            run = s.release(hooks, text=text)
            results[label] = (s, run)
        return results

    @staticmethod
    def without_previous_download(calls):
        return [c for c in calls
                if c[:2] != ["release", "download"] or "release_metadata.json" not in c]

    def compare(self, results):
        (old, old_run), (new, new_run) = results["baseline"], results["current"]
        # From the chain-head resolution on: the steps before it (disk, image
        # build inputs) are other E-items' changes and never touch a release.
        def publish_half(log, shared):
            names = [n for n, _ in log]
            start = names.index("Resolve the exact previous immutable release")
            return [(n, o) for n, o in log[start:] if n in shared]
        shared = {n for n, _ in old_run.log}
        self.assertEqual(publish_half(old_run.log, shared), publish_half(new_run.log, shared))
        def calls(s):
            # Absolute workspace paths (22_generate_changelog.sh's -D) differ
            # only by the scenario directory.
            return [[a.replace(str(s.root), "<root>") for a in c] for c in s.runner.calls()]
        self.assertEqual(self.without_previous_download(calls(old)), calls(new))
        # The only gh call that disappeared is the second download of the
        # previous release's metadata, which the resolver now writes itself.
        dropped = [c for c in calls(old) if c not in calls(new)]
        self.assertEqual([["release", "download", h.PREV_TAG, "--pattern", "release_metadata.json",
                           "--dir", "previous-release"]], dropped)
        for sid in ("previous", "changelog", "metadata", "downstream_intent", "upload", "verify", "publish"):
            old_step = old_run.context["steps"].get(sid)
            new_step = new_run.context["steps"][sid]
            if old_step is not None:
                self.assertEqual(old_step, new_step, sid)
            else:
                # Steps that had no id before E15: same outcome, no outputs.
                self.assertEqual({}, new_step["outputs"], sid)
        old_state, new_state = old.runner.state(), new.runner.state()
        self.assertEqual(old_state["releases"], new_state["releases"])
        self.assertEqual(old_state["refs"], new_state["refs"])
        skip = ("release-checkpoint/",)
        old_files = h.describe_tree(old.ws, skip)
        new_files = {k: v for k, v in h.describe_tree(new.ws, skip).items() if k not in h.TOOLING}
        old_files = {k: v for k, v in old_files.items() if k not in h.TOOLING}
        self.assertEqual(old_files, new_files)
        return old_run, new_run

    def test_happy_path_is_identical(self):
        old_run, new_run = self.compare(self.run_both("green"))
        self.assertFalse(old_run.failed)
        self.assertFalse(new_run.failed)

    def test_existing_tag_is_refused_identically(self):
        def squat(run):
            state = run.runner.state()
            h.fake_gh.add_release(run.runner.gh_root, state, h.TAG, h.TARGET, {}, draft=True)
            run.runner.save(state)
        old_run, new_run = self.compare(self.run_both("squat", {"Create draft and upload immutable assets": squat}))
        self.assertEqual("failure", new_run.outcome("Create draft and upload immutable assets"))

    def test_read_back_mismatch_fails_identically(self):
        def corrupt(run):
            (release,) = [r for r in run.runner.state()["releases"] if r["tag"] == h.TAG]
            (asset,) = [a for a in release["assets"] if a["name"] == "forum_changelog_diff.json"]
            (run.runner.gh_root / "blobs" / str(asset["id"])).write_bytes(b"{}")
        old_run, new_run = self.compare(self.run_both("verify", {"Download and verify every uploaded asset": corrupt}))
        self.assertEqual("failure", new_run.outcome("Download and verify every uploaded asset"))

    def test_wrong_tag_target_after_publish_fails_identically(self):
        def retarget(run):
            state = run.runner.state()
            for release in state["releases"]:
                if release["tag"] == h.TAG:
                    release["target"] = "e" * 40
            run.runner.save(state)
        old_run, new_run = self.compare(self.run_both("target", {"Publish verified release last": retarget}))
        self.assertEqual("failure", new_run.outcome("Publish verified release last"))


if __name__ == "__main__":
    unittest.main()
