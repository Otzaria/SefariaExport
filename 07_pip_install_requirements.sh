#!/usr/bin/env bash
set -euo pipefail

# Install Sefaria-Project's requirements.txt into the active interpreter.
#
# Usage: 07_pip_install_requirements.sh [DIR]   (DIR holds requirements.txt;
#        default Sefaria-Project, the runtime checkout)
#
# The image can already carry them.  release.yml resolves the upstream commit
# once, fetches that commit's requirements.txt into the build context, and the
# Dockerfile runs this same script on it in a layer keyed on the file's bytes,
# then keeps a copy of those bytes in the venv ($BAKED below).  In run
# 47136540548 this step was ~75 s of every weekly (PyPI downloads, three
# `git clone`s of git+https requirements, wheel builds) — work BuildKit could
# not cache because it ran in the entrypoint.
#
# At runtime the copy is the proof: only when the checked-out requirements.txt
# is byte-identical to the one the venv was built from is pip skipped.  Any
# difference — a local `docker compose up` that tracked a newer upstream, an
# image built without the resolve step — and the baked venv is *recreated
# empty* first, so the result is exactly what a cold run produces (a fresh venv
# plus `pip install`), never a mixture of two dependency sets.
REQ_DIR="${1:-Sefaria-Project}"
REQ_FILE="$REQ_DIR/requirements.txt"
BAKED="${VIRTUAL_ENV:+$VIRTUAL_ENV/.sefaria-requirements.txt}"

if [ ! -f "$REQ_FILE" ]; then
  echo "❌ $REQ_FILE not found" >&2
  exit 1
fi

if [ -n "$BAKED" ] && [ -f "$BAKED" ]; then
  if cmp -s "$BAKED" "$REQ_FILE"; then
    echo "✅ $REQ_FILE is byte-identical to the requirements baked into $VIRTUAL_ENV; skipping pip."
    exit 0
  fi
  # The marker is written only by the Dockerfile's bake step, so this branch
  # can only ever clear the image's own venv — never a developer's.
  base_python="$(sed -n 's/^executable *= *//p' "$VIRTUAL_ENV/pyvenv.cfg" | head -n 1)"
  if [ -z "$base_python" ] || [ ! -x "$base_python" ]; then
    echo "❌ cannot find the base interpreter of $VIRTUAL_ENV to recreate it" >&2
    exit 1
  fi
  echo "♻️  $REQ_FILE differs from the requirements baked into $VIRTUAL_ENV;"
  echo "    recreating the venv empty and installing from scratch (cold path)."
  "$base_python" -m venv --clear "$VIRTUAL_ENV"
fi

cd "$REQ_DIR"
# `python`/`pip` are the image's /opt/venv ones: 24.04 refuses installs into the
# system interpreter (PEP 668), so the venv — not --break-system-packages — is
# what keeps every install here working.
python -m pip install --upgrade pip setuptools wheel
# Let pip resolve google-re2 to whatever wheel matches the interpreter (the
# old `google-re2==1.0` pin breaks the install on Python 3.12).
pip install -r requirements.txt
