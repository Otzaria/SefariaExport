#!/usr/bin/env bash
set -euo pipefail

# Download, verify and unpack Sefaria's nightly Mongo dump into
# mongo_dump_pkg/sefaria (the path 12_restore_db_from_dump.sh restores from).
#
# Issue #8, E01 + E07:
# * The object is pinned to ONE GCS generation before aria2c's 16 parallel
#   ranges start (dump_provenance.py), so a nightly replacement mid-download
#   fails the pinned requests (GCS 403) instead of mixing two dumps.  A failed
#   pinned download re-resolves the current generation and starts over, at
#   most DUMP_DOWNLOAD_ATTEMPTS times; SEFARIA_DUMP_GENERATION (benchmark legs)
#   forbids re-resolving: those bytes or nothing.
# * Size + md5 from x-goog-hash are checked and a sha256 is recorded in
#   output/provenance/dump.json, outside exports/ (which is hashed into the
#   release manifest).  The hashing runs while tar extracts, so it costs no
#   wall time; the extraction is only accepted once both have succeeded.
# * No full copy.  Run 47136540548 spent ~154 s between "Download complete" and
#   the next step on `tar -xzf` + `cp -a` of the ~12.5 GB sefaria dir + `rm -rf`
#   of the source.  The dir is now moved (a rename on the same filesystem).
# * pigz decompresses when the image has it (faster than gzip on the same
#   stream; this repo has not measured it on the runner), gzip otherwise.  Both
#   check the gzip trailer CRC, and pipefail turns a corrupt stream into a
#   failure.
# * Any failure removes the archive and every partial tree (trap below).

DUMP_URL=${SEFARIA_DUMP_URL:-https://storage.googleapis.com/sefaria-mongo-backup/dump_small.tar.gz}
PROVENANCE=${DUMP_PROVENANCE_PATH:-${PROVENANCE_DIR:-output/provenance}/dump.json}
ATTEMPTS=${DUMP_DOWNLOAD_ATTEMPTS:-3}
ARCHIVE=dump_small.tar.gz
STATE=dump_small.state.json
EXTRACT_DIR=mongo_dump
TARGET=mongo_dump_pkg
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

HASH_PID=""
cleanup() {
  local status=$?
  if [ -n "$HASH_PID" ]; then kill "$HASH_PID" 2>/dev/null || true; fi
  rm -f "$ARCHIVE" "$ARCHIVE.aria2" "$STATE"
  rm -rf "$EXTRACT_DIR"
  if [ "$status" -ne 0 ]; then
    rm -rf "$TARGET"
    echo "❌ Dump preparation failed (exit $status); partial files removed." >&2
  fi
}
trap cleanup EXIT

rm -rf "$EXTRACT_DIR" "$TARGET" "$ARCHIVE" "$ARCHIVE.aria2"

elapsed() { echo $(( $(date +%s) - $1 )); }

# --- download one pinned generation ----------------------------------------
attempt=1
while :; do
  started=$(date +%s)
  if download_url="$(python3 "$SCRIPT_DIR/dump_provenance.py" resolve --url "$DUMP_URL" --state "$STATE")"; then
    if [ "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pinned"])' "$STATE")" = "True" ]; then
      connections=16
    else
      # No generation to pin: one connection is one GET, which GCS serves from
      # a single generation; slower, never mixed.
      echo "⚠️  GCS returned no x-goog-generation; downloading over a single connection."
      connections=1
    fi
    if aria2c --file-allocation=none --allow-overwrite=true --auto-file-renaming=false \
         -x "$connections" -s "$connections" -k 1M -o "$ARCHIVE" "$download_url"; then
      download_seconds=$(elapsed "$started")
      echo "⏱️  dump download: ${download_seconds}s (attempt $attempt, ${connections} connection(s))"
      break
    fi
  fi
  rm -f "$ARCHIVE" "$ARCHIVE.aria2"
  if [ -n "${SEFARIA_DUMP_GENERATION:-}" ] || [ "$attempt" -ge "$ATTEMPTS" ]; then
    echo "❌ dump download failed (attempt $attempt of $ATTEMPTS)" >&2
    exit 1
  fi
  echo "↩️  dump download failed (attempt $attempt); re-resolving the current generation..."
  sleep $((attempt * ${DUMP_RETRY_BASE_SECONDS:-5}))
  attempt=$((attempt + 1))
done

# --- verify (background) while extracting (foreground) ---------------------
python3 "$SCRIPT_DIR/dump_provenance.py" verify --state "$STATE" --file "$ARCHIVE" \
  --out "$PROVENANCE" --download-seconds "$download_seconds" &
HASH_PID=$!

if command -v pigz >/dev/null 2>&1; then decompress=(pigz -d -c); else decompress=(gzip -d -c); fi
started=$(date +%s)
mkdir -p "$EXTRACT_DIR"
"${decompress[@]}" "$ARCHIVE" | tar -xf - -C "$EXTRACT_DIR"
echo "⏱️  dump extract: $(elapsed "$started")s (${decompress[0]})"

started=$(date +%s)
wait "$HASH_PID"
HASH_PID=""
echo "⏱️  dump verify wait after extract: $(elapsed "$started")s"
rm -f "$ARCHIVE"

# --- move (not copy) the sefaria dir into place ----------------------------
if [ -d "$EXTRACT_DIR/dump/sefaria" ]; then
  source_dir="$EXTRACT_DIR/dump/sefaria"
elif [ -d "$EXTRACT_DIR/sefaria" ]; then
  source_dir="$EXTRACT_DIR/sefaria"
else
  echo "❌ 'sefaria' folder not found in dump"; exit 1
fi
mkdir -p "$TARGET"
mv "$source_dir" "$TARGET/sefaria"
rm -rf "$EXTRACT_DIR"
find "$TARGET" -maxdepth 2 -type d -print
