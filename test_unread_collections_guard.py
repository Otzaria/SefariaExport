"""verify_unread_collections.py: the run-time guarantee behind the `read` index set."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import verify_unread_collections as guard

try:
    from pymongo.errors import OperationFailure
except ImportError:  # pragma: no cover - CI installs pymongo
    OperationFailure = None

needs_pymongo = unittest.skipUnless(OperationFailure, "pymongo is not installed")


class FakeCollection:
    def __init__(self, result, index_ops=0):
        self.result = result
        self.index_ops = index_ops

    def aggregate(self, pipeline):
        if pipeline == [{"$indexStats": {}}]:
            if isinstance(self.index_ops, Exception):
                raise self.index_ops
            if isinstance(self.result, Exception):
                return iter([])
            return iter([{"name": "_id_", "accesses": {"ops": self.index_ops}}])
        assert pipeline == [{"$collStats": {"queryExecStats": {}}}]
        if isinstance(self.result, Exception):
            raise self.result
        return iter(self.result)


def stats(total):
    return [{"queryExecStats": {"collectionScans": {"total": total, "nonTailable": total}}}]


class StateFileTests(unittest.TestCase):
    def write(self, payload):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        self.addCleanup(os.unlink, handle.name)
        with handle:
            handle.write(payload if isinstance(payload, str) else json.dumps(payload))
        return handle.name

    def test_reads_the_list(self):
        path = self.write({"schema": 1, "index_set": "read", "unindexed_collections": ["webpages"]})
        self.assertEqual(guard.load_unindexed(path), ["webpages"])

    def test_every_doubt_fails_closed(self):
        for label, payload in {"not json": "{", "no key": {"schema": 1},
                               "not a list": {"unindexed_collections": "webpages"},
                               "bad name": {"unindexed_collections": [""]}}.items():
            with self.subTest(label):
                with self.assertRaises(guard.GuardError):
                    guard.load_unindexed(self.write(payload))
        with self.assertRaises(guard.GuardError):
            guard.load_unindexed("/nonexistent/index_set_state.json")


@needs_pymongo
class VerifyTests(unittest.TestCase):
    def test_unscanned_collections_pass(self):
        db = {"webpages": FakeCollection(stats(0)), "word_form": FakeCollection(stats(0))}
        self.assertEqual(guard.verify(db, ["webpages", "word_form"]), {"webpages": 0, "word_form": 0})

    def test_a_scanned_collection_fails_and_is_named(self):
        db = {"webpages": FakeCollection(stats(3)), "word_form": FakeCollection(stats(0))}
        with self.assertRaises(guard.GuardError) as caught:
            guard.verify(db, ["webpages", "word_form"])
        self.assertIn("webpages (3 query/queries)", str(caught.exception))
        self.assertNotIn("word_form (", str(caught.exception))

    def test_id_index_use_fails_too(self):
        db = {"webpages": FakeCollection(stats(0), index_ops=2)}
        with self.assertRaises(guard.GuardError):
            guard.verify(db, ["webpages"])

    def test_a_missing_collection_counts_as_unread(self):
        db = {"gone": FakeCollection(OperationFailure("ns not found", 26))}
        self.assertEqual(guard.verify(db, ["gone"]), {"gone": 0})

    def test_unreadable_counters_fail_closed(self):
        for label, result in {"other error": OperationFailure("boom", 2), "empty": [],
                              "no stats": [{}], "not a count": stats("3"),
                              "bool": stats(True)}.items():
            with self.subTest(label):
                with self.assertRaises(guard.GuardError):
                    guard.verify({"c": FakeCollection(result)}, ["c"])


class MainTests(unittest.TestCase):
    def run_main(self, state):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "index_set_state.json")
            if state is not None:
                path.write_text(json.dumps(state))
            env = dict(os.environ, SEFARIA_INDEX_STATE_FILE=str(path))
            return subprocess.run([sys.executable, guard.__file__], env=env,
                                  capture_output=True, text=True)

    def test_nothing_unindexed_needs_no_database(self):
        result = self.run_main({"schema": 1, "index_set": "full", "unindexed_collections": []})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nothing to verify", result.stdout)

    def test_a_missing_state_file_fails(self):
        result = self.run_main(None)
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot read the index set state", result.stderr)


@unittest.skipUnless(os.environ.get("MONGOD_BINARY"), "set MONGOD_BINARY for real MongoDB tests")
class RealMongoCounterTests(unittest.TestCase):
    """The counter semantics the guard relies on, on a disposable mongod."""

    @classmethod
    def setUpClass(cls):
        import pymongo

        binary = shutil.which(os.environ["MONGOD_BINARY"])
        directory = tempfile.TemporaryDirectory(prefix="unread-guard-test-")
        cls.addClassCleanup(directory.cleanup)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen([binary, "--dbpath", directory.name, "--bind_ip", "127.0.0.1",
                                    "--port", str(port), "--logpath",
                                    os.path.join(directory.name, "mongod.log")],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)

        def stop():
            process.terminate()
            process.wait(timeout=20)

        cls.addClassCleanup(stop)
        cls.client = pymongo.MongoClient("127.0.0.1", port, serverSelectionTimeoutMS=250)
        cls.addClassCleanup(cls.client.close)
        deadline = time.monotonic() + 20
        while True:
            try:
                cls.client.admin.command("ping")
                break
            except pymongo.errors.ConnectionFailure:
                if time.monotonic() > deadline:
                    raise
        cls.db = cls.client.guard_test

    def test_only_queries_count(self):
        db = self.db
        db.webpages.drop()
        db.webpages.insert_many([{"url": str(i), "refs": [str(i)]} for i in range(500)])
        db.command("collStats", "webpages")
        db.webpages.estimated_document_count()
        list(db.webpages.list_indexes())
        self.assertEqual(guard.verify(db, ["webpages", "absent"]), {"webpages": 0, "absent": 0})
        self.assertEqual(guard.verify(db, ["webpages"]), {"webpages": 0}, "the check counts itself")
        list(db.webpages.find({"_id": {"$in": [1, 2]}}))
        with self.assertRaises(guard.GuardError):
            guard.verify(db, ["webpages"])
        db.webpages.drop()
        db.webpages.insert_many([{"url": str(i)} for i in range(10)])
        self.assertEqual(guard.verify(db, ["webpages"]), {"webpages": 0})
        list(db.webpages.find({"refs": "3"}))
        with self.assertRaises(guard.GuardError):
            guard.verify(db, ["webpages"])


if __name__ == "__main__":
    unittest.main()
