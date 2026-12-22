import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import reconcile_downstream as reconciler


class ReconcileDownstreamTest(unittest.TestCase):
    sha = "a" * 64
    tag = "2026-07-21_03-00-123-1"

    def release(self):
        intent_asset = {
            "name": f"downstream-intent-{self.sha}.json",
            "size": 2,
            "digest": "sha256:" + "b" * 64,
        }
        metadata_asset = {
            "name": "release_metadata.json",
            "size": 2,
            "digest": "sha256:" + self.sha,
        }
        return reconciler.ReleaseIntent(
            self.tag,
            "2026-07-21T03:00:00Z",
            self.sha,
            intent_asset,
            metadata_asset,
            (intent_asset, metadata_asset),
        )

    def root_run(self, **changes):
        value = {
            "id": 987,
            "title": self.release().root_title,
            "status": "completed",
            "conclusion": "success",
            "attempt": 1,
            "event": "workflow_dispatch",
            "created_at": "2026-07-21T03:01:00Z",
        }
        value.update(changes)
        return value

    def intent(self):
        return {
            "target_workflow": "sync-manual-links.yml",
            "target_repo": "Otzaria/otzaria-library",
            "source_tag": self.tag,
            "source_release_metadata_sha256": self.sha,
            "source_run_id": 123,
            "source_run_attempt": 1,
            "correlation_id": self.release().correlation_id,
        }

    def test_release_title_is_exact_and_attempt_scoped(self):
        release = self.release()
        self.assertEqual((123, 1), release.run_identity)
        self.assertEqual(
            f"sync-manual-links correlation=sefaria:123:1:{self.tag}:{self.sha}",
            release.root_title,
        )

    @mock.patch.object(reconciler, "dispatch")
    @mock.patch.object(reconciler, "verify_local_release")
    def test_missing_root_is_verified_then_dispatched_once(self, verify, dispatch):
        verify.return_value = self.intent()
        result = reconciler.reconcile_one("Otzaria/SefariaExport", self.release(), {})
        self.assertEqual("dispatched", result)
        verify.assert_called_once()
        dispatch.assert_called_once_with(self.intent())

    @mock.patch.object(reconciler, "verify_local_release")
    def test_active_and_successful_roots_are_noops(self, verify):
        release = self.release()
        active = self.root_run(status="waiting", conclusion=None)
        self.assertEqual(
            "active:waiting",
            reconciler.reconcile_one("Otzaria/SefariaExport", release, {release.root_title: [active]}),
        )
        self.assertEqual(
            "complete",
            reconciler.reconcile_one(
                "Otzaria/SefariaExport", release, {release.root_title: [self.root_run()]}
            ),
        )
        verify.assert_not_called()

    @mock.patch.object(reconciler, "gh_lines")
    @mock.patch.object(reconciler, "verify_local_release")
    def test_failed_root_is_verified_and_bounded_before_rerun(self, verify, gh_lines):
        release = self.release()
        verify.return_value = self.intent()
        failed = self.root_run(conclusion="failure", attempt=2)
        self.assertEqual(
            "rerun:3",
            reconciler.reconcile_one(
                "Otzaria/SefariaExport", release, {release.root_title: [failed]}
            ),
        )
        gh_lines.assert_called_once_with(
            ["run", "rerun", "987", "-R", "Otzaria/otzaria-library"]
        )

    def reconcile_cancelled(self, *jobs, attempt=1):
        """The result for a cancelled root whose jobs API calls answer `jobs`, and the gh calls made."""
        release, calls, answers = self.release(), [], list(jobs)

        def gh(args):
            calls.append(args)
            if args[0] != "api":
                return []
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        cancelled = self.root_run(conclusion="cancelled", attempt=attempt)
        with mock.patch.object(reconciler, "gh_lines", side_effect=gh), \
                mock.patch.object(reconciler, "verify_local_release", return_value=self.intent()), \
                mock.patch("builtins.print") as printed:
            result = reconciler.reconcile_one(
                "Otzaria/SefariaExport", release, {release.root_title: [cancelled]}
            )
        return result, calls, " ".join(str(call.args[0]) for call in printed.call_args_list)

    def test_a_cancelled_root_is_not_rerun(self):
        # Run 50632836832 was cancelled and came back within the half hour, up to a push to main.
        for jobs in (
            (["55"], ["The operation was canceled."]),
            ([],),
            (reconciler.ReconcileError("HTTP 502"),),
            (["55"], reconciler.ReconcileError("HTTP 502")),
        ):
            for attempt in (1, reconciler.MAX_RERUN_ATTEMPTS):
                with self.subTest(jobs=jobs, attempt=attempt):
                    result, calls, printed = self.reconcile_cancelled(*jobs, attempt=attempt)
                    self.assertEqual("cancelled:by operator", result)
                    self.assertFalse([call for call in calls if call[0] == "run"])
                    self.assertIn("::warning::", printed)
                    self.assertIn("gh run rerun 987 -R Otzaria/otzaria-library", printed)

    def test_a_root_whose_runner_was_shut_down_is_still_rerun(self):
        for note in (
            "The runner has received a shutdown signal. This can happen when the runner service is stopped",
            "The self-hosted runner lost communication with the server.",
        ):
            with self.subTest(note=note):
                result, calls, _ = self.reconcile_cancelled(["55", "56"], ["canceled"], [note])
                self.assertEqual("rerun:2", result)
                self.assertEqual(["run", "rerun", "987", "-R", "Otzaria/otzaria-library"], calls[-1])

    @mock.patch.object(reconciler, "gh_lines")
    @mock.patch.object(reconciler, "verify_local_release")
    def test_shutdown_evidence_is_attempt_scoped_and_stops_reading_once_found(self, verify, gh):
        gh.side_effect = [["55", "56", "57"], ["canceled"],
                          ["THE RUNNER HAS RECEIVED A SHUTDOWN SIGNAL"], []]
        release = self.release()
        result = reconciler.reconcile_one("Otzaria/SefariaExport", release, {
            release.root_title: [self.root_run(conclusion="cancelled", attempt=2)]
        })
        self.assertEqual("rerun:3", result)
        self.assertEqual(4, gh.call_count)  # jobs, two annotation lists, rerun
        for call in gh.call_args_list[:-1]:
            self.assertIn("--paginate", call.args[0])
        self.assertIn("/attempts/2/jobs?per_page=100", gh.call_args_list[0].args[0][2])
        self.assertFalse(any("/check-runs/57/" in " ".join(call.args[0]) for call in gh.call_args_list))
        verify.assert_called_once()

    @mock.patch.object(reconciler, "gh_lines")
    @mock.patch.object(reconciler, "verify_local_release")
    def test_runner_loss_at_the_attempt_limit_is_not_rerun(self, verify, gh):
        gh.side_effect = [["55"], ["lost communication with the server"]]
        release = self.release()
        with self.assertRaises(reconciler.ExhaustedIntent):
            reconciler.reconcile_one("Otzaria/SefariaExport", release, {
                release.root_title: [self.root_run(conclusion="cancelled", attempt=3)]
            })
        self.assertFalse(any(call.args[0][0] == "run" for call in gh.call_args_list))
        verify.assert_not_called()

    @mock.patch.object(reconciler, "gh_lines")
    @mock.patch.object(reconciler, "verify_local_release")
    def test_manual_rerun_is_observed_again_without_remembering_the_old_cancellation(self, verify, gh):
        release = self.release()
        with mock.patch("builtins.print"):
            for attempt, notes, expected in ((1, ["The operation was canceled."], "cancelled:by operator"),
                                             (2, ["lost communication with the server"], "rerun:3")):
                gh.side_effect = [["55"], notes, []]
                result = reconciler.reconcile_one("Otzaria/SefariaExport", release, {
                    release.root_title: [self.root_run(conclusion="cancelled", attempt=attempt)]
                })
                self.assertEqual(expected, result)
        verify.assert_called_once()
        for state in (self.root_run(status="in_progress", conclusion=None, attempt=3),
                      self.root_run(attempt=3)):
            gh.reset_mock()
            reconciler.reconcile_one("Otzaria/SefariaExport", release, {release.root_title: [state]})
            gh.assert_not_called()

    @mock.patch.object(reconciler, "gh_lines")
    @mock.patch.object(reconciler, "verify_local_release")
    def test_an_unreadable_later_annotation_list_does_not_authorize_a_rerun(self, verify, gh):
        gh.side_effect = [["55", "56"], ["The operation was canceled."],
                          reconciler.ReconcileError("HTTP 502")]
        release = self.release()
        with mock.patch("builtins.print"):
            result = reconciler.reconcile_one("Otzaria/SefariaExport", release, {
                release.root_title: [self.root_run(conclusion="cancelled")]
            })
        self.assertEqual("cancelled:by operator", result)
        verify.assert_not_called()
        self.assertFalse(any(call.args[0][0] == "run" for call in gh.call_args_list))

    @mock.patch.object(reconciler, "verify_local_release")
    def test_exhausted_or_duplicate_roots_fail_closed(self, verify):
        release = self.release()
        with self.assertRaises(reconciler.ExhaustedIntent):
            reconciler.reconcile_one(
                "Otzaria/SefariaExport",
                release,
                {release.root_title: [self.root_run(conclusion="failure", attempt=3)]},
            )
        with self.assertRaises(reconciler.ReconcileError):
            reconciler.reconcile_one(
                "Otzaria/SefariaExport",
                release,
                {
                    release.root_title: [
                        self.root_run(conclusion="failure"),
                        self.root_run(id=988, conclusion="cancelled"),
                    ]
                },
            )
        verify.assert_not_called()

    @mock.patch.object(reconciler, "verify_local_release")
    def test_duplicate_roots_are_complete_after_exact_recovery_succeeds(self, verify):
        release = self.release()
        result = reconciler.reconcile_one(
            "Otzaria/SefariaExport",
            release,
            {
                release.root_title: [
                    self.root_run(conclusion="failure"),
                    self.root_run(id=988),
                ]
            },
        )
        self.assertEqual("complete", result)
        verify.assert_not_called()

    @mock.patch.object(reconciler, "load_acknowledgements", return_value={})
    @mock.patch.object(reconciler, "target_runs")
    @mock.patch.object(reconciler, "published_intents")
    def test_full_scan_dead_letters_exhausted_but_exact_tag_fails(
        self, published_intents, target_runs, load_acknowledgements
    ):
        # Empty store on purpose: with the committed one this scan would also
        # print a *stale* acknowledgement warning, whose text contains "terminal
        # dead letter" too, and the assertion below would stop distinguishing
        # the unacknowledged-dead-letter path it exists to guard.
        release = self.release()
        failed = self.root_run(conclusion="failure", attempt=3)
        published_intents.return_value = [release]
        target_runs.return_value = {release.root_title: [failed]}

        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = reconciler.main(["--source-repo", "Otzaria/SefariaExport"])
        self.assertEqual(1, result)
        self.assertIn(
            f"::error::{release.tag}: terminal dead letter: "
            "root 987 exhausted 3 attempts (failure)",
            stdout.getvalue(),
        )
        self.assertIn("1 unacknowledged terminal dead letter(s)", stderr.getvalue())

        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = reconciler.main(
                [
                    "--source-repo",
                    "Otzaria/SefariaExport",
                    "--tag",
                    release.tag,
                ]
            )
        self.assertEqual(1, result)
        self.assertIn("exhausted 3 attempts", stderr.getvalue())

    def test_prepublication_or_non_dispatch_root_is_rejected(self):
        release = self.release()
        for run in (
            self.root_run(created_at="2026-07-21T02:59:59Z"),
            self.root_run(event="repository_dispatch"),
        ):
            with self.subTest(run=run):
                with self.assertRaises(reconciler.ReconcileError):
                    reconciler.reconcile_one(
                        "Otzaria/SefariaExport", release, {release.root_title: [run]}
                    )

    def test_timestamps_must_be_exact_utc_seconds(self):
        self.assertEqual(
            "+00:00",
            reconciler.parse_github_timestamp("2026-07-21T03:00:00Z").strftime("%z")[:3]
            + ":00",
        )
        for value in ("2026-07-21 03:00:00", "2026-07-21T03:00:00", "not-a-date"):
            with self.subTest(value=value), self.assertRaises(reconciler.ReconcileError):
                reconciler.parse_github_timestamp(value)

    @mock.patch.object(reconciler, "gh_lines")
    def test_release_listing_ignores_legacy_and_requires_unique_intent(self, gh_lines):
        legacy = {
            "tag": "legacy",
            "published_at": "2026-07-20T00:00:00Z",
            "assets": [{"name": "old-display.txt", "size": 1, "digest": None}],
        }
        current = {
            "tag": self.tag,
            "published_at": "2026-07-21T03:00:00Z",
            "assets": list(self.release().api_assets),
        }
        gh_lines.return_value = [json.dumps(legacy), json.dumps(current)]
        result = reconciler.published_intents("Otzaria/SefariaExport")
        self.assertEqual([self.release()], result)

        current["assets"].append(dict(current["assets"][0]))
        gh_lines.return_value = [json.dumps(current)]
        with self.assertRaises(reconciler.ReconcileError):
            reconciler.published_intents("Otzaria/SefariaExport")

    @mock.patch.object(reconciler, "gh_lines")
    def test_api_listing_failure_or_malformed_run_never_means_zero(self, gh_lines):
        gh_lines.side_effect = reconciler.ReconcileError("API unavailable")
        with self.assertRaises(reconciler.ReconcileError):
            reconciler.target_runs()
        gh_lines.side_effect = None
        gh_lines.return_value = [json.dumps({"id": 1})]
        with self.assertRaises(reconciler.ReconcileError):
            reconciler.target_runs()

    @mock.patch.object(reconciler, "gh_lines")
    def test_dispatch_uses_argv_and_does_not_retry_ambiguous_failure(self, gh_lines):
        gh_lines.side_effect = reconciler.ReconcileError("response lost")
        with self.assertRaises(reconciler.ReconcileError):
            reconciler.dispatch(self.intent())
        self.assertEqual(1, gh_lines.call_count)
        argv = gh_lines.call_args.args[0]
        self.assertEqual(["workflow", "run", "sync-manual-links.yml"], argv[:3])
        self.assertIn(f"correlation_id={self.release().correlation_id}", argv)


if __name__ == "__main__":
    unittest.main()
