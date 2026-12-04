"""Batched, parallel index build: same index documents and error semantics as
upstream's one-createIndexes-per-spec ensure_indices().

pymongo is imported lazily by create_critical_indexes.py; these tests need it
(the production image always has it, from Sefaria's requirements).
"""
import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import create_critical_indexes as cci

try:
    import pymongo
    from pymongo import IndexModel
    from pymongo.errors import AutoReconnect, OperationFailure
except ImportError:  # pragma: no cover - CI installs pymongo for this file
    pymongo = None

needs_pymongo = unittest.skipUnless(pymongo, "pymongo is not installed")


def upstream_style(indices, db="the real db"):
    """The loop of sefaria.system.database.ensure_indices, verbatim."""
    def ensure_indices(active_db=None):
        # (A real pymongo Database refuses bool(), so production calls this
        # with no argument; the recorder is truthy like any plain object.)
        active_db = active_db or db
        for col, args, kwargs in indices:
            try:
                getattr(active_db, col).create_index(*args, **kwargs)
            except OperationFailure as e:
                print(f"Collection: {col}, args: {args}, kwargs: {kwargs}\n{e}")
    return ensure_indices


INDICES = [
    ("groups", ["name"], {}),
    ("groups", ["slug"], {"unique": True}),
    ("groups", ["privateSlug"], {"unique": True}),
    ("links", [[("refs", 1), ("generated_by", 1)]], {}),
    ("links", ["refs.0"], {}),
    ("groups", ["members"], {}),
    ("place", [[("point", "2dsphere")]], {}),
    ("links", [[("owner", 1), ("date_modified", -1)]], {}),
    ("texts", [[("priority", -1), ("_id", 1)]], {}),
]


class FakeCollection:
    def __init__(self, db, name):
        self.db, self.name = db, name

    def create_indexes(self, models):
        docs = [model.document for model in models]
        with self.db.lock:
            self.db.calls.append(("create_indexes", self.name, docs))
            self.db.active += 1
            self.db.max_active = max(self.db.max_active, self.db.active)
            self.db.started.append(self.name)
        try:
            time.sleep(self.db.delay.get(self.name, 0))
            failure = self.db.batch_failures.get(self.name)
            if isinstance(failure, list):  # a sequence of outcomes, one per call
                failure = failure.pop(0) if failure else None
            if failure:
                raise failure
            if self.name not in self.db.lose_indexes:
                self.db.built.setdefault(self.name, set()).update(d["name"] for d in docs)
            return [doc["name"] for doc in docs]
        finally:
            with self.db.lock:
                self.db.active -= 1

    def create_index(self, keys, **kwargs):
        doc = IndexModel(keys, **kwargs).document
        with self.db.lock:
            self.db.calls.append(("create_index", self.name, [doc]))
            self.db.started.append(self.name)
        failure = self.db.index_failures.get((self.name, doc["name"]))
        if failure:
            raise failure
        self.db.built.setdefault(self.name, set()).add(doc["name"])
        return doc["name"]

    def list_indexes(self):
        return [{"name": name} for name in ["_id_", *sorted(self.db.built.get(self.name, ()))]]


class FakeDB:
    def __init__(self, sizes=None, plan=None):
        self.lock = threading.Lock()
        self.calls, self.started = [], []
        self.active = self.max_active = 0
        self.delay, self.batch_failures, self.index_failures = {}, {}, {}
        self.built, self.lose_indexes = {}, set()
        self.sizes = sizes or {}
        self.plans = list(plan or [{"stage": "FETCH", "inputStage": {
            "stage": "IXSCAN", "indexName": "refs.0_1"}}])
        self.explains = []
        self.admin_commands = []
        self.parameter = 200
        self.client = mock.Mock()
        self.client.admin.command.side_effect = self._admin
        self._collections = {}

    def _admin(self, cmd):
        self.admin_commands.append(dict(cmd))
        if "getParameter" in cmd:
            return {"maxIndexBuildMemoryUsageMegabytes": self.parameter, "ok": 1}
        self.parameter = cmd["maxIndexBuildMemoryUsageMegabytes"]
        return {"ok": 1}

    def __getitem__(self, name):
        return self._collections.setdefault(name, FakeCollection(self, name))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self[name]

    def command(self, cmd, *args):
        if cmd == "collStats":
            if args[0] not in self.sizes:
                raise OperationFailure("ns not found", 26)
            return {"size": self.sizes[args[0]], "count": 0}
        self.explains.append(cmd)
        winning = self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]
        return {"queryPlanner": {"winningPlan": winning}}


