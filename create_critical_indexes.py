#!/usr/bin/env python3
"""
Re-create all the MongoDB indexes Sefaria expects after a fresh restore.

Upstream Sefaria-Project ships the canonical list of indexes in
`sefaria.system.database.ensure_indices()` (120 specs at c2531fad, 9 of them
on `links`). The dump is restored without indexes, so this pass builds them —
most importantly `links.refs.0`, without which `export_links()` does a 2.44 GB
in-memory sort.

The list is never copied by hand: upstream's own `ensure_indices()` is run
against a recorder that captures every `create_index(*args, **kwargs)` call,
so whatever Sefaria adds or drops is what gets built.

How it is built (issue #8, E04).  Upstream issues one `createIndexes` per spec,
i.e. one full collection scan per index: 377 s in run 47136540548.  pymongo's
`create_index(keys, **kw)` is literally `create_indexes([IndexModel(keys,
**kw)])`, so this script sends the *same* index documents, one command per
collection: MongoDB builds every index of one createIndexes command in a single
collection scan.  Collections run concurrently on a small thread pool, longest
first (LPT), so the `links` build overlaps everything else.

Error semantics are upstream's.  Upstream logs each OperationFailure and goes
on (it fails on `groups.privateSlug` every week: duplicate nulls under a unique
index).  A batched command fails as a whole, so a failed collection is retried
one spec at a time, in upstream order, with upstream's exact log line.  Any
other exception propagates.  Returning is still not evidence that the critical
index exists: listIndexes must show every spec that did not fail that way,
and the links export plan is verified afterwards, before its millions of rows
are exported.

The builds run on a dedicated client WITHOUT a socket timeout.  Sefaria's own
client has socketTimeoutMS=300000, and a createIndexes answers only when its
build is done: through that client any build over 5 minutes raised
NetworkTimeout — a pre-existing master bug that failed an unchanged-master
benchmark run on a GitHub runner.  A network failure is never treated as one
of upstream's tolerated OperationFailures: the same command is re-sent, which
joins the build still running on the server.

Knobs (all optional):
  SEFARIA_INDEX_BUILD=batched|upstream  `upstream` calls ensure_indices() as is
  SEFARIA_INDEX_BUILD_PARALLELISM=2     concurrent collections (MongoDB 6.0
                                        runs at most 3 user index builds)
  SEFARIA_INDEX_BUILD_MEMORY_MB=0       maxIndexBuildMemoryUsageMegabytes for
                                        the build (0 = leave the server value)
  SEFARIA_INDEX_SET=read|full|export    `read` (default): upstream's full set
                                        for every collection the export reads
                                        (SEFARIA_EXPORT_READ_COLLECTIONS_FILE),
                                        plus `topics.slug`; nothing for the
                                        rest.  `full`: exactly upstream's 120.
                                        `export`: the reviewed per-index subset
                                        in SEFARIA_EXPORT_INDEX_SET_FILE.

The `read` set (issue #8, E04).  The export benchmark profiled every query of
a full export (mongo_query_profile.py, 192,513 operations): it reads 13
collections and never touches the others.  One of the others, `webpages`, cost
356 s of the 358 s index pass on its own (3 multikey indexes over ~5 GB) while
`links` took 108 s; nothing the export queries ever used them.  Collections
the export reads get every upstream spec, so no query plan the export runs can
change.  A collection that gets no index is listed in index_set_state.json and
verify_unread_collections.py fails the run after the export if anything ran a
collection scan on it ($collStats queryExecStats) — i.e. if a newer upstream
started reading it, the run stops instead of exporting with a plan that the
full set would not have used.

`topics.slug` is the one index upstream does not define.  The profile showed
`topics.find({slug}).limit(n)` 12,062 times as a COLLSCAN over 40,659 docs
(39 s profiled).  Equality on one field, no sort: an index scan returns equal
keys in RecordId order, and a WiredTiger collection scan walks RecordId order,
so both return the same documents in the same order.  The only other topics
query (`{subclass}` for authors.json) cannot use it.
"""
import concurrent.futures
import json
import os
import sys
import threading
import time
from collections import OrderedDict, namedtuple

