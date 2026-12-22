"""perf_report.py, record_environment.py and the entrypoint's accounting (E01/E02).

The properties that matter: every step's status passes through unchanged, a
failed run still leaves a report naming the failed step, nothing is ever
written under exports/ (it is hashed into manifest.txt), and the accounting
itself never fails a step.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PERF = ROOT / "perf_report.py"
sys.path.insert(0, str(ROOT))
import perf_report  # noqa: E402

LINUX = sys.platform.startswith("linux")


class _TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="perf-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.perf = self.tmp / "output" / "performance"
        self.env = dict(os.environ)
        for name in ("GITHUB_WORKSPACE", "SEFARIA_EXPORT_BASE", "PERF_OUTER_T0"):
            self.env.pop(name, None)
        self.env.update(PERF_DIR=str(self.perf), SEFARIA_EXPORT_PATH=str(self.tmp / "exports"))

    def step(self, name, *argv, env=None):
        return subprocess.run([sys.executable, str(PERF), "step", "--name", name, "--", *argv],
                              cwd=self.tmp, env=env or self.env, capture_output=True, text=True)

    def steps(self):
        return [json.loads(line) for line in (self.perf / "steps.jsonl").read_text().splitlines()]


class StepWrapperTest(_TempDirTest):
    def test_exit_status_passes_through_and_is_recorded(self):
        self.assertEqual(0, self.step("ok", "true").returncode)
        self.assertEqual(3, self.step("bad", "sh", "-c", "exit 3").returncode)
        records = self.steps()
        self.assertEqual(["ok", "bad"], [r["name"] for r in records])
        self.assertEqual([0, 3], [r["exit_status"] for r in records])
        for record in records:
            self.assertGreaterEqual(record["wall_s"], 0)
            self.assertIn("user_s", record)
            self.assertIn("max_rss_bytes", record)

    def test_a_signal_is_reported_the_way_a_shell_reports_it(self):
        result = self.step("killed", "sh", "-c", "kill -TERM $$")
        self.assertEqual(128 + signal.SIGTERM, result.returncode)
        record = self.steps()[0]
        self.assertEqual(128 + signal.SIGTERM, record["exit_status"])
        self.assertEqual(signal.SIGTERM, record["signal"])

    def test_a_missing_command_is_127_and_still_recorded(self):
        result = self.step("missing", str(self.tmp / "no-such-command"))
        self.assertEqual(127, result.returncode)
        self.assertEqual(127, self.steps()[0]["exit_status"])

    def test_without_perf_dir_it_is_the_command_itself(self):
        env = dict(self.env)
        env.pop("PERF_DIR")
        result = self.step("plain", "sh", "-c", "echo out; exit 5", env=env)
        self.assertEqual(5, result.returncode)
        self.assertEqual("out\n", result.stdout)
        self.assertFalse(self.perf.exists())

    def test_the_child_keeps_stdout_and_stderr(self):
        result = self.step("io", "sh", "-c", "echo to-out; echo to-err >&2")
        self.assertEqual("to-out\n", result.stdout)
        self.assertIn("to-err", result.stderr)

    def test_peak_rss_covers_grandchildren(self):
        code = "b = bytearray(64 * 1024 * 1024); b[::4096] = b'x' * len(b[::4096])"
        self.step("rss", "sh", "-c", f'"{sys.executable}" -c "{code}"')
        self.assertGreater(self.steps()[0]["max_rss_bytes"], 60 * 1024 * 1024)

    @unittest.skipUnless(LINUX, "/proc/<pid>/io is Linux-only")
    def test_bytes_written_by_a_grandchild_are_counted(self):
        target = self.tmp / "blob"
        # Plain read()/write() in a grandchild: rchar/wchar count those calls.
        # (GNU `head` may copy with copy_file_range/splice, which they do not.)
        code = (f"import os; s = os.open('/dev/zero', os.O_RDONLY); "
                f"d = os.open('{target}', os.O_WRONLY | os.O_CREAT); "
                f"[os.write(d, os.read(s, 1 << 20)) for _ in range(8)]")
        self.step("io", "sh", "-c", f'"{sys.executable}" -c "{code}"')
        io = self.steps()[0]["io"]
        self.assertGreaterEqual(io["wchar"], 8 << 20)
        self.assertGreaterEqual(io["rchar"], 8 << 20)

    def test_perf_dir_under_exports_is_refused(self):
        env = dict(self.env, PERF_DIR=str(self.tmp / "exports" / "metadata"))
        result = self.step("x", "true", env=env)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("inside the exports tree", result.stderr)
        self.assertFalse((self.tmp / "exports").exists())

    def test_overhead_is_measured_from_the_outer_shell(self):
        env = dict(self.env, PERF_OUTER_T0=repr(time.time()))
        self.step("t", "true", env=env)
        overhead = self.steps()[0]["wrapper_overhead_s"]
        self.assertGreaterEqual(overhead, 0)
        self.assertLess(overhead, 5)


class MarksAndReportTest(_TempDirTest):
    def test_marks_pair_into_stages_and_a_failed_run_still_reports(self):
        mark = [sys.executable, str(PERF), "mark"]
        subprocess.run(mark + ["begin", "download"], env=self.env, check=True)
        subprocess.run(mark + ["begin", "extract"], env=self.env, check=True)
        subprocess.run(mark + ["end", "extract"], env=self.env, check=True)
        subprocess.run(mark + ["end", "download"], env=self.env, check=True)
        subprocess.run(mark + ["begin", "never-ended"], env=self.env, check=True)
        self.step("04_download", "true")
        self.step("14_run_exports", "sh", "-c", "exit 9")
        subprocess.run([sys.executable, str(PERF), "finalize", "--exit-status", "9"], env=self.env, check=True)
        report = json.loads((self.perf / "performance_report.json").read_text())
        self.assertEqual(perf_report.SCHEMA, report["schema"])
        self.assertFalse(report["complete"])
        self.assertEqual(9, report["exit_status"])
        self.assertEqual(["14_run_exports"], report["failed_steps"])
        stages = {s["stage"]: s for s in report["stages"]}
        self.assertEqual({"download", "extract", "never-ended"}, set(stages))
        self.assertTrue(stages["never-ended"]["unfinished"])
        self.assertLessEqual(stages["extract"]["wall_s"], stages["download"]["wall_s"])

    def test_mark_without_perf_dir_is_a_silent_no_op(self):
        env = dict(self.env)
        env.pop("PERF_DIR")
        result = subprocess.run([sys.executable, str(PERF), "mark", "begin", "x"], env=env,
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode)
        self.assertEqual("", result.stderr)

    def test_mark_never_fails_its_caller(self):
        env = dict(self.env, PERF_DIR=str(self.tmp / "exports" / "perf"))
        result = subprocess.run([sys.executable, str(PERF), "mark", "begin", "x"], env=env,
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode)
        self.assertFalse((self.tmp / "exports").exists())

    def test_finalize_with_nothing_recorded_still_writes_a_report(self):
        subprocess.run([sys.executable, str(PERF), "finalize", "--exit-status", "1"], env=self.env, check=True)
        report = json.loads((self.perf / "performance_report.json").read_text())
        self.assertEqual(0, report["totals"]["steps"])
        self.assertFalse(report["complete"])

    def test_truncated_lines_do_not_lose_the_rest(self):
        self.step("a", "true")
        with open(self.perf / "steps.jsonl", "a") as handle:
            handle.write('{"name": "cut-sho')
        report = perf_report.build_report(self.perf, 0)
        self.assertEqual(["a"], [s["name"] for s in report["steps"]])

    def test_sampler_records_peaks_and_its_own_cost(self):
        sampler = subprocess.Popen([sys.executable, str(PERF), "sample", "--interval", "0.05",
                                    "--path", str(self.tmp)], env=self.env)
        time.sleep(0.5)
        self.step("between", "sleep", "0.2")
        sampler.send_signal(signal.SIGTERM)
        self.assertEqual(0, sampler.wait(timeout=10))
        subprocess.run([sys.executable, str(PERF), "finalize", "--exit-status", "0"], env=self.env, check=True)
        report = json.loads((self.perf / "performance_report.json").read_text())
        self.assertGreater(report["peaks"]["samples"], 3)
        self.assertIn(str(self.tmp), report["peaks"]["disk"])
        self.assertIsNotNone(report["overhead"]["sampler_cpu_s"])
        self.assertIn("disk", report["steps"][0]["sampled"])

    def test_a_signal_during_popen_still_reaps_and_records_the_child(self):
        code = """
