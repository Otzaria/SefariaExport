#!/usr/bin/env bash
set -euo pipefail

cd "${GITHUB_WORKSPACE:-$PWD}"
COMBINED="sefaria-exports-${TS_STAMP}.tar.zst"

# Size helpers.  In CI this script runs inside the ubuntu:24.04 image, where
# GNU coreutils are guaranteed — but README documents a local run on macOS too,
# and there `stat -c%s`, `du -sb` and `numfmt` do not exist.  Each helper probes
# the GNU form once, up front, and keeps it whenever it works, so on Linux the
# printed strings, the numbers behind them and the abort-on-failure behaviour
# under `set -euo pipefail` are byte-for-byte what they were.
#
# Probing beats simply letting the GNU form fail and catching it: a `du -sb`
# that dies half way through (an unreadable subdirectory) still prints a partial
# total, and must keep aborting the run rather than silently sliding into a
# second, differently-measured number.
#
# The repo has no shared shell library — no script sources another, and README
# invokes every numbered step standalone — so 18_split_archive.sh carries its
# own copy of the two helpers it uses instead of sourcing these.
if stat -c%s . >/dev/null 2>&1; then
  STAT_SIZE_FLAG='-c%s'   # GNU coreutils
elif stat -f%z . >/dev/null 2>&1; then
  STAT_SIZE_FLAG='-f%z'   # BSD / macOS
else
  echo "❌ stat cannot report a file size: neither GNU 'stat -c%s' nor BSD 'stat -f%z' works" >&2
  exit 1
fi

file_size_bytes() {
  stat "${STAT_SIZE_FLAG}" "$1"
}

# `du -sb` is the apparent size in bytes; GNU du contributes 0 for a directory,
# so summing the regular files gives the identical total for a tree of plain
# files — measured on a 4-file fixture, 2831211 both ways.  The two only part
# company on hardlinks (du counts the inode once, the sum counts every link) and
# symlinks (du counts the link's own size, `-type f` skips it); the exporter
# writes neither, and this number feeds a log line and the RATIO, never an
# artifact.  /dev/null is already a hard requirement of this script (the find
# below redirects to it), so probing against it adds no new dependency and —
# unlike probing against exports/ — costs no directory walk.
if du -sb /dev/null >/dev/null 2>&1; then
  dir_size_bytes() {
    du -sb "$1" | cut -f1
  }
else
  dir_size_bytes() {
    find "$1" -type f -exec stat "${STAT_SIZE_FLAG}" {} + |
      awk '{ total += $1 } END { printf "%d\n", total }'
  }
fi

# numfmt is GNU-only.  The awk branch reproduces `--to=iec-i --suffix=B` exactly
# rather than approximating it: scale by 1024, round away from zero, one decimal
# below 10 and none at or above it, and promote a unit when that final rounded
# value reaches 1024 — 1047553 B is "1.0MiB", not "1024KiB", while exactly
# 1047552 B is "1023KiB".  Verified against numfmt on 10,119 values — every unit
# boundary plus 10k random ones — with zero mismatches below 2^53, where awk's
# doubles stop being exact on integers; the archive is ~2 GiB.  The probe runs
# numfmt instead of asking `command -v`, so a numfmt that exists but cannot do
# `--to=iec-i` also lands on the fallback.
if numfmt --to=iec-i --suffix=B 1 >/dev/null 2>&1; then
  human_size() {
    numfmt --to=iec-i --suffix=B "$1"
  }
else
  human_size() {
    awk -v bytes="$1" '
      function ceil(x) { return (x == int(x)) ? x : int(x) + 1 }
      function iec(v) { return (ceil(v * 10) / 10 < 10) ? ceil(v * 10) / 10 : ceil(v) }
      BEGIN {
        split("B KiB MiB GiB TiB PiB EiB", unit, " ")
        i = 1
        while (bytes >= 1024 && i < 7) { bytes /= 1024; i++ }
        if (i == 1) { printf "%d%s\n", bytes, unit[i]; exit }
        rounded = iec(bytes)
        if (rounded >= 1024 && i < 7) { bytes /= 1024; i++; rounded = iec(bytes) }
        if (rounded < 10) { printf "%.1f%s\n", rounded, unit[i] }
        else { printf "%d%s\n", rounded, unit[i] }
      }'
  }
