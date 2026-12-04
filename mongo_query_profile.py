#!/usr/bin/env python3
"""Record which queries, collections and indexes the export really uses.

Issue #8, E04/E11.  ensure_indices() builds Sefaria's whole application index
set (120 specs) and the dump restores every collection, but nobody has
observed which of them the export reads.  This tool turns MongoDB's profiler
on for one (benchmark) run and summarises system.profile afterwards:

  enable  profile level 2 on the Sefaria DB with a large capped
          system.profile (the 1 MB default would wrap within seconds).
          Run it after the restore + index build, before the exports.
  report  stop profiling, then aggregate system.profile by namespace,
          operation, planSummary and *query shape* (every literal replaced by
          its type, so no Sefaria text is written out).  It flags COLLSCANs of
          collections above --collscan-min-docs and blocking sorts, lists the
          indexes the planner chose (mapped from planSummary key patterns to
          index names) and the collections read, and can write that index
          list in the format create_critical_indexes.py reads for
          SEFARIA_INDEX_SET=export (--index-set-out).

The output belongs outside exports/ (output/profile/ in the container): the
exports tree is hashed into the release manifest.  The profiler costs time;
a profiled run measures *what* is used, never how fast.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
from collections import defaultdict

DEFAULT_SIZE_MB = 2048
READ_COMMANDS = ("find", "aggregate", "count", "distinct", "getMore", "findAndModify")
_SCAN_RE = re.compile(r"\b([A-Z][A-Z0-9_]*) \{ ([^}]*) \}")


def connect():
    from pymongo import MongoClient
    client = MongoClient(host=os.environ.get("MONGO_HOST", "127.0.0.1"),
                         port=int(os.environ.get("MONGO_PORT", "27017")))
    return client, client[os.environ.get("MONGO_DB_NAME", "sefaria")]


# ---------------------------------------------------------------------------
# enable
# ---------------------------------------------------------------------------
def enable(db, size_mb=DEFAULT_SIZE_MB) -> dict:
    db.command({"profile": 0})
    db.drop_collection("system.profile")
    db.create_collection("system.profile", capped=True, size=size_mb * 1024 * 1024)
    db.command({"profile": 2, "slowms": 0})
    return {"db": db.name, "level": 2, "size_mb": size_mb,
            "enabled_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------
def shape(value):
    """Structure without data: keys and operators kept, literals → <type>."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        shapes = []
        for item in value:
            item_shape = shape(item)
            if item_shape not in shapes:
                shapes.append(item_shape)
        return shapes
    if isinstance(value, str) and value.startswith("$"):
        return value  # a field path or variable ("$type"), i.e. structure
    return f"<{type(value).__name__}>"


def command_shape(entry) -> dict:
    """The query part of a profile entry, for getMore its originating command."""
    command = entry.get("originatingCommand") if entry.get("op") == "getmore" else None
    command = command or entry.get("command") or {}
    name = next(iter(command), None)
    out = {"command": name}
    for key in ("filter", "query", "q", "pipeline", "key", "update", "updates", "deletes"):
        if key in command:
            out[key] = shape(command[key])
    # Sort and projection are structure, not data: keep them literally.
    for key in ("sort", "projection"):
        if isinstance(command.get(key), dict):
            out[key] = dict(command[key])
    for key in ("limit", "skip", "batchSize", "hint"):
        if key in command:
            out[key] = command[key] if key == "hint" else shape(command[key])
    return out


def parse_plan_summary(summary):
    """'IXSCAN { refs.0: 1 }, IXSCAN { a: 1, b: -1 }' → [(stage, ((field, dir), ...)), ...]."""
    scans = []
    for stage, body in _SCAN_RE.findall(summary or ""):
        fields = []
        for part in body.split(", "):
            field, _, direction = part.rpartition(": ")
            fields.append((field.strip(), direction.strip().strip('"')))
        scans.append((stage, tuple(fields)))
    return scans


def key_pattern(key_doc) -> tuple:
    return tuple((field, str(direction)) for field, direction in key_doc.items())


def index_catalogue(db, collections) -> dict:
    catalogue = {}
    for name in collections:
        try:
            catalogue[name] = {key_pattern(index["key"]): index["name"]
                               for index in db[name].list_indexes()}
        except Exception:  # noqa: BLE001 - a dropped/absent collection has none
            catalogue[name] = {}
    return catalogue


