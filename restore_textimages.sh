#!/usr/bin/env bash
# restore_textimages.sh <previous release tag>: take the images out of the previous export's
# archive into textimages-cache/, where 16a_fetch_textimages.py looks before it downloads.
# release.yml runs this in the background: the images are needed ~15 minutes later, and 16a
# checks every file against the bucket's own MD5, so a missing or partial copy only means a
# download.
set -euo pipefail
export LC_ALL=C
mkdir -p textimages-cache
archive=$(mktemp -d)
trap 'rm -rf "$archive"' EXIT
gh release download "$1" --repo "$GITHUB_REPOSITORY" --pattern 'sefaria-exports-*.tar.zst*' --dir "$archive"
cat "$archive"/sefaria-exports-* | zstd -dcq | tar -xf - -C textimages-cache --strip-components=2 ./textimages
echo "restored $(find textimages-cache -name '*.url' | wc -l) image(s) from $1"
