#!/usr/bin/env bash
set -euo pipefail

# Configurable via env, with sensible defaults
MONGO_HOST=${MONGO_HOST:-127.0.0.1}
MONGO_PORT=${MONGO_PORT:-27017}
MONGO_DB_NAME=${MONGO_DB_NAME:-sefaria}

# How to handle index restoration:
#   all        -> restore all indexes via metadata-only pass
#   skip_links -> restore all indexes EXCEPT for the heavy sefaria.links indexes (default)
#   none       -> do not restore any indexes (data only)
RESTORE_INDEXES_MODE=${RESTORE_INDEXES_MODE:-skip_links}

echo "📦 Preparing to restore MongoDB dump"
echo "   Host: ${MONGO_HOST}:${MONGO_PORT}"
echo "   DB  : ${MONGO_DB_NAME}"
echo "   Index mode: ${RESTORE_INDEXES_MODE} (override with RESTORE_INDEXES_MODE=all|skip_links|none)"

if [ ! -d mongo_dump_pkg/sefaria ]; then
  echo "❌ mongo_dump_pkg/sefaria not found"; exit 1
fi

# mongorestore parallelism (issue #8, E11).  Defaults are mongorestore's own.
#
# * MONGORESTORE_PARALLEL_COLLECTIONS: collections restored at once.  Run
#   47136540548: links (5.2 M docs, 2.23 GB) took the whole 93 s, every other
#   collection was done 14 s before it, so more collections cannot shorten
#   the restore; the knob is there for the benchmark, not raised.
# * MONGORESTORE_INSERTION_WORKERS: >1 splits ONE collection's inserts across
#   workers, so documents get RecordIds out of dump order.  Exports read that
#   order back: the links cursor sorts on refs.0 only and its ties come back in
#   RecordId order; unsorted finds return natural order.  Output bytes would
#   then depend on thread timing, so >1 is refused unless
#   MONGORESTORE_ALLOW_REORDER=true says the run is a measurement, not a release.
# * MONGORESTORE_BATCH_SIZE: documents per insert batch (tool default 1000;
#   the tool still splits a batch at 16 MB).  Same single worker, same order,
#   fewer round trips.  Measured locally (mongorestore 100.9.4 → mongod 6.0.20,
#   synthetic links.bson: 5,207,747 docs / 2.7 GB, host shared with other
#   jobs): 1000 → 119 / 126 s; 10000 → 71 / 82 s; 50000 → 66 s.  Every run
#   left natural (RecordId) order byte-identical to the dump file's order,
#   while 4 insertion workers (33 s) did not — the reason for the guard above.
#   Blank = the tool default.
MONGORESTORE_PARALLEL_COLLECTIONS=${MONGORESTORE_PARALLEL_COLLECTIONS:-4}
MONGORESTORE_INSERTION_WORKERS=${MONGORESTORE_INSERTION_WORKERS:-1}
MONGORESTORE_BATCH_SIZE=${MONGORESTORE_BATCH_SIZE-10000}
if [ "${MONGORESTORE_INSERTION_WORKERS}" != "1" ] && [ "${MONGORESTORE_ALLOW_REORDER:-false}" != "true" ]; then
  echo "❌ MONGORESTORE_INSERTION_WORKERS=${MONGORESTORE_INSERTION_WORKERS} reorders documents inside a collection" \
       "and can change exported bytes; set MONGORESTORE_ALLOW_REORDER=true only for a measurement run." >&2
  exit 2
fi
restore_tuning=(--numParallelCollections "${MONGORESTORE_PARALLEL_COLLECTIONS}"
                --numInsertionWorkersPerCollection "${MONGORESTORE_INSERTION_WORKERS}")
if [ -n "${MONGORESTORE_BATCH_SIZE}" ]; then
  restore_tuning+=(--batchSize "${MONGORESTORE_BATCH_SIZE}")
fi

# Phase 1: Restore DATA ONLY (no indexes) to avoid long-running index builds during import
echo "▶️  Restoring data (no indexes): ${restore_tuning[*]}"
restore_started=$(date +%s)
mongorestore \
  --host "${MONGO_HOST}" \
  --port "${MONGO_PORT}" \
  --drop \
  --db "${MONGO_DB_NAME}" \
  --noIndexRestore \
  "${restore_tuning[@]}" \
  "mongo_dump_pkg/sefaria"

echo "⏱️  mongorestore: $(( $(date +%s) - restore_started ))s"
echo "✅ Data restore completed."

