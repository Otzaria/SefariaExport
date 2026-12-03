"""12_restore_db_from_dump.sh: mongorestore tuning that cannot reorder documents.

mongorestore and python are stubbed; the tests check the arguments the script
passes, the refusal of order-changing settings, and the profiler hook.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "12_restore_db_from_dump.sh"

STUB = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
"""


class RestoreScriptTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="restore-test-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        (self.work / "mongo_dump_pkg" / "sefaria").mkdir(parents=True)
        stubs = self.work / "stubs"
        stubs.mkdir()
        for name in ("mongorestore", "python"):
            (stubs / name).write_text(STUB)
            (stubs / name).chmod(0o755)
        self.log = self.work / "calls.log"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("MONGORESTORE_", "SEFARIA_MONGO_PROFILE", "KEEP_MONGO_DUMP"))}
        self.env.update(PATH=f"{stubs}:{os.environ['PATH']}", STUB_LOG=str(self.log))

    def run_script(self, **env):
        result = subprocess.run(["bash", str(SCRIPT)], cwd=self.work, env=dict(self.env, **env),
                                capture_output=True, text=True, timeout=30)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return result, calls

    def restore_call(self, calls):
        return next(c for c in calls if c.startswith("mongorestore ") and "--noIndexRestore" in c)

    def test_defaults_keep_one_ordered_worker_with_larger_batches(self):
        result, calls = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        restore = self.restore_call(calls)
        self.assertIn("--numInsertionWorkersPerCollection 1", restore)
        self.assertIn("--numParallelCollections 4", restore)
        self.assertIn("--batchSize 10000", restore)
        self.assertIn("Data restore completed.", result.stdout)
        # The dump is freed before the index build, and the build still runs.
        self.assertFalse((self.work / "mongo_dump_pkg").exists())
        self.assertIn("python ./create_critical_indexes.py", calls)
        self.assertNotIn("mongo_query_profile.py", "\n".join(calls))

    def test_blank_batch_size_means_the_tool_default(self):
        _, calls = self.run_script(MONGORESTORE_BATCH_SIZE="")
        self.assertNotIn("--batchSize", self.restore_call(calls))

    def test_reordering_workers_are_refused_unless_acknowledged(self):
        result, calls = self.run_script(MONGORESTORE_INSERTION_WORKERS="4")
        self.assertEqual(result.returncode, 2)
        self.assertIn("reorders documents", result.stderr)
        self.assertEqual(calls, [])
        result, calls = self.run_script(MONGORESTORE_INSERTION_WORKERS="4",
                                        MONGORESTORE_ALLOW_REORDER="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--numInsertionWorkersPerCollection 4", self.restore_call(calls))

    def test_profiler_is_enabled_after_the_index_build_only_when_asked(self):
        _, calls = self.run_script(SEFARIA_MONGO_PROFILE="1")
        index = calls.index("python ./create_critical_indexes.py")
        enable = next(i for i, c in enumerate(calls) if "mongo_query_profile.py enable" in c)
        self.assertGreater(enable, index)


if __name__ == "__main__":
    unittest.main()