def run_quietly(function, *args, **kwargs):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        result = function(*args, **kwargs)
    return result, output.getvalue()


@needs_pymongo
class CaptureTests(unittest.TestCase):
    def test_records_every_call_in_upstream_order_with_raw_arguments(self):
        specs = cci.capture_upstream_specs(upstream_style(INDICES))
        self.assertEqual([(s.collection, list(s.args), s.kwargs) for s in specs],
                         [(c, a, k) for c, a, k in INDICES])

    def test_index_documents_equal_what_create_index_sends(self):
        """pymongo's create_index(keys, **kw) sends IndexModel(keys, **kw);
        the batched command must carry byte-identical index documents."""
        client = pymongo.MongoClient("mongodb://127.0.0.1:1", connect=False)
        sent = []
        with mock.patch.object(pymongo.collection.Collection, "_create_indexes",
                               lambda self, models, session, **kw: sent.extend(
                                   (self.name, m.document) for m in models)
                               or [m.document["name"] for m in models]):
            db = client.parity
            upstream_style(INDICES, db)()
            via_create_index = list(sent)
            sent.clear()
            specs = cci.capture_upstream_specs(upstream_style(INDICES))
            for collection, items in cci.group_by_collection(specs).items():
                db[collection].create_indexes([cci.index_model(s) for s in items])
        client.close()
        self.assertEqual(sorted(map(repr, sent)), sorted(map(repr, via_create_index)))
        self.assertEqual(len(sent), len(INDICES))
        names = [doc["name"] for _, doc in sent]
        self.assertIn("refs.0_1", names)
        self.assertIn("point_2dsphere", names)
        self.assertIn("owner_1_date_modified_-1", names)

    def test_unmodelled_calls_abort_the_capture(self):
        def drops(active_db=None):
            active_db.links.drop_index("refs.0_1")

        def command_option(active_db=None):
            active_db.links.create_index("refs.0", maxTimeMS=5)

        for helper in (drops, command_option):
            with self.subTest(helper=helper.__name__):
                with self.assertRaises(cci.CaptureError):
                    cci.capture_upstream_specs(helper)
        with self.assertRaises(cci.CaptureError):
            cci.capture_upstream_specs(lambda active_db=None: None)

    def test_capture_failure_runs_upstream_unchanged_on_the_build_client(self):
        calls = []

        def helper(active_db=None):
            calls.append(active_db)
            if isinstance(active_db, cci.IndexRecorder):
                active_db.links.drop_index("x")  # unmodelled: aborts the capture

        db = FakeDB()
        _, out = run_quietly(cci.ensure_and_verify_indexes, helper, db, env={})
        self.assertEqual(len(calls), 2)
        # Upstream's own loop runs, but on the build database (no 5-min socket
        # timeout), through a truthy wrapper for `active_db or db`.
        self.assertIsInstance(calls[1], cci._TruthyDatabase)
        self.assertIs(calls[1].links, db.links)
        self.assertTrue(calls[1])
        self.assertIn("running ensure_indices() unchanged", out)
        self.assertIn("✅ Links export plan verified", out)
        self.assertEqual(db.calls, [])


@needs_pymongo
@unittest.skipUnless(os.environ.get("SEFARIA_PROJECT_DIR"),
                     "set SEFARIA_PROJECT_DIR to a Sefaria-Project checkout")
class RealUpstreamCaptureTests(unittest.TestCase):
    """The recorder against upstream's real ensure_indices() source."""

    def test_captures_the_whole_upstream_list(self):
        import ast
        path = os.path.join(os.environ["SEFARIA_PROJECT_DIR"], "sefaria", "system", "database.py")
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        function = next(node for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == "ensure_indices")
        namespace = {"pymongo": pymongo, "OperationFailure": OperationFailure, "db": None}
        exec(compile(ast.Module(body=[function], type_ignores=[]), path, "exec"), namespace)
        specs = cci.capture_upstream_specs(namespace["ensure_indices"])
        literal = next(node for node in ast.walk(function)
                       if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "indices")
        self.assertEqual(len(specs), len(literal.value.elts))
        names = [(s.collection, cci.index_name(s)) for s in specs]
        self.assertIn(("links", "refs.0_1"), names)
        print(f"\n{len(specs)} upstream specs, "
              f"{sum(1 for s in specs if s.collection == 'links')} on links, "
              f"{len(cci.group_by_collection(specs))} collections")