fi

# The late trees are still being replaced during an overlapping export. Do
# not walk them even for diagnostics until EXPORT_FINAL exists.
OVERLAP_HELPER="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/archive_overlap.py"
if [ -n "${EXPORT_FINAL:-}" ]; then
  EARLY_SUMMARY="$(python3 "$OVERLAP_HELPER" summary)"
  read -r PACKED_FIRST FILE_COUNT EXPORT_BYTES <<< "$EARLY_SUMMARY"
else
  PACKED_FIRST=""
  FILE_COUNT=$(find exports -type f 2>/dev/null | wc -l)
fi
echo "📊 Found ${FILE_COUNT} files in exports/"

if [ "${FILE_COUNT}" -eq 0 ]; then
  echo "❌ No files found in exports directory!"
  exit 1
fi

# How many zstd workers to start.
#
# `-T0` does NOT mean "use every CPU": it resolves to the number of PHYSICAL
# cores (zstd's UTIL_countPhysicalCores(), which de-duplicates /proc/cpuinfo by
# "core id"), not the logical CPUs the scheduler will actually hand us.  On a
# 4-vCPU GitHub runner that is 2 workers — run 33987734987 logged
# "Note: 2 physical core(s) detected" and then spent 20m13s here, 41% of the
# whole job.  `nproc` reports all 4.  Copied from LinkerToOtzaria's
# ci/zstd_mt.sh so both halves of the pipeline share one policy.
#
# Byte-neutral: zstd's frame output depends on the compression level, the job
# size and the overlap size — NOT on how many workers chew through the jobs.
# Verified on a 202 MiB tar: -T1/-T2/-T4 give an identical sha256, with both
# the old and the new flag set.
zstd_workers() {
  local n
  n="$(nproc 2>/dev/null || echo 0)"
  case "$n" in
    ''|*[!0-9]*) n=0 ;;
  esac
  # Bound worst-case resident set: each worker holds roughly one job buffer plus
  # one match-finder context.  0 falls back to zstd's own detection (i.e. -T0).
  if [ "$n" -gt 32 ]; then
    n=32
  fi
  printf '%s\n' "$n"
}
WORKERS="$(zstd_workers)"
if [ "${WORKERS}" -eq 0 ]; then
  WORKERS_LABEL="auto (-T0)"
else
  WORKERS_LABEL="${WORKERS}"
fi

