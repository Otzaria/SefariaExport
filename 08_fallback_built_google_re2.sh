#!/usr/bin/env bash
set -euo pipefail

# Usage: 08_fallback_built_google_re2.sh [DIR]   (same DIR as step 07)
cd "${1:-Sefaria-Project}"
echo "Primary install failed — trying built-google-re2 fallback..."
grep -viE '^\s*google-re2' requirements.txt > req-no-re2.txt || true
pip install -r req-no-re2.txt
pip install built-google-re2