@needs_pymongo
class BatchedBuildTests(unittest.TestCase):
    def build(self, db, parallelism=3, env=None, indices=INDICES):
        # These tests are about the batching mechanics, on the full upstream
        # set; the default `read` set has its own tests (ReadSetTests).
        env = dict({"SEFARIA_INDEX_SET": "full"}, **(env or {}),
                   SEFARIA_INDEX_BUILD_PARALLELISM=str(parallelism))
        return run_quietly(cci.ensure_and_verify_indexes, upstream_style(indices), db, env=env)

    def test_one_create_indexes_per_collection_in_upstream_order(self):
        db = FakeDB()
        report, _ = self.build(db)
        batched = {name: [d["name"] for d in docs]
                   for kind, name, docs in db.calls if kind == "create_indexes"}
        self.assertEqual(batched, {
            "groups": ["name_1", "slug_1", "privateSlug_1", "members_1"],
            "links": ["refs_1_generated_by_1", "refs.0_1", "owner_1_date_modified_-1"],
        })
        # Single-spec collections need no batching; they use create_index.
        singles = sorted(name for kind, name, _ in db.calls if kind == "create_index")
        self.assertEqual(singles, ["place", "texts"])
        self.assertEqual(report["built_specs"], len(INDICES))
        self.assertEqual(report["index_set"], "full")

    def test_failed_batch_falls_back_to_upstream_semantics_and_log_lines(self):
        error = OperationFailure("E11000 duplicate key error ... privateSlug_1 dup key: { privateSlug: null }", 11000)
        db = FakeDB()
        db.batch_failures["groups"] = error
        db.index_failures[("groups", "privateSlug_1")] = error
        _, out = self.build(db)
        one_by_one = [d[0]["name"] for kind, name, d in db.calls
                      if kind == "create_index" and name == "groups"]
        self.assertEqual(one_by_one, ["name_1", "slug_1", "privateSlug_1", "members_1"])

        # The same failure through upstream's own loop prints the same line.
        reference = FakeDB()
        reference.index_failures[("groups", "privateSlug_1")] = error
        _, upstream_out = run_quietly(upstream_style(INDICES), reference)
        self.assertEqual(upstream_out.count("Collection: "), 1)
        self.assertIn(upstream_out.rstrip("\n"), out)
        self.assertIn("Collection: groups, args: ['privateSlug'], kwargs: {'unique': True}\n", out)
        self.assertIn("✅ Links export plan verified", out)

    def test_longest_collection_starts_first(self):
        db = FakeDB(sizes={"links": 9e9, "texts": 3e9, "groups": 1e6, "place": 10})
        report, _ = self.build(db, parallelism=1)
        self.assertEqual(report["build"]["order"], ["links", "texts", "groups", "place"])
        self.assertEqual(db.started, ["links", "texts", "groups", "place"])

    def test_collections_build_concurrently_up_to_the_limit(self):
        indices = [(f"c{i}", [f"a{j}"], {}) for i in range(6) for j in range(2)]
        db = FakeDB()
        db.delay = {f"c{i}": 0.15 for i in range(6)}
        started = time.monotonic()
        self.build(db, parallelism=3, indices=indices)
        self.assertEqual(db.max_active, 3)
        self.assertLess(time.monotonic() - started, 0.15 * 6 * 0.8)

    def test_unexpected_errors_propagate_without_verification(self):
        db = FakeDB()
        db.batch_failures["links"] = ValueError("driver bug")
        with self.assertRaises(ValueError):
            self.build(db, parallelism=1)
        self.assertEqual(db.explains, [])
        db = FakeDB()
        db.batch_failures["links"] = [AutoReconnect("connection reset")] * 5
        with mock.patch.object(cci, "NETWORK_RETRY_SECONDS", 0):
            with self.assertRaises(AutoReconnect):
                self.build(db, parallelism=1)
        self.assertEqual(db.explains, [])

    def test_blocking_sort_after_build_still_fails_closed(self):
        db = FakeDB(plan=[{"stage": "SORT", "inputStage": {"stage": "COLLSCAN"}}])
        db.batch_failures["links"] = OperationFailure("IndexKeySpecsConflict", 86)
        db.index_failures[("links", "refs.0_1")] = OperationFailure("IndexKeySpecsConflict", 86)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            with self.assertRaisesRegex(RuntimeError, "blocking SORT"):
                cci.ensure_and_verify_indexes(upstream_style(INDICES), db, env={})
        self.assertIn("Collection: links, args: ['refs.0'], kwargs: {}\nIndexKeySpecsConflict",
                      output.getvalue())
        self.assertNotIn("✅", output.getvalue())

    def test_build_memory_is_raised_then_restored(self):
        db = FakeDB()
        report, out = self.build(db, env={"SEFARIA_INDEX_BUILD_MEMORY_MB": "800"})
        sets = [c["maxIndexBuildMemoryUsageMegabytes"] for c in db.admin_commands if "setParameter" in c]
        self.assertEqual(sets, [800, 200])
        self.assertEqual(report["build_memory_mb"], 800)

    def test_build_memory_failure_is_not_fatal(self):
        db = FakeDB()
        db.client.admin.command.side_effect = OperationFailure("not authorized", 13)
        _, out = self.build(db, env={"SEFARIA_INDEX_BUILD_MEMORY_MB": "800"})
        self.assertIn("could not set maxIndexBuildMemoryUsageMegabytes", out)
        self.assertIn("✅ Links export plan verified", out)

    def test_default_memory_leaves_the_server_value(self):
        for env in ({}, {"SEFARIA_INDEX_BUILD_MEMORY_MB": "0"}):
            with self.subTest(env=env):
                db = FakeDB()
                report, _ = self.build(db, env=env)
                self.assertEqual(db.admin_commands, [])
                self.assertEqual(report["build_memory_mb"], 0)

    def test_default_parallelism_is_two(self):
        db = FakeDB()
        report, _ = run_quietly(cci.ensure_and_verify_indexes, upstream_style(INDICES), db, env={})
        self.assertEqual(report["parallelism"], 2)

    def test_network_failure_rejoins_the_build_and_is_never_swallowed(self):
        db = FakeDB()
        db.batch_failures["links"] = [pymongo.errors.NetworkTimeout("timed out"), None]
        with mock.patch.object(cci, "NETWORK_RETRY_SECONDS", 0):
            report, out = self.build(db, parallelism=1)
        sends = [name for kind, name, _ in db.calls if kind == "create_indexes" and name == "links"]
        self.assertEqual(sends, ["links", "links"])  # same command re-sent: joins the build
        self.assertIn("re-sending the same command", out)
        self.assertNotIn("Collection: links", out)

        db = FakeDB()
        db.batch_failures["links"] = [pymongo.errors.NetworkTimeout("timed out")] * 5
        with mock.patch.object(cci, "NETWORK_RETRY_SECONDS", 0):
            with self.assertRaises(pymongo.errors.NetworkTimeout):
                self.build(db, parallelism=1)
        self.assertEqual(db.explains, [])

    def test_index_missing_after_a_silent_return_fails_the_run(self):
        db = FakeDB()
        db.lose_indexes.add("links")  # the command "succeeds" but nothing exists
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            with self.assertRaisesRegex(RuntimeError, "missing although their build reported no error"):
                cci.ensure_and_verify_indexes(upstream_style(INDICES), db, env={})
        self.assertIn("Collection: links, args: ['refs.0'], kwargs: {}\nmissing after", output.getvalue())
        self.assertEqual(db.explains, [])

    def test_tolerated_failures_pass_the_listindexes_check(self):
        error = OperationFailure("E11000 duplicate key", 11000)
        db = FakeDB()
        db.batch_failures["groups"] = error
        db.index_failures[("groups", "privateSlug_1")] = error
        _, out = self.build(db)
        self.assertIn("listIndexes confirms every built spec", out)
        self.assertIn("1 upstream-tolerated failure(s)", out)

    def test_upstream_mode_calls_the_helper_unchanged(self):
        helper = mock.Mock()
        db = FakeDB()
        _, out = run_quietly(cci.ensure_and_verify_indexes, helper, db,
                             env={"SEFARIA_INDEX_BUILD": "upstream"})
        helper.assert_called_once_with()
        self.assertEqual(db.calls, [])
        self.assertIn("Running sefaria.system.database.ensure_indices()", out)

    def test_timings_report_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "performance", "index_build.json")
            run_quietly(cci.ensure_and_verify_indexes, upstream_style(INDICES), FakeDB(),
                        env={"SEFARIA_INDEX_SET": "full"}, report_path=path)
            with open(path, encoding="utf-8") as handle:
                report = json.load(handle)
        self.assertEqual(set(report["build"]["collections"]), {"groups", "links", "place", "texts"})
        self.assertEqual(report["links_plan"]["indexes"], ["refs.0_1"])