from links_query import explain_command as links_explain_command

# ---------------------------------------------------------------------------
# Defaults, with the reason for each.  Local measurements: mongod 6.0.20,
# synthetic DB shaped like the 2026-12-03 dump (links 5,207,747 docs with
# expandedRefs arrays, webpages 1.56 M / 5.2 GB, texts 11,781 / 3.4 GB, ...),
# 2.5 GB WiredTiger cache, on a 10-core Mac shared with other heavy jobs
# (load 20-35), so only large differences mean anything:
#   upstream one-by-one                1404 s
#   batched, 1 collection at a time     210 / 222 s   (261 s with 800 MB sorter)
#   batched, 2 at a time, 800 MB        174 s
#   batched, 3 at a time                173 / 247 s   (193 / 305 s with 800 MB)
# Batching is the win (~6x).  Concurrency only overlaps the rest with links,
# and links itself slowed from 88-145 s alone to 173-305 s next to other
# builds, so its gain is small and noisy.
# * parallelism 2: links on one worker, everything else (webpages first) on
#   the other.  3 is MongoDB 6.0's maxNumActiveUserIndexBuilds; more would
#   only queue inside mongod.  Tune on the runner (4 vCPU) via the knob.
# * build memory 0 = keep the server's 200 MB maxIndexBuildMemoryUsageMegabytes:
#   800 MB showed no gain above the noise and raised mongod's peak RSS to
#   1.1-1.2 GB (0.66-0.86 GB at 200 MB).  It is the external sorter budget of
#   one createIndexes, outside the WiredTiger cache; the knob stays for runner
#   benchmarks (keep cache + parallelism x budget + ~0.5 GB under the
#   container limit, see docker-compose.yml).
DEFAULT_PARALLELISM = 2
DEFAULT_BUILD_MEMORY_MB = 0
INDEX_SET_FILE_DEFAULT = "export_index_set.json"
READ_COLLECTIONS_FILE_DEFAULT = "export_read_collections.json"
INDEX_STATE_FILE_DEFAULT = "index_set_state.json"
DEFAULT_INDEX_SET = "read"

Spec = namedtuple("Spec", "collection args kwargs")

_print_lock = threading.Lock()


def log(message: str) -> None:
    """One whole line per call, even from worker threads."""
    with _print_lock:
        print(message, flush=True)


# ---------------------------------------------------------------------------
# Capturing upstream's spec list
# ---------------------------------------------------------------------------
class CaptureError(RuntimeError):
    """ensure_indices() did something the recorder cannot represent exactly."""


# Arguments pymongo's create_index() treats as *command* options, not index
# options.  They cannot be merged into one batched command per collection
# without changing their meaning, so their presence aborts the capture and the
# upstream helper is run unchanged instead.
_COMMAND_LEVEL_KWARGS = frozenset({"session", "comment", "maxTimeMS", "commitQuorum"})


class _CollectionRecorder:
    def __init__(self, sink, name):
        self._sink = sink
        self._name = name

    def create_index(self, *args, **kwargs):
        if len(args) != 1:
            raise CaptureError(
                f"create_index on {self._name!r} with {len(args)} positional args")
        bad = _COMMAND_LEVEL_KWARGS.intersection(kwargs)
        if bad:
            raise CaptureError(
                f"create_index on {self._name!r} uses command options {sorted(bad)}")
        from pymongo import IndexModel
        # IndexModel normalises the keys exactly as create_index() does
        # (str -> [(field, ASCENDING)], list of pairs kept) and generates the
        # same name; constructing it here surfaces a bad spec at capture time.
        model = IndexModel(args[0], **kwargs)
        self._sink.append(Spec(self._name, tuple(args), dict(kwargs)))
        return model.document["name"]

    def __getattr__(self, name):
        raise CaptureError(
            f"ensure_indices() called {self._name}.{name}; only create_index is recorded")


