#!/usr/bin/env bash
set -euo pipefail

# SEFARIA_PROJECT_REF pins the checkout to an exact commit/tag. Left empty the
# clone tracks the default branch, which is fine for text content but NOT for
# the link-visibility masks: those are computed by this checkout's own
# get_links() helpers, so the commit behind them has to be recorded.
#
# When the variable is empty, the ref baked into the image is used instead
# (release.yml resolves upstream HEAD once, before the build, and bakes both
# that SHA and its requirements.txt — see resolve_sefaria_project_ref.sh).
# That keeps the checkout the exact commit whose dependencies are already
# installed in /opt/venv, so step 07 can skip pip.  An image built without the
# resolve step (a plain local `docker compose up`) carries no ref and the clone
# tracks the default branch exactly as before.
BAKED_REF_FILE="${SEFARIA_BAKED_REF_FILE:-/opt/sefaria-build/ref/SEFARIA_PROJECT_REF}"
REF="${SEFARIA_PROJECT_REF:-}"
REF_SOURCE="SEFARIA_PROJECT_REF"
if [ -z "$REF" ] && [ -s "$BAKED_REF_FILE" ]; then
  REF="$(tr -d '[:space:]' < "$BAKED_REF_FILE")"
  REF_SOURCE="the ref baked into the image ($BAKED_REF_FILE)"
fi
REPO_URL="${SEFARIA_PROJECT_URL:-https://github.com/Sefaria/Sefaria-Project.git}"

if [ -d "Sefaria-Project" ] && [ -n "$REF" ]; then
  echo "Updating existing Sefaria-Project checkout to pinned ref $REF (from $REF_SOURCE)"
  git -C Sefaria-Project fetch -q --depth 1 origin "$REF"
  git -C Sefaria-Project checkout -q --detach FETCH_HEAD
elif [ -d "Sefaria-Project" ]; then
  echo "Sefaria-Project already exists, using its current checkout"
elif [ -n "$REF" ]; then
  echo "Cloning Sefaria-Project pinned at $REF (from $REF_SOURCE)"
  git init -q Sefaria-Project
  git -C Sefaria-Project remote add origin "$REPO_URL"
  git -C Sefaria-Project fetch -q --depth 1 origin "$REF"
  git -C Sefaria-Project checkout -q FETCH_HEAD
else
  git clone --depth 1 "$REPO_URL" Sefaria-Project
fi

# A full commit SHA is a promise, not a hint: the dependencies in the image and
# the run's provenance were resolved against exactly this commit, so a checkout
# that landed anywhere else must stop the run rather than export from it.
HEAD_SHA="$(git -C Sefaria-Project rev-parse HEAD)"
if [[ "$REF" =~ ^[0-9a-f]{40}$ ]] && [ "$HEAD_SHA" != "$REF" ]; then
  echo "❌ Sefaria-Project is at $HEAD_SHA, but $REF was requested" >&2
  exit 1
fi

# Recorded unconditionally: `release_metadata.source_commit` describes the
# SefariaExport commit, not the Sefaria-Project one, so without this the
# visibility policy behind an export cannot be reproduced.
echo "$HEAD_SHA" > Sefaria-Project.sha
echo "Sefaria-Project at $(cat Sefaria-Project.sha)"
ls -la Sefaria-Project | head -n 50