@needs_pymongo
class BuildClientTests(unittest.TestCase):
    """The build must not inherit Sefaria's socketTimeoutMS=300000."""

    def settings(self, **extra):
        base = dict(MONGO_HOST="mongodb", MONGO_PORT=27017, SEFARIA_DB_USER="",
                    SEFARIA_DB_PASSWORD="", MONGO_REPLICASET_NAME=None)
        base.update(extra)
        return type("Settings", (), base)

    def test_no_socket_timeout_and_bounded_connect(self):
        with mock.patch("pymongo.MongoClient") as client_class:
            client, db = cci.build_client(self.settings(), "sefaria")
        client_class.assert_called_once_with(
            "mongodb", 27017, socketTimeoutMS=None, connectTimeoutMS=20000,
            serverSelectionTimeoutMS=60000)
        client.__getitem__.assert_called_once_with("sefaria")

    def test_credentials_and_replica_sets_follow_sefaria(self):
        with mock.patch("pymongo.MongoClient") as client_class:
            cci.build_client(self.settings(SEFARIA_DB_USER="u", SEFARIA_DB_PASSWORD="p w"), "s")
        self.assertEqual(client_class.call_args.kwargs["username"], "u")
        self.assertIsNone(client_class.call_args.kwargs["socketTimeoutMS"])
        with mock.patch("pymongo.MongoClient") as client_class:
            cci.build_client(self.settings(SEFARIA_DB_USER="u", SEFARIA_DB_PASSWORD="p w",
                                           MONGO_REPLICASET_NAME="rs0", MONGO_HOST="a:1,b:2"), "s")
        uri = client_class.call_args.args[0]
        self.assertEqual(uri, "mongodb://u:p+w@a:1,b:2/?ssl=false&readPreference=primaryPreferred&replicaSet=rs0")
        self.assertIsNone(client_class.call_args.kwargs["socketTimeoutMS"])

    def test_a_real_client_really_has_no_socket_timeout(self):
        client, _ = cci.build_client(self.settings(MONGO_HOST="127.0.0.1", MONGO_PORT=1), "sefaria")
        try:
            self.assertIsNone(client.options.pool_options.socket_timeout)
            self.assertEqual(client.options.pool_options.connect_timeout, 20.0)
        finally:
            client.close()