class IndexRecorder:
    """Stands in for the pymongo Database handed to ensure_indices()."""

    def __init__(self):
        self.specs = []

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return _CollectionRecorder(self.specs, name)

    def __getitem__(self, name):
        return _CollectionRecorder(self.specs, name)


def capture_upstream_specs(ensure_indices) -> list:
    recorder = IndexRecorder()
    ensure_indices(active_db=recorder)
    if not recorder.specs:
        raise CaptureError("ensure_indices() recorded no create_index calls")
    return recorder.specs


def index_model(spec):
    from pymongo import IndexModel
    return IndexModel(spec.args[0], **spec.kwargs)


def index_name(spec) -> str:
    return index_model(spec).document["name"]


def group_by_collection(specs) -> "OrderedDict[str, list]":
    """Upstream order kept: collections by first appearance, specs within."""
    grouped = OrderedDict()
    for spec in specs:
        grouped.setdefault(spec.collection, []).append(spec)
    return grouped


# ---------------------------------------------------------------------------
# Optional reduced set (SEFARIA_INDEX_SET=export).  OFF by default.
# ---------------------------------------------------------------------------
# Indexes the export needs that upstream does not define; see the module
# docstring for the equivalence argument.  Built only with the `read` set.
EXPORT_EXTRA_SPECS = (Spec("topics", (["slug"],), {}),)


def select_read_set(specs, read_file):
    """Upstream's specs for every collection the export reads, plus the extras.

    Returns (specs, "read"), or (all specs, "full") on any doubt about the file.
    """
    try:
        with open(read_file, encoding="utf-8") as handle:
            read = json.load(handle)["collections"]
        if (not isinstance(read, list) or not read
                or not all(isinstance(name, str) and name for name in read)):
            raise ValueError("`collections` must be a non-empty list of names")
    except (OSError, ValueError, KeyError, TypeError) as error:
        log(f"⚠️  SEFARIA_INDEX_SET=read but {read_file} is unusable ({error}); "
            "falling back to the full upstream set.")
        return list(specs), "full"
    read = set(read)
    if "links" not in read:
        log(f"⚠️  {read_file} does not list `links`; falling back to the full upstream set.")
        return list(specs), "full"
    chosen = [spec for spec in specs if spec.collection in read]
    present = {(spec.collection, index_name(spec)) for spec in chosen}
    for extra in EXPORT_EXTRA_SPECS:
        if (extra.collection, index_name(extra)) not in present:
            chosen.append(extra)
            present.add((extra.collection, index_name(extra)))
    skipped = sorted({spec.collection for spec in specs} - read)
    log(f"ℹ️  SEFARIA_INDEX_SET=read: {len(chosen)} spec(s) on the {len(read)} collection(s) "
        f"the export reads ({len(specs)} upstream specs on "
        f"{len({spec.collection for spec in specs})} collections); no index on "
        f"{len(skipped)}: {', '.join(skipped)}")
    return chosen, "read"


