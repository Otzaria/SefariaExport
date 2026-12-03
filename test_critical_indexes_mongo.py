"""Optional real-server regression tests.

Install pymongo and set MONGOD_BINARY to run these against a disposable local
server. No existing MongoDB instance is used or changed.
"""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest

import contextlib
import io

import create_critical_indexes
from create_critical_indexes import verify_links_query_plan


@unittest.skipUnless(os.environ.get("MONGOD_BINARY"), "set MONGOD_BINARY for real MongoDB tests")
class RealMongoLinksPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pymongo

        binary = shutil.which(os.environ["MONGOD_BINARY"])
        if not binary:
            raise RuntimeError("MONGOD_BINARY does not name an executable")
        directory = tempfile.TemporaryDirectory(prefix="links-plan-test-")
        cls.addClassCleanup(directory.cleanup)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        log_path = Path(directory.name) / "mongod.log"
        process = subprocess.Popen([
            binary, "--dbpath", directory.name, "--bind_ip", "127.0.0.1",
            "--port", str(port), "--logpath", str(log_path),
            "--setParameter", "enableTestCommands=1",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)

        def stop_server():
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

        cls.addClassCleanup(stop_server)
        cls.client = pymongo.MongoClient(
            "127.0.0.1", port, serverSelectionTimeoutMS=250, socketTimeoutMS=5000,
        )
        cls.addClassCleanup(cls.client.close)
        deadline = time.monotonic() + 15
        while True:
            try:
                cls.client.admin.command("ping")
                break
            except pymongo.errors.ConnectionFailure:
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError(log_path.read_text() if log_path.exists() else "mongod failed")
        cls.db = cls.client.links_plan_test

    def setUp(self):
        self.db.links.drop()
        self.db.links.insert_many([
            {"refs": [f"Book {i}:1", f"Other {i}:2"]} for i in range(5000)
        ])

    def test_server_enforces_production_explain_deadline(self):
        from pymongo.errors import ExecutionTimeout

        self.db.links.create_index("refs.0")
        self.client.admin.command({"configureFailPoint": "maxTimeAlwaysTimeOut", "mode": "alwaysOn"})
        try:
            with self.assertRaises(ExecutionTimeout):
                verify_links_query_plan(self.db)
        finally:
            self.client.admin.command({"configureFailPoint": "maxTimeAlwaysTimeOut", "mode": "off"})

    def test_actual_plans_reject_sort_and_accept_usable_indexes(self):
        with self.assertRaisesRegex(RuntimeError, "blocking SORT"):
            verify_links_query_plan(self.db)
        for keys in ([('refs.0', 1)], [('refs.0', -1)], [('refs.0', 1), ('type', 1)]):
            with self.subTest(keys=keys):
                self.db.links.drop_indexes()
                name = self.db.links.create_index(keys)
                self.assertEqual(verify_links_query_plan(self.db)["indexes"], [name])


    def test_batched_build_creates_exactly_what_upstream_creates(self):
        """Same index catalogue, same swallowed failure line, on a real server."""
        import pymongo
        from pymongo.errors import OperationFailure

        indices = [
            ("groups", ["name"], {}),
            ("groups", ["slug"], {"unique": True}),
            ("groups", ["privateSlug"], {"unique": True}),  # dup nulls: fails, as in production
            ("groups", ["members"], {}),
            ("links", [[("refs", pymongo.ASCENDING), ("generated_by", pymongo.ASCENDING)]], {}),
            ("links", ["refs.0"], {}),
            ("links", ["expandedRefs0"], {}),
            ("links", [[("owner", pymongo.ASCENDING), ("date_modified", pymongo.DESCENDING)]], {}),
            ("place", [[("point", pymongo.GEOSPHERE)]], {}),
            ("texts", [[("priority", pymongo.DESCENDING), ("_id", pymongo.ASCENDING)]], {}),
        ]

        def ensure_indices_for(default_db):
            def ensure_indices(active_db=None):
                active_db = active_db or default_db
                for col, args, kwargs in indices:
                    try:
                        getattr(active_db, col).create_index(*args, **kwargs)
                    except OperationFailure as e:
                        print(f"Collection: {col}, args: {args}, kwargs: {kwargs}\n{e}")
            return ensure_indices

        catalogues, outputs = [], []
        for name, env in (("upstream_way", {"SEFARIA_INDEX_BUILD": "upstream"}),
                          ("batched_way", {"SEFARIA_INDEX_BUILD_PARALLELISM": "3"})):
            self.client.drop_database(name)
            db = self.client[name]
            db.groups.insert_many([{"name": f"g{i}", "slug": f"s{i}", "members": [i]} for i in range(50)])
            db.links.insert_many([{"refs": [f"B {i}:1", f"C {i}:1"], "expandedRefs0": [f"B {i}:1"]}
                                  for i in range(2000)])
            db.place.insert_one({"point": {"type": "Point", "coordinates": [35.2, 31.7]}})
            db.texts.insert_one({"priority": 1})
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                create_critical_indexes.ensure_and_verify_indexes(ensure_indices_for(db), db, env=env)
            outputs.append(output.getvalue())
            # Every index property but the format version, order-independent.
            catalogues.append({
                col: sorted(repr(sorted((k, v) for k, v in index.items() if k != "v"))
                            for index in db[col].list_indexes())
                for col in ("groups", "links", "place", "texts")
            })
            self.client.drop_database(name)
        self.assertEqual(catalogues[0], catalogues[1])
        self.assertTrue(any("refs.0_1" in entry for entry in catalogues[1]["links"]))
        self.assertFalse(any("privateSlug" in entry for entry in catalogues[1]["groups"]))
        failure = [line for line in outputs[0].splitlines() if line.startswith("Collection: ")]
        self.assertEqual(failure, ["Collection: groups, args: ['privateSlug'], kwargs: {'unique': True}"])
        self.assertIn(failure[0], outputs[1].splitlines())
        self.assertIn("✅ Links export plan verified", outputs[1])


    def test_client_timeout_rejoins_the_server_side_build(self):
        """The failure mode of the master A/A run, shrunk: the client gives up
        on a createIndexes while the server keeps building.  The re-sent
        command joins that build; the index then provably exists."""
        import pymongo
        from unittest import mock

        address = self.client.address
        impatient = pymongo.MongoClient(address[0], address[1], socketTimeoutMS=300,
                                        serverSelectionTimeoutMS=5000)
        self.addCleanup(impatient.close)
        db = impatient.timeout_rejoin
        self.client.drop_database("timeout_rejoin")
        self.addCleanup(self.client.drop_database, "timeout_rejoin")
        for chunk in range(4):
            self.client.timeout_rejoin.links.insert_many(
                [{"refs": [f"B {i}:1", f"C {i}:1"], "expandedRefs0": [f"B {i}:{j}" for j in range(6)]}
                 for i in range(chunk * 100000, (chunk + 1) * 100000)])
        specs = [create_critical_indexes.Spec("links", (key,), {})
                 for key in ("refs.0", "refs.1", "expandedRefs0")]
        output = io.StringIO()
        with mock.patch.object(create_critical_indexes, "NETWORK_RETRIES", 30), \
                mock.patch.object(create_critical_indexes, "NETWORK_RETRY_SECONDS", 0.2), \
                contextlib.redirect_stdout(output):
            create_critical_indexes.build_indexes(db, specs, parallelism=1)
        self.assertIn("NetworkTimeout", output.getvalue())
        self.assertIn("listIndexes confirms every built spec (3 present", output.getvalue())
        names = {index["name"] for index in self.client.timeout_rejoin.links.list_indexes()}
        self.assertEqual(names, {"_id_", "refs.0_1", "refs.1_1", "expandedRefs0_1"})


if __name__ == "__main__":
    unittest.main()
