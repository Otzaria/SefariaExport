#!/usr/bin/env python3
"""Fail the run if the export scanned a collection that was left without indexes.

create_critical_indexes.py builds, by default, upstream's indexes only on the
collections the export was profiled to read (issue #8, E04: `webpages` alone
cost 356 s of a 358 s index pass and is never queried).  It writes the others
to index_set_state.json.  Their equivalence rests on one fact: the export never
queries them.  This check turns that fact into a run-time guarantee instead of
a snapshot of one profile.

Two server counters together see every query on such a collection, whose only
index is `_id_`: `$collStats: {queryExecStats: {}}` -> `collectionScans.total`
counts the plans that scanned the collection, and `$indexStats` counts each
use of `_id_` (an `_id` lookup, `{_id: {$in: ...}}`, an `_id` range or sort).
Verified on mongod 6.0.20: inserts, the collStats command, listIndexes,
estimated counts and both stats stages leave them at 0; find, count, distinct
and aggregate add a scan, `_id` queries an `_id_` access.  The check is "never
touched at all", deliberately stricter than "never planned differently".

Any use fails the run, naming the collection: a newer upstream started reading
it, and the index set must be re-profiled (or set SEFARIA_INDEX_SET=full).
Nothing about this check is best-effort: an unreadable state file or a counter
that cannot be read fails too.  It runs after the export and before step 16
drops the database.
"""
from __future__ import annotations

import json
import os
import sys

STATE_FILE_DEFAULT = "index_set_state.json"


class GuardError(RuntimeError):
    pass


def load_unindexed(path: str) -> list[str]:
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
        names = state["unindexed_collections"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise GuardError(f"cannot read the index set state {path}: {error}") from None
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        raise GuardError(f"{path}: unindexed_collections must be a list of names")
    return names


def collection_scans(db, name: str) -> int:
    """`collectionScans.total` for one collection; 0 when it does not exist."""
    from pymongo.errors import OperationFailure

    try:
        rows = list(db[name].aggregate([{"$collStats": {"queryExecStats": {}}}]))
    except OperationFailure as error:
        if error.code == 26:  # NamespaceNotFound: nothing there to read
            return 0
        raise GuardError(f"$collStats failed on {name}: {error}") from None
    try:
        total = rows[0]["queryExecStats"]["collectionScans"]["total"]
    except (IndexError, KeyError, TypeError):
        raise GuardError(f"$collStats returned no queryExecStats for {name}: {rows!r}") from None
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise GuardError(f"$collStats returned a non-count for {name}: {total!r}")
    return total


def index_accesses(db, name: str) -> int:
    """Uses of any index of the collection (`$indexStats` ops); 0 when absent."""
    from pymongo.errors import OperationFailure

    try:
        rows = list(db[name].aggregate([{"$indexStats": {}}]))
    except OperationFailure as error:
        if error.code == 26:
            return 0
        raise GuardError(f"$indexStats failed on {name}: {error}") from None
    total = 0
    for row in rows:
        try:
            ops = row["accesses"]["ops"]
        except (KeyError, TypeError):
            raise GuardError(f"$indexStats returned no access count for {name}: {row!r}") from None
        if isinstance(ops, bool) or not isinstance(ops, int) or ops < 0:
            raise GuardError(f"$indexStats returned a non-count for {name}: {ops!r}")
        total += ops
    return total


def verify(db, names: list[str]) -> dict:
    scans = {name: collection_scans(db, name) + index_accesses(db, name) for name in names}
    read = {name: count for name, count in scans.items() if count}
    if read:
        raise GuardError(
            "the export queried collection(s) that were deliberately left without "
            "indexes: " + ", ".join(f"{name} ({count} query/queries)"
                                    for name, count in sorted(read.items()))
            + ". Upstream now reads them: re-profile the export (export-benchmark.yml, "
            "candidate-profiled leg) and update export_read_collections.json, or run "
            "with SEFARIA_INDEX_SET=full.")
    return scans


def main() -> int:
    workspace = os.environ.get("GITHUB_WORKSPACE", os.getcwd())
    path = os.environ.get("SEFARIA_INDEX_STATE_FILE", os.path.join(workspace, STATE_FILE_DEFAULT))
    try:
        names = load_unindexed(path)
        if not names:
            print("✅ every upstream index collection was indexed; nothing to verify")
            return 0
        from pymongo import MongoClient

        client = MongoClient(
            os.environ.get("MONGO_HOST", "127.0.0.1"),
            int(os.environ.get("MONGO_PORT", "27017")),
            serverSelectionTimeoutMS=30000,
        )
        try:
            scans = verify(client[os.environ.get("MONGO_DB_NAME", "sefaria")], names)
        finally:
            client.close()
    except GuardError as error:
        print(f"❌ {error}", file=sys.stderr)
        return 1
    print(f"✅ the export never scanned the {len(names)} collection(s) left without "
          f"indexes ({', '.join(f'{n}={c}' for n, c in scans.items())})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