def select_index_set(specs, mode, set_file, read_file=None):
    """Return (specs_to_build, effective_mode).

    `export` keeps only the upstream specs named in a reviewed JSON file
    ({"indexes": [{"collection": ..., "name": ...}, ...]}) that the query
    profile (mongo_query_profile.py) derived.  Any doubt — no file, bad JSON,
    or a listed index upstream no longer defines — falls back to the full set.
    """
    if mode == "full":
        return list(specs), "full"
    if mode == "read":
        return select_read_set(specs, read_file or READ_COLLECTIONS_FILE_DEFAULT)
    if mode != "export":
        raise SystemExit(
            f"❌ Unknown SEFARIA_INDEX_SET={mode!r}; use 'read' (default), 'full' or 'export'.")
    try:
        with open(set_file, encoding="utf-8") as handle:
            wanted = {(item["collection"], item["name"])
                      for item in json.load(handle)["indexes"]}
    except (OSError, ValueError, KeyError, TypeError) as error:
        log(f"⚠️  SEFARIA_INDEX_SET=export but {set_file} is unusable ({error}); "
            "falling back to the full upstream set.")
        return list(specs), "full"
    available = {(spec.collection, index_name(spec)): spec for spec in specs}
    missing = sorted(wanted - set(available))
    if missing or not wanted:
        log(f"⚠️  The export index set names {len(missing)} index(es) upstream no "
            f"longer defines ({missing[:5]}); falling back to the full upstream set.")
        return list(specs), "full"
    chosen = [spec for spec in specs if (spec.collection, index_name(spec)) in wanted]
    log(f"ℹ️  SEFARIA_INDEX_SET=export: building {len(chosen)} of {len(specs)} "
        f"upstream index specs from {set_file}.")
    return chosen, "export"


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------
def estimated_cost(db, collection, n_specs) -> float:
    """Crude build-cost proxy for LPT ordering: one scan of the data plus the
    keys to sort.  0 for a collection that does not exist yet."""
    from pymongo.errors import OperationFailure
    try:
        stats = db.command("collStats", collection)
    except OperationFailure:
        return 0.0
    size = float(stats.get("size") or 0)
    count = float(stats.get("count") or 0)
    return size + count * n_specs * 100.0


def upstream_failure_line(spec, error) -> str:
    # Byte-for-byte the line upstream's ensure_indices() prints.
    return f"Collection: {spec.collection}, args: {list(spec.args)}, kwargs: {spec.kwargs}\n{error}"


# A createIndexes whose client connection dies does NOT stop the build on the
# server.  Re-sending the identical command joins it: measured on mongod 6.0.20,
# a second createIndexes for the same (or a subset of the) specs issued while
# the first was building waited and returned success when that build finished.
# So a network failure is retried with the same command — never swallowed, and
# never logged as one of upstream's tolerated OperationFailures.
NETWORK_RETRIES = 3
NETWORK_RETRY_SECONDS = 10


def with_network_retry(action, what):
    from pymongo.errors import ConnectionFailure
    attempt = 0
    while True:
        try:
            return action()
        except ConnectionFailure as error:  # AutoReconnect, NetworkTimeout, ...
            attempt += 1
            if attempt > NETWORK_RETRIES:
                log(f"❌ {what}: still no answer after {NETWORK_RETRIES} retries ({error})")
                raise
            log(f"↻  {what}: {type(error).__name__} ({error}); the server keeps "
                f"building — re-sending the same command to join it "
                f"(retry {attempt}/{NETWORK_RETRIES})")
            time.sleep(NETWORK_RETRY_SECONDS * attempt)


def build_one_by_one(db, collection, specs, timings):
    from pymongo.errors import OperationFailure
    for spec in specs:
        name = index_name(spec)
        started = time.monotonic()
        try:
            with_network_retry(
                lambda: getattr(db, collection).create_index(*spec.args, **spec.kwargs),
                f"create_index {collection}.{name}")
            status = "ok"
        except OperationFailure as error:
            log(upstream_failure_line(spec, error))
            status = "failed"
        elapsed = time.monotonic() - started
        timings.append({"collection": collection, "index": name,
                        "seconds": round(elapsed, 3), "status": status})
        log(f"⏱️  index {collection}.{name}: {elapsed:.1f}s ({status})")


