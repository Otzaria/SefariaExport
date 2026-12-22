#!/bin/bash
set -e

# Runs from the image's WORKDIR (/app); every path below is relative to it, so
# the same script can be exercised against stub steps in a temp directory.
APP_DIR="$PWD"

echo "=== Sefaria Export Pipeline ==="
echo "MongoDB: $MONGO_HOST:$MONGO_PORT"
echo "Database: $MONGO_DB_NAME"
echo ""

# --- Performance accounting (issue #8, E02) ---------------------------------
# Every numbered step runs under `perf_report.py step`, which records wall time,
# user/sys CPU and peak RSS of the step's whole process tree, bytes read and
# written, and the container cgroup's CPU/IO deltas; a background sampler
# records disk, memory and CPU every PERF_SAMPLE_INTERVAL seconds for the
# peaks.  The report goes to output/performance/ — the bind mount the workflow
# collects — and never under exports/, which is hashed into manifest.txt.  The
# EXIT trap writes it on success and on failure alike.
export PERF_DIR="${PERF_DIR:-$APP_DIR/output/performance}"
export PROVENANCE_DIR="${PROVENANCE_DIR:-$APP_DIR/output/provenance}"
PERF_PY="$APP_DIR/perf_report.py"
mkdir -p "$PERF_DIR" "$PROVENANCE_DIR"
# A reused workspace can hold the previous run's files; this run's report must
# describe this run only.
rm -f "$PERF_DIR/steps.jsonl" "$PERF_DIR/marks.jsonl" "$PERF_DIR/samples.jsonl" \
      "$PERF_DIR/performance_report.json" "$PROVENANCE_DIR/environment.json"

python3 "$PERF_PY" sample \
  --path "$APP_DIR" \
  --path "${SEFARIA_EXPORT_PATH:-$APP_DIR/exports}" \
  --path "$APP_DIR/output" &
SAMPLER_PID=$!

finish() {
  local status=$?
  set +e
  if [ -n "${ARCHIVE_PID:-}" ]; then
    kill -TERM "$ARCHIVE_PID" 2>/dev/null
    wait "$ARCHIVE_PID" 2>/dev/null
  fi
  # Provenance is normally recorded right after the environment is complete;
  # a run that died earlier still gets whatever can be probed.
  if [ ! -s "$PROVENANCE_DIR/environment.json" ]; then
    python3 "$APP_DIR/record_environment.py" || echo "⚠️  environment not recorded"
  fi
  kill -TERM "$SAMPLER_PID" 2>/dev/null
  wait "$SAMPLER_PID" 2>/dev/null
  python3 "$PERF_PY" finalize --exit-status "$status"
  exit "$status"
}
trap finish EXIT

# run_step NAME CMD...: run one pipeline step under the accounting wrapper.
# The wrapper exits with the step's own status, so `set -e`, `|| true` and
# `||` fallbacks below behave exactly as they did on the bare scripts.
run_step() {
  local name="$1"
  shift
  PERF_OUTER_T0="${EPOCHREALTIME:-}" python3 "$PERF_PY" step --name "$name" -- "$@"
}

# Wait for MongoDB
echo "Waiting for MongoDB..."
run_step 11_wait_for_mongodb ./11_wait_for_mongodb.sh

# Handle timestamp: use env if provided, otherwise compute
if [ -z "${TS_STAMP:-}" ]; then
  run_step 01_compute_timestamp ./01_compute_timestamp.sh
  export TS_STAMP="$(cat ts.txt)"
else
  export TS_STAMP
fi
echo "Using timestamp: $TS_STAMP"

# Run the export pipeline
echo "Starting export pipeline..."

run_step 04_download_small_dump ./04_download_small_dump.sh
run_step 05_clone_sefaria_project ./05_clone_sefaria_project.sh
run_step 06_install_build_deps ./06_install_build_deps.sh || true
run_step 07_pip_install_requirements ./07_pip_install_requirements.sh || \
  run_step 08_fallback_built_google_re2 ./08_fallback_built_google_re2.sh
run_step 09_create_exports_dir ./09_create_exports_dir.sh
run_step 10_create_local_settings ./10_create_local_settings.sh
# E01: exporter/upstream commits, image, mongod, tools, pip freeze and policy
# knobs, as a sidecar in output/provenance/.  Best effort by design: a probe
# that fails is recorded as an error inside the file, never as a failed export.
run_step 10a_record_environment python3 ./record_environment.py || \
  echo "⚠️  environment not recorded (non-fatal)"
run_step 12_restore_db_from_dump ./12_restore_db_from_dump.sh
run_step 13_check_export_module ./13_check_export_module.sh
# json/ is final before the links export, which keeps one core busy for more
# than four minutes: the archive is started then, on the cores left idle, and
# gets the rest of the tree once 16a is done.
export TEXTS_FINAL="$APP_DIR/texts.final" EXPORT_FINAL="$APP_DIR/export.final"
rm -f "$TEXTS_FINAL" "$EXPORT_FINAL"
python3 ./archive_overlap.py supervise "$TEXTS_FINAL" \
  python3 "$PERF_PY" step --name 17_build_combined_archive -- ./17_build_combined_archive.sh &
ARCHIVE_PID=$!
run_step 14_run_exports ./14_run_exports.sh
# The default index set leaves the collections the export never reads without
# indexes (create_critical_indexes.py); prove the export still never queried
# them before anything is hashed or packed.  Fatal by design.
run_step 14a_verify_unread_collections python3 ./verify_unread_collections.py
run_step 15_verify_exports ./15_verify_exports.sh
run_step 15a_generate_manifest ./15a_generate_manifest.sh
# Opt-in query profile (benchmark only): 12 enabled the profiler after the
# index build; the report must be read before step 16 drops the database.
# Never fatal - it measures the export, it is not part of it.
if [ "${SEFARIA_MONGO_PROFILE:-0}" = "1" ]; then
  run_step 15b_mongo_query_profile python3 ./mongo_query_profile.py report \
    --out output/profile/mongo_profile.json \
    --index-set-out output/profile/export_index_set.json \
    || echo "⚠️  mongo query profile report failed (non-fatal)"
fi
run_step 16_drop_db ./16_drop_db.sh
run_step 16a_fetch_textimages ./16a_fetch_textimages.sh
touch "$TEXTS_FINAL" "$EXPORT_FINAL"
wait "$ARCHIVE_PID"
ARCHIVE_PID=""
run_step 18_split_archive ./18_split_archive.sh

# Move archives to output directory (mapped as volume)
mkdir -p "$APP_DIR/output"
mv "$APP_DIR"/sefaria-exports-*.tar.zst* "$APP_DIR/output/" 2>/dev/null || true

echo ""
echo "=== Export complete! ==="
echo "Archives available in $APP_DIR/output"
ls -lah "$APP_DIR/output/"