# Archive all the contents of the exports directory.
#
# Level: -16, chosen on the real corpus (issue #8, E03).  Measured on the
# 2026-12-03 export (16,568 files, 5,124,761,600-byte tar) on an Apple M4 with
# zstd 1.5.7, -T4, every candidate fed the identical deterministic tar stream
# (see the tar section below).  The Mac was shared with other heavy jobs, so
# wall seconds there are noise.  Cost relative to -19 is given as a range:
# instructions retired (`/usr/bin/time -l`; load cannot change it) at one end,
# CPU seconds / cycles at the other; the runner projection scales the 761 s
# that -19 took in run 47136540548 (4 vCPU) by it:
#
#   level  bytes (1.5.7)  vs -19   cost vs -19  runner projection
#   -19    989,003,787    -        1            761 s
#   -18    1,004,888,437  +1.61%   0.68-0.76    ~515-575 s
#   -16    1,031,979,641  +4.35%   0.38-0.50    ~285-380 s
#   -13    1,101,878,975  +11.41%  0.13-0.18    ~95-140 s
#   -10    1,132,080,059  +14.47%  0.04-0.09    ~30-65 s, plus a serial floor
#                                               (tar + long-distance matching)
#                                               this Mac could not isolate
#   -3     1,254,655,825  +26.86%  0.01         I/O-bound
#
# Absolute bytes depend on the zstd release: the runner's 1.5.5 wrote
# 1,003,596,125 bytes for the old stream at -19, the Mac's 1.5.7 writes
# 990,828,023 for the very same tar (-1.27%), so compare ratios, not sizes.
# Sorting the stream (below) is worth -0.18% at -19 and -0.15% at -10/-12.
#
# Why -16 (the maintainer's decision on the PR for issue #8): on the runner it
# took 357-425 s where -18 took 532-721 s and master's -19 701-1,078 s, i.e.
# ~7 minutes off the job's biggest step per cycle, for +2.8% bytes against
# master's 1.5.5 at -19 (~27 MB more per release; ~4.4 s across the upload, the
# two GitHub-hosted downloads (read-back, sync-manual-links) and the
# self-hosted SeforimLibrary download at an assumed 100 Mbit/s).  Every byte is
# downloaded every cycle and kept forever on an immutable release, so the
# level stays an env knob: SEFARIA_ZSTD_LEVEL=18 gives +0.13% bytes vs master
# for ~3-4 minutes more, -10 another ~4 minutes less for +143 MB.
#
# Where -19 spends its time: links/*.csv are 15% of the input and 3% of the
# output but 31% of the instructions (763 MB -> 33.8 MB for 3.61e12 instructions
# at -19, 40.0 MB for 0.79e12 at -16, 43.7 MB for 0.09e12 at -10);
# textimages/ (PNG/JPEG, 463 MB) shrink by 1.2% at -19 for 2.5% of the
# instructions.  One stream gets one level, and storing them differently would
# change the archive's frame layout, a consumer contract — so it stays one stream.
# Decompression is level-blind: 3.2-3.5e10 instructions (a few seconds,
# single-threaded, for the whole 4.8 GiB) at every level from -19 down to -10.
#
# --long=27: a 128 MiB window finds the repetition between books; without it -19
# costs +5.6% bytes (measured on a 512 MiB slice of the same tar).
# -B16M --zstd=ovlog=6 shrinks the compression jobs — zstd's default here is
# 64 MiB jobs at full overlap (ovlog=9), so every worker re-chews a whole job's
# worth of context.  Measured at -19/-T4 on two synthetic export corpora
# (105 MiB and 202 MiB): 1.4-1.8× faster for +0.8-1.6% bytes; on the real
# 512 MiB slice -B32M saves only 0.4% and -B8M costs 0.7%.  Pinning the
# geometry also stops the bytes drifting between zstd releases instead of
# inheriting a default that moves under us.
# --no-progress replaces -v: zstd still prints its one-line summary, without the
# 4,009 progress lines that -v emitted (13% of the entire job log).
#
# Every knob can be overridden from the environment so the benchmark workflow
# can A/B a setting on the real runner without editing this file; an empty
# value means "the default".  Each one is validated before any work starts:
#   SEFARIA_ZSTD_LEVEL  1..19                      (default 16)
#   SEFARIA_ZSTD_LONG   0 (no --long) or 10..27   (default 27)
#   SEFARIA_ZSTD_JOB    -B job size, e.g. 16M      (default 16M)
#   SEFARIA_ZSTD_OVLOG  0..9                      (default 6)
# The window is capped at 27 because that is the largest window a zstd decoder
# accepts WITHOUT being told otherwise (ZSTD_WINDOWLOG_LIMIT_DEFAULT = 27), and
# no consumer of this asset tells it otherwise: otzaria-library's
# sync-manual-links.yml runs `tar --zstd -xf`, SeforimLibrary's
# manual-generate-release.yml and delta-real-diff-test.yml run
# `tar --use-compress-program=unzstd -xf`, and SeforimLibrary's
# SefariaExportFetcher reads it through zstd-jni's ZstdInputStream — none passes
# --long or --memory.  --long=28 would make every one of them fail with "Frame
# requires too much memory for decoding".  Levels 20-22 need --ultra; they are
# not offered because -19 is already the most expensive point measured above.
uint_in_range() {  # <value> <min> <max>
  case "$1" in
    ''|*[!0-9]*) return 1 ;;
  esac
  [ "${#1}" -le 3 ] && [ "$1" -ge "$2" ] && [ "$1" -le "$3" ]
}
ZSTD_LEVEL="${SEFARIA_ZSTD_LEVEL:-16}"
ZSTD_LONG="${SEFARIA_ZSTD_LONG:-27}"
ZSTD_JOB="${SEFARIA_ZSTD_JOB:-16M}"
ZSTD_OVLOG="${SEFARIA_ZSTD_OVLOG:-6}"
if ! uint_in_range "${ZSTD_LEVEL}" 1 19; then
  echo "❌ SEFARIA_ZSTD_LEVEL must be an integer 1..19, got '${ZSTD_LEVEL}'" >&2
  exit 1