def build_collection(db, collection, specs, timings, batched=True):
    from pymongo.errors import OperationFailure
    started = time.monotonic()
    if not batched or len(specs) == 1:
        build_one_by_one(db, collection, specs, timings)
        mode = "one-by-one"
    else:
        try:
            with_network_retry(
                lambda: db[collection].create_indexes([index_model(spec) for spec in specs]),
                f"createIndexes {collection} ({len(specs)} indexes)")
            mode = "batched"
            timings.append({"collection": collection,
                            "index": ",".join(index_name(spec) for spec in specs),
                            "seconds": round(time.monotonic() - started, 3),
                            "status": "ok"})
        except OperationFailure as error:
            # The whole command is rolled back. Redo it upstream's way so each
            # bad spec is logged exactly as upstream logs it and the good ones
            # are still built.
            log(f"↩️  batched build of {collection} failed after "
                f"{time.monotonic() - started:.1f}s "
                f"({getattr(error, 'code', None)}: {str(error)[:200]}); "
                "retrying its specs one by one")
            build_one_by_one(db, collection, specs, timings)
            mode = "batched→one-by-one"
    elapsed = time.monotonic() - started
    log(f"⏱️  collection {collection}: {len(specs)} index(es) in {elapsed:.1f}s ({mode})")
    return elapsed


def build_indexes(db, specs, parallelism, batched=True) -> dict:
    grouped = group_by_collection(specs)
    costs = {col: estimated_cost(db, col, len(items)) for col, items in grouped.items()}
    # LPT: the longest build starts first so the pool overlaps it with the rest.
    # sorted() is stable, so equal costs keep upstream order.
    order = sorted(grouped, key=lambda col: -costs[col])
    timings = []
    per_collection = {}
    log(f"🔧 Building {len(specs)} index spec(s) on {len(grouped)} collection(s): "
        f"{'one createIndexes per collection' if batched else 'one createIndexes per spec'}, "
        f"{parallelism} at a time, longest first ({', '.join(order[:3])}, ...)")
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, parallelism),
                                                 thread_name_prefix="index-build")
    try:
        futures = {pool.submit(build_collection, db, col, grouped[col], timings, batched): col
                   for col in order}
        for future in concurrent.futures.as_completed(futures):
            per_collection[futures[future]] = round(future.result(), 3)
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    verify_built(db, grouped, timings)
    return {"collections": per_collection, "indexes": timings, "order": order}


def verify_built(db, grouped, timings):
    """Every spec is either listed by listIndexes or was a logged OperationFailure.

    A command that returned without the index existing (a dropped connection,
    a build aborted server-side, ...) would otherwise pass unnoticed exactly
    like upstream's swallowed failures.  It is named in upstream's format and
    the run stops: that is not one of the failures upstream tolerates.
    """
    failed = {(item["collection"], item["index"]) for item in timings
              if item["status"] == "failed"}
    missing = []
    for collection, specs in grouped.items():
        present = {index["name"] for index in with_network_retry(
            lambda: list(db[collection].list_indexes()), f"listIndexes {collection}")}
        for spec in specs:
            name = index_name(spec)
            if name not in present and (collection, name) not in failed:
                missing.append(spec)
                log(upstream_failure_line(spec, "missing after its createIndexes returned "
                                                "(not a reported OperationFailure)"))
    if missing:
        raise RuntimeError(
            f"{len(missing)} index(es) are missing although their build reported no "
            "error; refusing to continue with an unverified index set.")
    log(f"🔎 listIndexes confirms every built spec "
        f"({sum(len(v) for v in grouped.values()) - len(failed)} present, "
        f"{len(failed)} upstream-tolerated failure(s))")