@needs_pymongo
class IndexSetTests(unittest.TestCase):
    def setUp(self):
        self.specs = cci.capture_upstream_specs(upstream_style(INDICES))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, indexes):
        path = os.path.join(self.tmp.name, "set.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"indexes": indexes}, handle)
        return path

    def test_full_is_the_default(self):
        (chosen, mode), _ = run_quietly(cci.select_index_set, self.specs, "full", "unused")
        self.assertEqual((len(chosen), mode), (len(INDICES), "full"))

    def test_export_set_selects_named_upstream_specs(self):
        path = self.write([{"collection": "links", "name": "refs.0_1"},
                           {"collection": "texts", "name": "priority_-1__id_1"}])
        (chosen, mode), _ = run_quietly(cci.select_index_set, self.specs, "export", path)
        self.assertEqual(mode, "export")
        self.assertEqual([cci.index_name(s) for s in chosen], ["refs.0_1", "priority_-1__id_1"])

    def test_export_set_falls_back_to_full_on_any_doubt(self):
        cases = {
            "missing file": os.path.join(self.tmp.name, "absent.json"),
            "unknown index": self.write([{"collection": "links", "name": "gone_1"}]),
            "empty": self.write([]),
        }
        for label, path in cases.items():
            with self.subTest(label):
                (chosen, mode), out = run_quietly(cci.select_index_set, self.specs, "export", path)
                self.assertEqual((len(chosen), mode), (len(INDICES), "full"))
                self.assertIn("falling back to the full upstream set", out)

    def test_unknown_mode_is_refused(self):
        with self.assertRaises(SystemExit):
            cci.select_index_set(self.specs, "exprot", "unused")

    def test_export_set_without_a_usable_links_plan_builds_the_full_set(self):
        path = self.write([{"collection": "texts", "name": "priority_-1__id_1"}])
        db = FakeDB(plan=[{"stage": "SORT", "inputStage": {"stage": "COLLSCAN"}},
                          {"stage": "FETCH", "inputStage": {"stage": "IXSCAN", "indexName": "refs.0_1"}}])
        report, out = run_quietly(cci.ensure_and_verify_indexes, upstream_style(INDICES), db,
                                  env={"SEFARIA_INDEX_SET": "export",
                                       "SEFARIA_EXPORT_INDEX_SET_FILE": path})
        self.assertEqual(report["index_set"], "export→full")
        self.assertIn("building the full upstream set", out)
        built = [d["name"] for kind, name, docs in db.calls for d in docs if name == "links"]
        self.assertIn("refs.0_1", built)
        self.assertEqual(len(db.explains), 2)


@needs_pymongo
class ReadSetTests(unittest.TestCase):
    """The default `read` set: upstream's specs for read collections only."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.specs = cci.capture_upstream_specs(upstream_style(INDICES))

    def read_file(self, collections):
        path = os.path.join(self.tmp.name, "read.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"collections": collections}, handle)
        return path

    def run_build(self, env, db=None):
        db = db or FakeDB()
        state = os.path.join(self.tmp.name, "state.json")
        report, out = run_quietly(cci.ensure_and_verify_indexes, upstream_style(INDICES), db,
                                  env=env, state_path=state)
        with open(state, encoding="utf-8") as handle:
            return db, report, json.load(handle), out

    def test_read_is_the_default_and_keeps_every_spec_of_read_collections(self):
        db, report, state, out = self.run_build(
            {"SEFARIA_EXPORT_READ_COLLECTIONS_FILE": self.read_file(["links", "texts", "topics"])})
        self.assertEqual(report["index_set"], "read")
        built = {(name, d["name"]) for kind, name, docs in db.calls for d in docs}
        expected = {(s.collection, cci.index_name(s)) for s in self.specs
                    if s.collection in ("links", "texts")} | {("topics", "slug_1")}
        self.assertEqual(built, expected)
        self.assertEqual(state, {"schema": 1, "index_set": "read",
                                 "unindexed_collections": ["groups", "place"]})
        self.assertIn("no index on 2: groups, place", out)

    def test_extras_are_not_duplicated_when_upstream_defines_them(self):
        specs = self.specs + [cci.Spec("topics", (["slug"],), {})]
        chosen, mode = run_quietly(cci.select_read_set, specs, self.read_file(["links", "topics"]))[0]
        self.assertEqual(mode, "read")
        self.assertEqual([cci.index_name(s) for s in chosen if s.collection == "topics"], ["slug_1"])

    def test_any_doubt_falls_back_to_the_full_set(self):
        cases = {
            "missing": os.path.join(self.tmp.name, "absent.json"),
            "empty": self.read_file([]),
            "not names": self.read_file([1, 2]),
            "no links": self.read_file(["texts"]),
        }
        for label, path in cases.items():
            with self.subTest(label):
                (chosen, mode), _ = run_quietly(cci.select_read_set, self.specs, path)
                self.assertEqual((len(chosen), mode), (len(self.specs), "full"))

    def test_full_mode_leaves_nothing_unindexed(self):
        _, report, state, _ = self.run_build({"SEFARIA_INDEX_SET": "full"})
        self.assertEqual(state["unindexed_collections"], [])
        self.assertEqual(report["index_set"], "full")

    def test_links_plan_failure_builds_the_full_set_and_clears_the_list(self):
        db = FakeDB(plan=[{"stage": "SORT", "inputStage": {"stage": "COLLSCAN"}},
                          {"stage": "FETCH", "inputStage": {"stage": "IXSCAN", "indexName": "refs.0_1"}}])
        _, report, state, _ = self.run_build(
            {"SEFARIA_EXPORT_READ_COLLECTIONS_FILE": self.read_file(["links"])}, db=db)
        self.assertEqual(report["index_set"], "read→full")
        self.assertEqual(state["unindexed_collections"], [])

    def test_the_committed_read_set_is_well_formed(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            cci.READ_COLLECTIONS_FILE_DEFAULT)
        with open(path, encoding="utf-8") as handle:
            collections = json.load(handle)["collections"]
        self.assertIn("links", collections)
        self.assertEqual(collections, sorted(set(collections)))
        self.assertNotIn("webpages", collections)


if __name__ == "__main__":
    unittest.main()
