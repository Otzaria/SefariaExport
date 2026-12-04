#!/usr/bin/env bash
set -euo pipefail

# Build tools for the pip step's source builds (google-re2 and friends).
# The Docker image already installs every one of them in its apt layer, yet
# this used to run `apt-get update` + `install` on every weekly anyway: ~4 s
# of index downloads in run 47136540548 to change nothing, and one more
# network dependency in the run.  Ask dpkg first and touch apt only for what is
# genuinely missing — which keeps a bare local Ubuntu run working as before.
PACKAGES=(libre2-dev pybind11-dev build-essential cmake ninja-build)

if ! command -v apt-get >/dev/null 2>&1; then
  echo "ℹ️  apt-get not available; skipping build dependency installation."
  exit 0
fi

missing=()
for package in "${PACKAGES[@]}"; do
  status="$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true)"
  if [ "$status" != "installed" ]; then
    missing+=("$package")
  fi
done

if [ "${#missing[@]}" -eq 0 ]; then
  echo "✅ Build dependencies already installed (${PACKAGES[*]}); skipping apt-get."
  exit 0
fi

echo "📦 Installing missing build dependencies: ${missing[*]}"
SUDO=()
if [ "$(id -u)" -ne 0 ]; then
  SUDO=(sudo)
fi
"${SUDO[@]}" apt-get -o Acquire::Retries=3 update -y
"${SUDO[@]}" apt-get -o Acquire::Retries=3 install -y "${missing[@]}"