class build_memory_limit:
    """Raise maxIndexBuildMemoryUsageMegabytes for the build, then restore it.

    Purely a speed setting: when it cannot be read or set the build goes on
    with the server's value.
    """
    PARAM = "maxIndexBuildMemoryUsageMegabytes"

    def __init__(self, db, megabytes):
        self.admin = db.client.admin
        self.megabytes = megabytes
        self.previous = None

    def __enter__(self):
        from pymongo.errors import PyMongoError
        if not self.megabytes:
            return self
        try:
            self.previous = self.admin.command({"getParameter": 1, self.PARAM: 1})[self.PARAM]
            self.admin.command({"setParameter": 1, self.PARAM: self.megabytes})
            log(f"ℹ️  {self.PARAM}: {self.previous} → {self.megabytes}")
        except (PyMongoError, KeyError, TypeError) as error:
            self.previous = None
            log(f"⚠️  could not set {self.PARAM} ({error}); using the server value")
        return self

    def __exit__(self, *exc):
        from pymongo.errors import PyMongoError
        if self.previous is not None:
            try:
                self.admin.command({"setParameter": 1, self.PARAM: self.previous})
            except PyMongoError as error:
                log(f"⚠️  could not restore {self.PARAM} ({error})")
        return False


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------
def _plan_nodes(value):
    """Walk the winning logical plan, including classic and SBE wrappers.

    Rejected alternatives and SBE's internal text plan are not the chosen
    logical tree. In particular, a rejected SORT must not fail a valid IXSCAN.
    """
    if isinstance(value, dict):
        if isinstance(value.get("stage"), str):
            yield value
        for key, child in value.items():
            if key not in ("rejectedPlans", "slotBasedPlan"):
                yield from _plan_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _plan_nodes(child)


def verify_links_query_plan(db) -> dict:
    """Reject a blocking sort for the exporter's exact find/projection/sort.

    The shape comes from links_query.py, the module the exporter itself builds
    its cursor from, so the explained query is the exported query.
    queryPlanner does not execute the export query to completion. Avoid
    Cursor.explain(), whose driver default can request execution statistics.
    No hint is used: reverse and compound indexes are valid if the planner
    can obtain the requested order from them.
    """
    explained = db.command(links_explain_command())
    planner = explained.get("queryPlanner") if isinstance(explained, dict) else None
    winning = planner.get("winningPlan") if isinstance(planner, dict) else None
    nodes = list(_plan_nodes(winning))
    stages = [node["stage"] for node in nodes]
    if not stages:
        raise RuntimeError(
            "Cannot verify the links export query plan: no winning stages "
            "in MongoDB explain output. Refusing to continue unchecked."
        )
    if "SORT" in stages:
        raise RuntimeError(
            "The links export still requires a blocking SORT on refs.0 after "
            "ensure_indices(). Check the index creation errors above and the "
            "usable refs.0 indexes; refusing to export with an unindexed sort."
        )
    return {
        "stages": stages,
        "indexes": list(dict.fromkeys(
            node["indexName"] for node in nodes if "indexName" in node
        )),
    }


def _report_plan(db):
    started = time.monotonic()
    plan = verify_links_query_plan(db)
    elapsed = time.monotonic() - started
    log(f"✅ Links export plan verified in {elapsed:.3f}s: "
        f"stages={','.join(plan['stages'])}; "
        f"indexes={','.join(plan['indexes']) or '(none)'}")
    return plan


class _TruthyDatabase:
    """Hands `db` to upstream's `active_db = active_db or db`: a pymongo
    Database refuses bool(), so it cannot be passed there directly."""

    def __init__(self, database):
        self._database = database

    def __getattr__(self, name):
        return getattr(self._database, name)

    def __getitem__(self, name):
        return self._database[name]


def run_upstream_unchanged(ensure_indices, db):
    """Upstream's own loop, on the build client when its signature allows it."""
    import inspect
    try:
        takes_db = "active_db" in inspect.signature(ensure_indices).parameters
    except (TypeError, ValueError):
        takes_db = False
    if takes_db:
        ensure_indices(active_db=_TruthyDatabase(db))
    else:
        log("⚠️  ensure_indices() takes no active_db; it runs on Sefaria's own client "
            "(socketTimeoutMS=300000: a build longer than 5 min raises NetworkTimeout).")
        ensure_indices()