import os, signal, subprocess, sys
import perf_report
start = subprocess.Popen
def interrupted_start(argv):
    child = start(argv)
    os.kill(os.getpid(), signal.SIGTERM)
    return child
subprocess.Popen = interrupted_start
sys.exit(perf_report.cmd_step('startup-cancel', [sys.executable, '-c', 'import time; time.sleep(2)'], []))
"""
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=self.env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(143, result.returncode, result.stderr)
        self.assertEqual(["startup-cancel"], [step["name"] for step in self.steps()])
        self.assertEqual(143, self.steps()[0]["exit_status"])

    def test_overlapping_steps_report_elapsed_time_without_double_counting(self):
        self.perf.mkdir(parents=True)
        records = [
            {"name": "export", "start": 100, "end": 110, "wall_s": 10, "exit_status": 0},
            {"name": "archive", "start": 105, "end": 115, "wall_s": 10, "exit_status": 0},
        ]
        (self.perf / "steps.jsonl").write_text("".join(json.dumps(row) + "\n" for row in records))
        report = perf_report.build_report(self.perf, 0)
        self.assertEqual(20, report["totals"]["steps_wall_s"])
        self.assertEqual(15, report["totals"]["elapsed_wall_s"])
        summary = perf_report.render_summary(report, None, None)
        self.assertIn("15.0 s wall", summary)
        self.assertNotIn("20.0 s wall", summary)


class SummaryTest(unittest.TestCase):
    def test_summary_renders_steps_stages_and_host_steps(self):
        report = {
            "complete": False, "exit_status": 1, "failed_steps": ["14_run_exports"],
            "totals": {"steps": 1, "steps_wall_s": 434.0, "steps_cpu_s": 400.0},
            "host": {"nproc": 4},
            "steps": [{"name": "14_run_exports", "wall_s": 434.0, "cpu_s": 400.0, "cpu_per_wall": 0.92,
                       "max_rss_bytes": 2 * 2**30, "io": {"rchar": 10, "wchar": 5 * 2**30}, "exit_status": 1}],
            "stages": [{"stage": "links", "wall_s": 300.0, "container_cpu_per_wall": 1.1,
                        "cgroup": {"io_rbytes": 0, "io_wbytes": 2**30}}],
            "peaks": {"disk": {"/app/exports": {"used_max": 50 * 2**30, "avail_min": 80 * 2**30}},
                      "samples": 10, "interval_s": 5},
            "overhead": {"wrapper_s_total": 0.4, "wrapper_s_max": 0.05, "sampler_cpu_s": 0.3},
        }
        jobs = {"jobs": [{"name": "export_release", "steps": [
            {"name": "Resolve the exact previous immutable release", "conclusion": "success",
             "started_at": "2026-12-03T15:18:00Z", "completed_at": "2026-12-03T15:18:36Z"},
            {"name": "Summarize performance", "status": "in_progress", "started_at": "2026-12-03T16:00:00Z"},
        ]}]}
        text = perf_report.render_summary(report, jobs, "export_release",
                                          {"NumCachedSteps": 11, "NumTotalSteps": 14})
        self.assertIn("FAILED (exit 1)", text)
        self.assertIn("| `14_run_exports` | 7:14 |", text)
        self.assertIn("| links | 5:00 |", text)
        self.assertIn("| Resolve the exact previous immutable release | 36.0 s | success |", text)
        self.assertIn("| Summarize performance | – | in_progress |", text)
        self.assertIn("11/14 steps CACHED", text)

    def test_summary_without_a_report_says_so(self):
        self.assertIn("No container performance report", perf_report.render_summary(None, None, None))


class EntrypointAccountingTest(unittest.TestCase):
    """Run the real entrypoint.sh against stub steps."""

    STEPS = ("11_wait_for_mongodb", "01_compute_timestamp", "04_download_small_dump",
             "05_clone_sefaria_project", "06_install_build_deps", "07_pip_install_requirements",
             "08_fallback_built_google_re2", "09_create_exports_dir", "10_create_local_settings",
             "12_restore_db_from_dump", "13_check_export_module", "14_run_exports", "15_verify_exports",
             "15a_generate_manifest", "16_drop_db", "16a_fetch_textimages", "17_build_combined_archive",
             "18_split_archive")

    def run_pipeline(self, failing=None, extra_env=None, scripts=None):
        tmp = Path(tempfile.mkdtemp(prefix="entrypoint-test-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        for name in ("entrypoint.sh", "perf_report.py", "record_environment.py", "archive_overlap.py"):
            shutil.copy(ROOT / name, tmp / name)
        failing = failing or {}
        for name in self.STEPS:
            code = failing.get(name, 0)
            script = tmp / f"{name}.sh"
            body = (scripts or {}).get(name, ":")
            script.write_text(f"#!/bin/sh\n{body}\necho {name} >> ran.txt\nexit {code}\n")
            script.chmod(0o755)
        # The one Python step the entrypoint calls by name (after 14).
        guard_code = failing.get("14a_verify_unread_collections", 0)
        (tmp / "verify_unread_collections.py").write_text(
            "import sys\nopen('ran.txt', 'a').write('14a_verify_unread_collections\\n')\n"
            f"sys.exit({guard_code})\n")
        env = dict(os.environ)
        for name in ("GITHUB_WORKSPACE", "SEFARIA_EXPORT_BASE", "PERF_DIR", "PROVENANCE_DIR",
                     "VIRTUAL_ENV", "SEFARIA_PROJECT_REF"):
            env.pop(name, None)
        env.update(TS_STAMP="2026-12-03_17-18-1-1", SEFARIA_EXPORT_PATH=str(tmp / "exports"),
                   PERF_SAMPLE_INTERVAL="0.05", MONGO_HOST="127.0.0.1", MONGO_PORT="9",
                   PROVENANCE_MONGO_TIMEOUT_MS="100", SEFARIA_BAKED_REF_FILE=str(tmp / "no-ref"),
                   EXPORTER_COMMIT="a" * 40, SEFARIA_EXPORT_POLICY_DEMO="on", PIPELINE_TOKEN="hunter2")
        env.update(extra_env or {})
        result = subprocess.run(["bash", "entrypoint.sh"], cwd=tmp, env=env, capture_output=True, text=True,
                                timeout=120)
        ran = (tmp / "ran.txt").read_text().split() if (tmp / "ran.txt").exists() else []
        return tmp, result, ran

    def test_success_writes_report_and_provenance_outside_exports(self):
        tmp, result, ran = self.run_pipeline()
        self.assertEqual(0, result.returncode, result.stderr)
        report = json.loads((tmp / "output/performance/performance_report.json").read_text())
        self.assertTrue(report["complete"])
        names = [s["name"] for s in report["steps"]]
        # Every numbered step that ran is accounted for, plus the provenance probe.
        expected = [n for n in self.STEPS if n not in ("01_compute_timestamp", "08_fallback_built_google_re2")]
        expected.insert(expected.index("14_run_exports") + 1, "14a_verify_unread_collections")
        self.assertEqual(expected, [n for n in names if n != "10a_record_environment"])
        self.assertIn("10a_record_environment", names)
        environment = json.loads((tmp / "output/provenance/environment.json").read_text())
        self.assertEqual("a" * 40, environment["exporter"]["commit"])
        self.assertEqual("on", environment["policy_env"]["SEFARIA_EXPORT_POLICY_DEMO"])
        self.assertNotIn("PIPELINE_TOKEN", json.dumps(environment))
        self.assertNotIn("hunter2", json.dumps(environment))
        exports = tmp / "exports"
        self.assertEqual([], [p for p in exports.rglob("*")] if exports.exists() else [])

    def test_the_archive_is_started_while_the_links_are_exported(self):
        """14 says when json/ is final; 17 is told when the rest is."""
        until = 'for i in $(seq 100); do [ -e "%s" ] && break; sleep 0.1; done; [ -e "%s" ] || exit 8'
        tmp, result, ran = self.run_pipeline(scripts={
            "14_run_exports": 'touch "$TEXTS_FINAL"\n' + until.replace("%s", "packing"),
            "17_build_combined_archive": '[ ! -e "$EXPORT_FINAL" ] || exit 9\ntouch packing\n'
                                         + until.replace("%s", "$EXPORT_FINAL"),
        })
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["16a_fetch_textimages", "17_build_combined_archive", "18_split_archive"], ran[-3:])

    def test_an_export_failure_reaps_the_archive_and_its_descendants(self):
        until = 'for i in $(seq 100); do [ -e packing ] && break; sleep 0.05; done; [ -e packing ] || exit 8'
        tmp, result, ran = self.run_pipeline(failing={"14_run_exports": 7}, scripts={
            "14_run_exports": 'touch "$TEXTS_FINAL"\n' + until,
            "17_build_combined_archive":
                'sleep 300 &\necho $! > archive-child.pid\necho $$ > archive-shell.pid\n'
                'touch packing\nwait\n',
        })
        self.assertEqual(7, result.returncode, result.stderr)
        self.assertNotIn("18_split_archive", ran)
        for filename in ("archive-child.pid", "archive-shell.pid"):
            pid = int((tmp / filename).read_text())
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                                   capture_output=True, text=True).stdout.strip()
            # Linux can briefly retain an orphan zombie until init reaps it.
            self.assertTrue(not state or state.startswith("Z"), f"live archive process {pid}: {state}")
        report = json.loads((tmp / "output/performance/performance_report.json").read_text())
        self.assertEqual(7, report["exit_status"])
        self.assertIn("17_build_combined_archive", [step["name"] for step in report["steps"]])

    def test_a_failed_archive_stops_before_the_split(self):
        tmp, result, ran = self.run_pipeline(failing={"17_build_combined_archive": 5})
        self.assertEqual(5, result.returncode)
        self.assertEqual("17_build_combined_archive", ran[-1])

    def test_a_failed_step_still_leaves_a_report_naming_it(self):
        tmp, result, ran = self.run_pipeline(failing={"14_run_exports": 7})
        self.assertEqual(7, result.returncode)
        self.assertNotIn("15_verify_exports", ran)
        report = json.loads((tmp / "output/performance/performance_report.json").read_text())
        self.assertEqual(7, report["exit_status"])
        self.assertEqual(["14_run_exports"], report["failed_steps"])
        self.assertTrue((tmp / "output/provenance/environment.json").is_file())

    def test_fallbacks_behave_as_on_the_bare_scripts(self):
        tmp, result, ran = self.run_pipeline(failing={"06_install_build_deps": 1,
                                                      "07_pip_install_requirements": 1})
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("08_fallback_built_google_re2", ran)
        self.assertIn("18_split_archive", ran)

    def test_a_tripped_unread_collection_guard_stops_before_packing(self):
        tmp, result, ran = self.run_pipeline(failing={"14a_verify_unread_collections": 1})
        self.assertEqual(1, result.returncode)
        self.assertEqual(ran[-2:], ["14_run_exports", "14a_verify_unread_collections"])
        self.assertNotIn("15a_generate_manifest", ran)

    def test_a_failed_image_step_stops_before_packing(self):
        """16a fails when too many images are still missing on temporary
        errors; no archive may be built from that export."""
        tmp, result, ran = self.run_pipeline(failing={"16a_fetch_textimages": 1})
        self.assertEqual(1, result.returncode)
        self.assertEqual("16a_fetch_textimages", ran[-1])
        self.assertNotIn("17_build_combined_archive", ran)

    def test_an_early_failure_still_records_the_environment(self):
        tmp, result, ran = self.run_pipeline(failing={"04_download_small_dump": 2})
        self.assertEqual(2, result.returncode)
        self.assertEqual(["11_wait_for_mongodb", "04_download_small_dump"], ran)
        self.assertTrue((tmp / "output/provenance/environment.json").is_file())
        report = json.loads((tmp / "output/performance/performance_report.json").read_text())
        self.assertEqual(["04_download_small_dump"], report["failed_steps"])


class RecordEnvironmentTest(unittest.TestCase):
    def test_refuses_to_write_under_exports(self):
        tmp = Path(tempfile.mkdtemp(prefix="env-test-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env = dict(os.environ, SEFARIA_EXPORT_PATH=str(tmp / "exports"),
                   PROVENANCE_DIR=str(tmp / "exports" / "provenance"))
        result = subprocess.run([sys.executable, str(ROOT / "record_environment.py")], cwd=tmp, env=env,
                                capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((tmp / "exports").exists())

    def test_records_baked_and_runtime_requirements_identity(self):
        tmp = Path(tempfile.mkdtemp(prefix="env-test-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "Sefaria-Project").mkdir()
        (tmp / "Sefaria-Project" / "requirements.txt").write_bytes(b"django==6.0.4\n")
        (tmp / "Sefaria-Project.sha").write_text("b" * 40 + "\n")
        venv = tmp / "venv"
        venv.mkdir()
        (venv / ".sefaria-requirements.txt").write_bytes(b"django==6.0.4\n")
        ref = tmp / "ref"
        ref.write_text("b" * 40 + "\n")
        out = tmp / "output" / "provenance"
        out.mkdir(parents=True)
        (out / "build_inputs.json").write_text(json.dumps({"image_id": "sha256:" + "c" * 64}))
        env = dict(os.environ, PROVENANCE_DIR=str(out), VIRTUAL_ENV=str(venv), SEFARIA_BAKED_REF_FILE=str(ref),
                   SEFARIA_EXPORT_PATH=str(tmp / "exports"), MONGO_PORT="9", PROVENANCE_MONGO_TIMEOUT_MS="100")
        env.pop("SEFARIA_PROJECT_REF", None)
        env.pop("EXPORTER_IMAGE_ID", None)
        # GitHub Actions sets GITHUB_WORKSPACE, which record_environment.py
        # prefers over the cwd; the fixture lives in `tmp`.
        env.pop("GITHUB_WORKSPACE", None)
        subprocess.run([sys.executable, str(ROOT / "record_environment.py")], cwd=tmp, env=env, check=True,
                       capture_output=True)
        record = json.loads((out / "environment.json").read_text())
        sefaria = record["sefaria_project"]
        self.assertTrue(sefaria["baked_requirements_used"])
        self.assertTrue(sefaria["checkout_matches_request"])
        self.assertEqual("sha256:" + "c" * 64, record["image"]["id"])
        self.assertIn("error", record["mongod"])
        self.assertIn("sha256", record["python_packages"])
        self.assertTrue((out / "pip-freeze.txt").is_file())


if __name__ == "__main__":
    unittest.main()