def summarise(entries, counts, catalogue, collscan_min_docs, db_name) -> dict:
    groups = {}
    used = defaultdict(lambda: {"ops": 0, "millis": 0})
    read = defaultdict(int)
    first_ts = last_ts = None
    total = 0
    for entry in entries:
        total += 1
        ts = entry.get("ts")
        if ts is not None:
            first_ts = ts if first_ts is None or ts < first_ts else first_ts
            last_ts = ts if last_ts is None or ts > last_ts else last_ts
        ns = entry.get("ns", "")
        collection = ns.split(".", 1)[1] if "." in ns else ns
        if collection.startswith("system."):
            continue
        op = entry.get("op")
        query = command_shape(entry)
        plan = entry.get("planSummary", "")
        key = json.dumps([ns, op, plan, query], sort_keys=False, default=str)
        group = groups.get(key)
        if group is None:
            group = groups[key] = {
                "ns": ns, "op": op, "planSummary": plan, "shape": query,
                "count": 0, "millis": 0, "max_millis": 0, "docsExamined": 0,
                "keysExamined": 0, "nreturned": 0, "hasSortStage": False,
                "queryHash": entry.get("queryHash"),
            }
        millis = int(entry.get("millis") or 0)
        group["count"] += 1
        group["millis"] += millis
        group["max_millis"] = max(group["max_millis"], millis)
        for field in ("docsExamined", "keysExamined", "nreturned"):
            group[field] += int(entry.get(field) or 0)
        group["hasSortStage"] = group["hasSortStage"] or bool(entry.get("hasSortStage"))
        if op in ("query", "getmore") or query.get("command") in READ_COMMANDS:
            read[collection] += 1
        for stage, pattern in parse_plan_summary(plan):
            name = catalogue.get(collection, {}).get(pattern)
            slot = used[(collection, name or "?" + json.dumps(pattern))]
            slot["ops"] += 1
            slot["millis"] += millis
            slot["stage"] = stage
            slot["key"] = [list(item) for item in pattern]
        if plan.startswith("IDHACK"):
            slot = used[(collection, "_id_")]
            slot["ops"] += 1
            slot["millis"] += millis
            slot["stage"] = "IDHACK"
            slot["key"] = [["_id", "1"]]

    ordered = sorted(groups.values(), key=lambda g: (-g["millis"], -g["count"]))
    flags = []
    for group in ordered:
        collection = group["ns"].split(".", 1)[-1]
        if "COLLSCAN" in group["planSummary"] and counts.get(collection, 0) > collscan_min_docs:
            flags.append({"flag": "COLLSCAN", "ns": group["ns"], "docs": counts.get(collection),
                          "count": group["count"], "millis": group["millis"], "shape": group["shape"]})
        if group["hasSortStage"]:
            flags.append({"flag": "BLOCKING_SORT", "ns": group["ns"], "count": group["count"],
                          "millis": group["millis"], "shape": group["shape"]})
    used_list = [dict(collection=collection, name=name, **stats)
                 for (collection, name), stats in sorted(used.items())]
    return {
        "db": db_name,
        "entries": total,
        "first_ts": first_ts, "last_ts": last_ts,
        "collections_read": dict(sorted(read.items())),
        "collection_docs": counts,
        "indexes_used": used_list,
        "flags": flags,
        "groups": ordered,
    }


def export_index_set(report) -> dict:
    """create_critical_indexes.py's SEFARIA_EXPORT_INDEX_SET_FILE format."""
    indexes = [{"collection": item["collection"], "name": item["name"]}
               for item in report["indexes_used"]
               if item["name"] != "_id_" and not item["name"].startswith("?")]
    return {
        "schema": 1,
        "derived_from": "mongo_query_profile.py report",
        "profile_entries": report["entries"],
        "possibly_wrapped": report.get("possibly_wrapped"),
        "indexes": indexes,
    }


def report(db, collscan_min_docs=10000):
    db.command({"profile": 0})
    stats = db.command("collStats", "system.profile")
    collections = [name for name in db.list_collection_names() if not name.startswith("system.")]
    counts = {name: db[name].estimated_document_count() for name in collections}
    catalogue = index_catalogue(db, collections)
    entries = db["system.profile"].find({}, sort=[("$natural", 1)])
    result = summarise(entries, counts, catalogue, collscan_min_docs, db.name)
    max_size = stats.get("maxSize") or 0
    # A capped collection that is (nearly) full has dropped its oldest entries.
    result["possibly_wrapped"] = bool(max_size) and stats.get("size", 0) >= 0.9 * max_size
    result["profile_bytes"] = stats.get("size")
    result["profile_max_bytes"] = max_size
    return result


def write_json(path, data):
    exports = os.environ.get("SEFARIA_EXPORT_PATH")
    if exports and os.path.commonpath([os.path.realpath(exports), os.path.realpath(path)]) \
            == os.path.realpath(exports):
        raise SystemExit(f"❌ refusing to write a profile inside the exports tree: {path}")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, default=str)
        handle.write("\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    e = sub.add_parser("enable")
    e.add_argument("--size-mb", type=int, default=DEFAULT_SIZE_MB)
    e.add_argument("--state-out")
    r = sub.add_parser("report")
    r.add_argument("--out", required=True)
    r.add_argument("--collscan-min-docs", type=int, default=10000)
    r.add_argument("--index-set-out")
    args = parser.parse_args(argv)
    client, db = connect()
    try:
        if args.action == "enable":
            state = enable(db, args.size_mb)
            if args.state_out:
                write_json(args.state_out, state)
            print(f"🔎 MongoDB profiler on for '{db.name}' (level 2, "
                  f"system.profile capped at {args.size_mb} MB)", flush=True)
            return 0
        result = report(db, args.collscan_min_docs)
        write_json(args.out, result)
        if args.index_set_out:
            write_json(args.index_set_out, export_index_set(result))
        print(f"🔎 profile: {result['entries']} entries, {len(result['groups'])} query shapes, "
              f"{len(result['collections_read'])} collections read, "
              f"{len(result['indexes_used'])} indexes used, {len(result['flags'])} flag(s)"
              f"{' — system.profile MAY HAVE WRAPPED' if result['possibly_wrapped'] else ''}; "
              f"written to {args.out}", flush=True)
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