# Sefaria's module-level client sets socketTimeoutMS=300000 (5 min) for its
# web/ES workloads.  A createIndexes is ONE request that answers only when the
# build is done, so through that client any index build longer than 5 minutes
# raises NetworkTimeout.  That is a pre-existing bug of the one-by-one pass:
# the orchestrator's A/A benchmark of unchanged master failed exactly so, ~8
# minutes into ensure_indices() on a GitHub runner ("mongodb:27017: timed out
# (configured timeouts: socketTimeoutMS: 300000.0ms ...)"), on a single links
# index.  A batched links command takes longer still.  The builds therefore
# run on a dedicated client with no socket timeout; dead connections are
# bounded by the retry-and-join logic above, not by a socket deadline.
BUILD_CLIENT_TIMEOUTS = {
    "socketTimeoutMS": None,
    "connectTimeoutMS": 20_000,
    "serverSelectionTimeoutMS": 60_000,
}


def build_client(settings, db_name):
    """A MongoClient to the same server/DB/credentials as Sefaria's, without
    Sefaria's 5-minute socket timeout.  Mirrors sefaria/system/database.py."""
    import urllib.parse
    from pymongo import MongoClient
    user = getattr(settings, "SEFARIA_DB_USER", None)
    password = getattr(settings, "SEFARIA_DB_PASSWORD", None)
    replica_set = getattr(settings, "MONGO_REPLICASET_NAME", None)
    if replica_set is None:
        credentials = {"username": user, "password": password} if user and password else {}
        client = MongoClient(settings.MONGO_HOST, settings.MONGO_PORT,
                             **credentials, **BUILD_CLIENT_TIMEOUTS)
    else:
        auth = (f"{urllib.parse.quote_plus(user)}:{urllib.parse.quote_plus(password)}@"
                if user and password else "")
        client = MongoClient(
            f"mongodb://{auth}{settings.MONGO_HOST}/?ssl=false&readPreference=primaryPreferred"
            f"&replicaSet={replica_set}", **BUILD_CLIENT_TIMEOUTS)
    return client, client[db_name]


def write_index_state(path, upstream_specs, built_specs, index_set) -> None:
    """Which upstream collections got no index, for verify_unread_collections.py.

    Written (atomically) before anything is built and rewritten after, so a
    crash can never leave a previous run's list behind.  Lives in the
    workspace, never under exports/.
    """
    if not path:
        return
    built = {spec.collection for spec in built_specs or ()}
    upstream = {spec.collection for spec in upstream_specs or ()}
    state = {
        "schema": 1,
        "index_set": index_set,
        "unindexed_collections": sorted(upstream - built),
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def ensure_and_verify_indexes(ensure_indices, db, env=None, report_path=None,
                              state_path=None) -> dict:
    env = os.environ if env is None else env
    build = env.get("SEFARIA_INDEX_BUILD", "batched")
    if build not in ("batched", "upstream"):
        raise SystemExit(f"❌ Unknown SEFARIA_INDEX_BUILD={build!r}; use 'batched' or 'upstream'.")
    report = {"mode": build}
    specs = None
    if build == "batched":
        try:
            specs = capture_upstream_specs(ensure_indices)
        except Exception as error:  # noqa: BLE001 - any misfit means "run upstream as is"
            # The recorder touches no database, so whatever went wrong is a
            # mismatch between it and upstream's helper (a new signature, a
            # call it does not model, ...). Upstream's own code then runs
            # unchanged: slower, never different.
            log(f"⚠️  Cannot capture upstream's index list exactly "
                f"({type(error).__name__}: {error}); running ensure_indices() unchanged instead.")
            report["mode"] = "upstream (capture failed)"

    # Until the build has decided otherwise, every upstream collection counts
    # as indexed (the guard then checks nothing); a crash before the decision
    # therefore never leaves an older list behind.
    write_index_state(state_path, specs, specs, "pending")
    started = time.monotonic()
    if specs is None:
        # The upstream pass may take minutes and exposes no progress callback.
        log("🔧 Running sefaria.system.database.ensure_indices() "
            "(~6-7 min, no output until it finishes) ...")
        run_upstream_unchanged(ensure_indices, db)
    else:
        parallelism = int(env.get("SEFARIA_INDEX_BUILD_PARALLELISM", DEFAULT_PARALLELISM))
        memory_mb = int(env.get("SEFARIA_INDEX_BUILD_MEMORY_MB", DEFAULT_BUILD_MEMORY_MB))
        chosen, index_set = select_index_set(
            specs, env.get("SEFARIA_INDEX_SET", DEFAULT_INDEX_SET),
            env.get("SEFARIA_EXPORT_INDEX_SET_FILE", INDEX_SET_FILE_DEFAULT),
            env.get("SEFARIA_EXPORT_READ_COLLECTIONS_FILE", READ_COLLECTIONS_FILE_DEFAULT))
        report.update(index_set=index_set, parallelism=parallelism,
                      build_memory_mb=memory_mb, upstream_specs=len(specs),
                      built_specs=len(chosen))
        write_index_state(state_path, specs, chosen, index_set)
        with build_memory_limit(db, memory_mb):
            report["build"] = build_indexes(db, chosen, parallelism)
    elapsed = time.monotonic() - started
    report["seconds"] = round(elapsed, 3)
    # Returning is not evidence that every index was created: failures are
    # logged and swallowed (upstream semantics). Only the critical links plan
    # is verified below.
    log(f"Index creation pass returned after {elapsed:.0f}s; "
        "checking the links export query plan...")
    try:
        report["links_plan"] = _report_plan(db)
    except RuntimeError:
        if report.get("index_set") not in ("export", "read"):
            raise
        # The reduced set's explicit fallback: build everything, verify again.
        log("⚠️  The reduced index set does not serve the links export; "
            "building the full upstream set and verifying again.")
        report["index_set"] = report["index_set"] + "→full"
        with build_memory_limit(db, report["build_memory_mb"]):
            report["fallback_build"] = build_indexes(db, specs, report["parallelism"])
        write_index_state(state_path, specs, specs, report["index_set"])
        report["links_plan"] = _report_plan(db)
    finally:
        _write_report(report_path, report)
    return report


def _write_report(path, report):
    """Timings for issue #8's E02, outside exports/ (never hashed or shipped)."""
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, default=str)
            handle.write("\n")
    except OSError as error:
        log(f"⚠️  could not write {path}: {error}")


