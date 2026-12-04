#!/usr/bin/env bash
set -euo pipefail

# Resolve the Sefaria-Project commit a run will export with, ONCE, on the host,
# before the image is built — and put that commit's requirements.txt into the
# build context so the Dockerfile can install it in a cached layer (E08).
#
# Usage: resolve_sefaria_project_ref.sh [REF]
#   REF: a full 40-hex commit, or empty for the upstream default branch HEAD
#        (what `git clone --depth 1` checked out before this existed).
#
# Writes, relative to this script:
#   build/sefaria-requirements/requirements.txt   (byte-exact blob at that commit)
#   build/sefaria-ref/SEFARIA_PROJECT_REF         (the commit SHA)
# Both directories are tracked only through their .gitignore, so the
# Dockerfile's COPY always has something to copy and a build without this step
# simply bakes nothing (step 07 then installs at runtime, as it always did).
#
# The two land in different directories on purpose: the SHA changes on almost
# every upstream push, requirements.txt far less often (20 commits on 15
# distinct days between 2026-02-09 and 2026-11-30, i.e. roughly one weekly in
# three sees a change), and the pip layer must be keyed on the requirements
# bytes alone.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_URL="${SEFARIA_PROJECT_URL:-https://github.com/Sefaria/Sefaria-Project.git}"
RAW_BASE="${SEFARIA_PROJECT_RAW_BASE:-https://raw.githubusercontent.com/Sefaria/Sefaria-Project}"
REQ_DIR="$ROOT/build/sefaria-requirements"
REF_DIR="$ROOT/build/sefaria-ref"
want="${1:-${SEFARIA_PROJECT_REF:-}}"

retry() {
  local attempt status
  for attempt in 1 2 3; do
    "$@" && return 0
    status=$?
    echo "retry $attempt/3 failed (exit $status): $*" >&2
    [ "$attempt" -lt 3 ] || return "$status"
    sleep $((attempt * 5))
  done
}

if [[ "$want" =~ ^[0-9a-f]{40}$ ]]; then
  sha="$want"
elif [ -z "$want" ]; then
  listing="$(retry git ls-remote "$REPO_URL" HEAD)"
  sha="$(printf '%s\n' "$listing" | awk '$2 == "HEAD" { print $1; exit }')"
else
  echo "❌ REF must be a full 40-hex commit SHA or empty (default branch HEAD), got: $want" >&2
  exit 2
fi
if ! [[ "$sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "❌ could not resolve a commit for $REPO_URL ${want:-HEAD}" >&2
  exit 1
fi

mkdir -p "$REQ_DIR" "$REF_DIR"
tmp="$REQ_DIR/requirements.txt.tmp"
rm -f "$tmp"
# Raw blob bytes at an immutable commit URL: exactly what `git checkout` of
# that commit puts on disk for a file without eol attributes — and step 07
# compares the two byte for byte anyway, so any difference only costs the
# cache, never correctness.
retry curl -fsSL --max-time 60 -o "$tmp" "$RAW_BASE/$sha/requirements.txt"
if [ ! -s "$tmp" ]; then
  echo "❌ requirements.txt at $sha is empty" >&2
  exit 1
fi
mv "$tmp" "$REQ_DIR/requirements.txt"
printf '%s\n' "$sha" > "$REF_DIR/SEFARIA_PROJECT_REF"

req_sha="$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$REQ_DIR/requirements.txt")"
echo "Sefaria-Project ${want:-HEAD} → $sha (requirements.txt sha256 $req_sha)"
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  echo "ref=$sha" >> "$GITHUB_OUTPUT"
  echo "requirements_sha256=$req_sha" >> "$GITHUB_OUTPUT"
fi