fi
if [ "${ZSTD_LONG}" != "0" ] && ! uint_in_range "${ZSTD_LONG}" 10 27; then
  echo "❌ SEFARIA_ZSTD_LONG must be 0 or 10..27, got '${ZSTD_LONG}': consumers decode with zstd's default 2^27 window limit" >&2
  exit 1
fi
case "${ZSTD_JOB}" in
  [1-9]|[1-9][0-9]|[1-9][0-9][0-9]|[1-9]M|[1-9][0-9]M|[1-9][0-9][0-9]M) ;;
  *)
    echo "❌ SEFARIA_ZSTD_JOB must be a positive size like 16M, got '${ZSTD_JOB}'" >&2
    exit 1
    ;;
esac
if ! uint_in_range "${ZSTD_OVLOG}" 0 9; then
  echo "❌ SEFARIA_ZSTD_OVLOG must be an integer 0..9, got '${ZSTD_OVLOG}'" >&2
  exit 1
fi
ZSTD_FLAGS=("-${ZSTD_LEVEL}")
if [ "${ZSTD_LONG}" != "0" ]; then
  ZSTD_FLAGS+=("--long=${ZSTD_LONG}")
fi
ZSTD_FLAGS+=("-B${ZSTD_JOB}" "--zstd=ovlog=${ZSTD_OVLOG}")

# A deterministic tar stream (issue #8, E13).  A plain `tar -cf - -C exports .`
# records entries in readdir order (ext4 hash order on the runner, so it moves
# with the directory's history, not with its content) and stamps every entry
# with the export's own wall-clock mtime, so two exports of the same snapshot
# could never produce the same archive bytes.  GNU tar can pin all of it:
#   --sort=name       entries in byte order (strcmp; locale-independent), per directory
#   --format=gnu      the format ubuntu's GNU tar already writes by default (the
#                     2026-12-03 asset is 'ustar  ' + ././@LongLink headers), pinned
#                     rather than inherited
#   --mtime           one fixed instant for every entry: 2000-01-01T00:00:00Z, which
#                     is after 1980 in every timezone, so nothing that later zips
#                     extracted files can trip over a pre-DOS date
#   --owner/--group   root:0 — exactly what the containerised run writes today
#                     (all 24,027 members of the 2026-12-03 asset are root/root 0/0)
# Modes are deliberately NOT rewritten: they are already a function of the code
# (the image's umask gives 0644 files / 0755 directories, and 16a's
# write-to-temp-then-rename gives its 1,894 textimages/ files plus
# metadata/textimages_report.json 0600), and a --mode would change what
# consumers extract.  Names ("./json/…"), file bytes and modes extract
# identically to the old stream; only member order and the recorded mtime
# change.  Consumers only extract, and none reads member order or mtimes.
#
# BSD tar (macOS's /usr/bin/tar) has no --sort, so this probes `tar` and then
# Homebrew's `gtar` by *running* them with exactly these flags on a one-entry
# archive (--no-recursion: no tree walk).  On Linux the deterministic stream is
# mandatory — the release image is ubuntu with GNU tar 1.35 — so a tar that
# cannot do it stops the run instead of quietly shipping a non-reproducible
# archive.  Elsewhere (a documented local macOS run without gtar) the plain
# stream is still a perfectly valid archive, so it warns and carries on.
TAR_DETERMINISTIC_FLAGS=(
  --sort=name
  --format=gnu
  --mtime=@946684800
  --owner=root:0
  --group=root:0
)
TAR_BIN=""
for candidate in tar gtar; do
  if "${candidate}" "${TAR_DETERMINISTIC_FLAGS[@]}" --no-recursion -cf /dev/null -C exports . >/dev/null 2>&1; then
    TAR_BIN="${candidate}"
    break
  fi