echo ""
# No released mongodb-database-tools carries a `--metadataOnly` flag — 100.9.4,
# the version this image pins, included — so this probe has been false on every
# run and the branches behind it have never executed.  It stays because it is
# the only thing that would notice the flag arriving, but it is an ℹ️ and not a
# ⚠️: the indexes come from ensure_indices() (create_critical_indexes.py, below)
# either way, and a warning that fires unconditionally only trains people to
# skip warnings.
MONGORESTORE_HELP=$(mongorestore --help 2>&1 || true)
if echo "$MONGORESTORE_HELP" | grep -q -- "--metadataOnly"; then
  HAS_METADATA_ONLY=1
  echo "✅ mongorestore supports --metadataOnly"
else
  HAS_METADATA_ONLY=0
  echo "ℹ️  mongorestore has no --metadataOnly flag (expected); indexes come from ensure_indices()."
fi

# Phase 2: Optionally restore metadata (indexes) with exclusions to avoid timeouts on heavy collections
case "${RESTORE_INDEXES_MODE}" in
  all)
    if [ "$HAS_METADATA_ONLY" -eq 1 ]; then
      echo "▶️  Restoring metadata (indexes) for all collections..."
      mongorestore \
        --host "${MONGO_HOST}" \
        --port "${MONGO_PORT}" \
        --db "${MONGO_DB_NAME}" \
        --metadataOnly \
        "mongo_dump_pkg/sefaria"
      echo "✅ Index metadata restored for all collections."
    else
      echo "ℹ️  No metadata restore (see above); ensure_indices() will build the indexes."
      echo "    To build them from the dump's own metadata.json instead, set ENABLE_INDEXES_FROM_METADATA=true"
    fi
    ;;
  skip_links)
    if [ "$HAS_METADATA_ONLY" -eq 1 ]; then
      echo "▶️  Restoring metadata (indexes) for all collections EXCEPT '${MONGO_DB_NAME}.links'..."
      mongorestore \
        --host "${MONGO_HOST}" \
        --port "${MONGO_PORT}" \
        --db "${MONGO_DB_NAME}" \
        --metadataOnly \
        --nsExclude "${MONGO_DB_NAME}.links" \
        "mongo_dump_pkg/sefaria"
      echo "✅ Index metadata restored (links collection skipped)."
    else
      echo "ℹ️  No metadata restore (see above); ensure_indices() will build the indexes."
      echo "    To build them from the dump's own metadata.json (excluding links) instead, set ENABLE_INDEXES_FROM_METADATA=true"
    fi
    ;;
  none)
    echo "⏭️  Skipping index restoration as requested (RESTORE_INDEXES_MODE=none)."
    ;;
  *)
    echo "⚠️  Unknown RESTORE_INDEXES_MODE='${RESTORE_INDEXES_MODE}'. Use one of: all | skip_links | none" >&2
    exit 2
    ;;
esac

# Optional fallback: create indexes by reading metadata.json files when --metadataOnly is unavailable
if [ "${ENABLE_INDEXES_FROM_METADATA:-false}" = "true" ] && [ "$HAS_METADATA_ONLY" -eq 0 ] && [ "${RESTORE_INDEXES_MODE}" != "none" ]; then
  echo "🧩 ENABLE_INDEXES_FROM_METADATA=true — attempting to apply indexes from dump metadata.json"
  python ./apply_indexes_from_dump.py || echo "⚠️  apply_indexes_from_dump.py encountered errors; continuing without blocking the pipeline."
fi

# Nothing below reads the dump again.  Freeing its ~12.5 GB now (instead of
# after the index build) lowers the peak disk use while mongod spills index
# build sort runs to its own volume.
if [ "${KEEP_MONGO_DUMP:-false}" != "true" ]; then
  rm -rf mongo_dump_pkg
fi

# Create the indexes the export queries rely on. mongorestore --metadataOnly
# does not always reapply the dump's secondary indexes (and the dump may not
# even ship them), which forces COLLSCAN on every texts.find({title,language})
# and turns the export into a multi-hour job on small runners.
python ./create_critical_indexes.py

# Ensure 'history' collection exists (some exports expect it)
python ./ensure_history_collection.py

# Benchmark-only (issue #8, E04): record every query the exports run, so the
# collections and indexes they really use are known.  Turned on after the
# index build so none of its own commands are recorded; the report is written
# by `mongo_query_profile.py report` before the DB is dropped.
if [ "${SEFARIA_MONGO_PROFILE:-0}" = "1" ]; then
  python ./mongo_query_profile.py enable --state-out output/profile/mongo_profile_state.json
fi

echo "✅ Mongo restore complete."