def main() -> int:
    workspace = os.environ.get("GITHUB_WORKSPACE", os.getcwd())
    perf_dir = os.environ.get("PERF_DIR") or os.path.join(workspace, "output", "performance")
    report_path = os.path.join(os.path.abspath(perf_dir), "index_build.json")
    # Resolve a relative set file before chdir into the upstream checkout.
    set_file = os.environ.get("SEFARIA_EXPORT_INDEX_SET_FILE")
    env = dict(os.environ)
    here = os.path.dirname(os.path.abspath(__file__))
    env["SEFARIA_EXPORT_INDEX_SET_FILE"] = os.path.abspath(
        set_file or os.path.join(here, INDEX_SET_FILE_DEFAULT))
    read_file = os.environ.get("SEFARIA_EXPORT_READ_COLLECTIONS_FILE")
    env["SEFARIA_EXPORT_READ_COLLECTIONS_FILE"] = os.path.abspath(
        read_file or os.path.join(here, READ_COLLECTIONS_FILE_DEFAULT))
    # Read by verify_unread_collections.py after the export; the workspace is
    # never shipped (exports/ is, and this is not under it).
    state_path = os.path.abspath(os.environ.get(
        "SEFARIA_INDEX_STATE_FILE", os.path.join(workspace, INDEX_STATE_FILE_DEFAULT)))
    proj_dir = os.path.join(workspace, "Sefaria-Project")
    sys.path.insert(0, os.path.abspath(proj_dir))
    os.chdir(proj_dir)

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "sefaria.settings")

    import django
    django.setup()

    from sefaria.system import database as sefaria_database

    client, build_db = build_client(sefaria_database, sefaria_database.db.name)
    try:
        ensure_and_verify_indexes(sefaria_database.ensure_indices, build_db,
                                  env=env, report_path=report_path,
                                  state_path=state_path)
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