done
if [ -n "${TAR_BIN}" ]; then
  TAR_CMD=("${TAR_BIN}" "${TAR_DETERMINISTIC_FLAGS[@]}")
  TAR_LABEL="deterministic ${TAR_BIN}"
elif [ "$(uname -s 2>/dev/null || true)" = "Linux" ]; then
  echo "❌ Neither 'tar' nor 'gtar' accepts ${TAR_DETERMINISTIC_FLAGS[*]} — GNU tar with these options is required on Linux for a reproducible archive" >&2
  exit 1
else
  echo "⚠️ No GNU tar (tar/gtar with --sort=name): building a valid but NON-deterministic archive (readdir order, real mtimes/owners)" >&2
  TAR_CMD=(tar)
  TAR_LABEL="plain tar"
fi

# Pack only the final prefix before the export barrier. NUL-delimited names
# preserve arbitrary filenames; the helper also notices tar failures while
# waiting. Its stat snapshot is portable to both Linux and macOS.
FIRST_LABEL=""
packed_first() {
  [ -z "${EXPORT_FINAL:-}" ] || python3 "$OVERLAP_HELPER" snapshot
}
pack() {
  if [ -n "${EXPORT_FINAL:-}" ]; then
    python3 "$OVERLAP_HELPER" stream "$EXPORT_FINAL" "${TAR_CMD[@]}" \
      -cf - -C exports --no-recursion . --recursion --null --verbatim-files-from -T - \
      --compressor zstd "${ZSTD_FLAGS[@]}" -T"${WORKERS}" --no-progress -f -o "${PARTIAL}"
  else
    "${TAR_CMD[@]}" -cf - -C exports . |
      zstd "${ZSTD_FLAGS[@]}" -T"${WORKERS}" --no-progress -f -o "${PARTIAL}"
  fi
}
if [ -n "${EXPORT_FINAL:-}" ]; then
  FIRST_LABEL=" json/ first."
fi
# Only promote a successfully validated archive. A failed export or compressor
# must leave neither a publishable archive nor a large partial file behind.
if [ -e "$COMBINED" ]; then
  echo "❌ Archive already exists: $COMBINED" >&2
  exit 1
fi
PARTIAL="$(mktemp ".${COMBINED}.XXXXXX")"
trap 'rm -f "$PARTIAL"' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
if [ -z "${EXPORT_FINAL:-}" ]; then
  EXPORT_BYTES=$(dir_size_bytes exports)
fi
echo "📦 Compressing ${FILE_COUNT} files ($(human_size "${EXPORT_BYTES}")) from exports/ at zstd ${ZSTD_FLAGS[*]}, ${WORKERS_LABEL} workers, ${TAR_LABEL}...${FIRST_LABEL}"
# bash's `time` keyword reports the pipeline's own wall and CPU (user+sys of
# tar and every zstd thread) — logged so a runner A/B can compare CPU, not only
# a wall time a noisy neighbour can skew.  Its report goes to the group's
# stderr, redirected to stdout so it lands in order with the lines around it;
# tar's and zstd's own stderr stay on stderr through fd 3.
TIMEFORMAT='⏱️ tar | zstd: wall %0Rs, CPU user %0Us sys %0Ss'
SECONDS=0
{
  time pack 2>&3
} 3>&2 2>&1
ELAPSED=${SECONDS}
if [ "${PACKED_FIRST}" != "$(packed_first)" ]; then
  echo "❌ exports/json changed while it was being packed" >&2
  exit 1
fi

mv "$PARTIAL" "$COMBINED"
EXPORT_BYTES=$(dir_size_bytes exports)
ARCHIVE_BYTES=$(file_size_bytes "${COMBINED}")
RATIO=$(awk -v a="${ARCHIVE_BYTES}" -v e="${EXPORT_BYTES}" 'BEGIN{printf "%.2f", (e > 0 ? a * 100 / e : 0)}')
echo "✅ Archive created: ${COMBINED} — $(human_size "${ARCHIVE_BYTES}") (${RATIO}% of exports/) in ${ELAPSED}s"
