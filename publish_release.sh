#!/usr/bin/env bash
# The release steps that run after the export, shared by the weekly
# (.github/workflows/release.yml) and by the publish recovery
# (.github/workflows/publish-recovery.yml, issue #8 E15).
#
#   bash ./publish_release.sh resolve-previous   exact previous immutable release
#   bash ./publish_release.sh metadata           canonical release_metadata.json
#   bash ./publish_release.sh intent             immutable downstream intent asset
#   bash ./publish_release.sh upload             draft + every immutable asset
#   bash ./publish_release.sh verify             download and verify every asset
#   bash ./publish_release.sh publish            publish the verified draft last
#
# Every subcommand is the run block release.yml carried inline before E15,
# check for check, in the same order, with two deliberate differences:
# resolve-previous takes the head's verified metadata from the resolver instead
# of downloading it a second time (E12; the sha cross-check stays), and upload
# logs size and throughput around `gh release upload` (E15).  Only the
# workflow-specific identities arrive through the environment instead of
# GITHUB_RUN_ID / GITHUB_RUN_ATTEMPT / GITHUB_SHA, because a recovery run must
# publish under the identity of the run that exported (its run id, attempt,
# tag and exporter commit), never under its own.  test_publish_release.py runs
# these against the pre-E15 inline blocks through the same fake `gh` and
# requires identical gh calls, outputs and files.
#
# Outputs go to "$GITHUB_OUTPUT" exactly as the inline steps wrote them.
set -euo pipefail

: "${GITHUB_OUTPUT:?GITHUB_OUTPUT is required (the step output file)}"

# Release.yml: "Resolve the exact previous immutable release".
#   env: GH_TOKEN, ALLOW_INITIAL, GITHUB_REPOSITORY
# The resolver writes the head's release_metadata.json itself: the exact bytes
# it already fetched and verified against the GitHub digest and the contract
# (atomic, never over an existing file, nothing on an initial baseline).  A
# second `gh release download` of the same asset cost one more tag lookup and
# re-fetched bytes that were no longer the ones verified.  The checks below are
# kept: the contract validation and digest equality, and the file's own tag.
resolve_previous() {
  : "${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is required}"
  python3 resolve_release_chain_head.py \
    --repo "$GITHUB_REPOSITORY" \
    --output previous-resolution.json \
    --allow-initial-baseline "$ALLOW_INITIAL" \
    --head-metadata-dir previous-release
  is_initial="$(jq -r '.is_initial' previous-resolution.json)"
  [[ "$is_initial" == true || "$is_initial" == false ]]
  echo "is_initial=$is_initial" >> "$GITHUB_OUTPUT"
  if [[ "$(jq -r '.has_immutable_chain' previous-resolution.json)" != true ]]; then
    [[ "$is_initial" == true ]]
    echo "tag=" >> "$GITHUB_OUTPUT"
    echo "metadata_sha256=" >> "$GITHUB_OUTPUT"
    return 0
  fi
  [[ "$is_initial" == false ]]
  previous_tag="$(jq -r '.tag' previous-resolution.json)"
  expected_metadata_sha="$(jq -r '.metadata_sha256' previous-resolution.json)"
  metadata_sha="$(python3 release_contract.py validate --metadata previous-release/release_metadata.json)"
  [[ "$metadata_sha" == "$expected_metadata_sha" ]]
  [[ "$(jq -r '.tag' previous-release/release_metadata.json)" == "$previous_tag" ]]
  echo "tag=$previous_tag" >> "$GITHUB_OUTPUT"
  echo "metadata_sha256=$metadata_sha" >> "$GITHUB_OUTPUT"
}

# Release.yml: "Build canonical release metadata".
#   env: TAG, RUN_ID, RUN_ATTEMPT, SOURCE_COMMIT, PREVIOUS_TAG,
#        PREVIOUS_METADATA_SHA256
metadata() {
  : "${TAG:?TAG is required}"
  : "${RUN_ID:?RUN_ID is required}"
  : "${RUN_ATTEMPT:?RUN_ATTEMPT is required}"
  : "${SOURCE_COMMIT:?SOURCE_COMMIT is required}"
  shopt -s nullglob
  parts=(sefaria-exports-*.tar.zst.part-*)
  if [[ ${#parts[@]} -eq 0 ]]; then
    parts=(sefaria-exports-*.tar.zst)
  fi
  [[ ${#parts[@]} -gt 0 ]]
  args=()
  for part in "${parts[@]}"; do args+=(--archive-part "$part"); done
  if [[ -n "$PREVIOUS_TAG" ]]; then
    args+=(--previous-tag "$PREVIOUS_TAG" --previous-metadata-sha256 "$PREVIOUS_METADATA_SHA256")
  fi
  metadata_sha="$(python3 release_contract.py build \
    --tag "$TAG" \
    --run-id "$RUN_ID" \
    --run-attempt "$RUN_ATTEMPT" \
    --source-commit "$SOURCE_COMMIT" \
    "${args[@]}" \
    --manifest manifest.txt \
    --titles titles.json \
    --changelog changelog_diff.json \
    --output release_metadata.json)"
  echo "sha256=$metadata_sha" >> "$GITHUB_OUTPUT"
  echo "archive_sha256=$(jq -r '.archive.sha256' release_metadata.json)" >> "$GITHUB_OUTPUT"
}

# Release.yml: "Build immutable downstream intent".
#   env: SOURCE_REPO
intent() {
  asset_name="$(python3 downstream_intent.py build \
    --source-repo "$SOURCE_REPO" \
    --metadata release_metadata.json \
    --output-dir .)"
  [[ "$asset_name" =~ ^downstream-intent-[0-9a-f]{64}\.json$ ]]
  test -s "$asset_name"
  echo "asset_name=$asset_name" >> "$GITHUB_OUTPUT"
}

# Release.yml: "Create draft and upload immutable assets".
#   env: GH_TOKEN, TAG, TARGET_SHA, INTENT_ASSET
# Telemetry (E15): one line before and after each network call with its wall
# time, and the byte count and throughput of the upload.  Run 35268246765 spent
# 59:10 in this step (normally ~39 s, run 47136540548) and its log could not
# say whether gh was waiting, retrying or transferring.  No retry is added
# here: an upload that dies leaves a draft in an unknown state, and only a
# read-before-write recovery (publish-recovery.yml) may decide what it holds.
upload() {
  : "${TAG:?TAG is required}"
  : "${TARGET_SHA:?TARGET_SHA is required}"
  if gh release view "$TAG" >/dev/null 2>&1; then
    echo "Tag $TAG already exists; immutable releases are never overwritten." >&2
    exit 1
  fi
  started=$SECONDS
  echo "release-upload: creating draft $TAG at $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  gh release create "$TAG" \
    --draft \
    --target "$TARGET_SHA" \
    --title "Sefaria Export $TAG" \
    --notes-file RELEASE_NOTES.md
  echo "release-upload: draft created in $(( SECONDS - started )) s"
  mapfile -t archive_names < <(jq -r '.archive.parts[].name' release_metadata.json)
  intent_assets=()
  if [[ -n "$INTENT_ASSET" ]]; then
    [[ "$INTENT_ASSET" =~ ^downstream-intent-[0-9a-f]{64}\.json$ ]]
    test -s "$INTENT_ASSET"
    intent_assets+=("$INTENT_ASSET")
  fi
  upload_files=("${archive_names[@]}" \
    manifest.txt titles.json changelog_diff.json release_metadata.json \
    CHANGELOG.md forum_changelog_diff.json "${intent_assets[@]}")
  upload_bytes=0
  for file in "${upload_files[@]}"; do
    upload_bytes=$(( upload_bytes + $(wc -c < "$file") ))
  done
  started=$SECONDS
  echo "release-upload: uploading ${#upload_files[@]} assets, ${upload_bytes} bytes, at $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  gh release upload "$TAG" "${upload_files[@]}"
  elapsed=$(( SECONDS - started ))
  echo "release-upload: ${upload_bytes} bytes in ${elapsed} s ($(awk -v b="$upload_bytes" -v s="$elapsed" 'BEGIN { printf "%.1f", (s > 0 ? b / s : b) / 1048576 }') MiB/s)"
}

# Release.yml: "Download and verify every uploaded asset".
#   env: GH_TOKEN, TAG, EXPECTED_METADATA_SHA, INTENT_ASSET, SOURCE_REPO,
#        TARGET_SHA
verify() {
  : "${TAG:?TAG is required}"
  : "${TARGET_SHA:?TARGET_SHA is required}"
  rm -rf release-verification
  mkdir release-verification
  gh release download "$TAG" --dir release-verification
  actual_metadata_sha="$(python3 release_contract.py validate \
    --metadata release-verification/release_metadata.json \
    --asset-dir release-verification)"
  [[ "$actual_metadata_sha" == "$EXPECTED_METADATA_SHA" ]]
  for display_asset in CHANGELOG.md forum_changelog_diff.json; do
    cmp "$display_asset" "release-verification/$display_asset"
    [[ "$(stat -c '%s' "$display_asset")" == "$(stat -c '%s' "release-verification/$display_asset")" ]]
    [[ "$(sha256sum "$display_asset" | cut -d' ' -f1)" == "$(sha256sum "release-verification/$display_asset" | cut -d' ' -f1)" ]]
  done
  if [[ -n "$INTENT_ASSET" ]]; then
    python3 downstream_intent.py validate \
      --source-repo "$SOURCE_REPO" \
      --metadata release-verification/release_metadata.json \
      --intent "release-verification/$INTENT_ASSET" >/dev/null
  fi
  expected_assets="$(jq -r --arg intent "$INTENT_ASSET" \
    '[.archive.parts[].name, .manifest.name, .titles.name, .changelog.name,
      "release_metadata.json", "CHANGELOG.md", "forum_changelog_diff.json"]
     + (if $intent == "" then [] else [$intent] end) | sort | .[]' \
    release_metadata.json)"
  remote_assets="$(gh release view "$TAG" --json assets --jq '[.assets[].name] | sort | .[]')"
  [[ "$remote_assets" == "$expected_assets" ]]
  remote_target="$(gh release view "$TAG" --json targetCommitish --jq '.targetCommitish')"
  [[ "$remote_target" == "$TARGET_SHA" ]]
}

# Release.yml: "Publish verified release last".
#   env: GH_TOKEN, TAG, TARGET_SHA, GITHUB_REPOSITORY
publish() {
  : "${TAG:?TAG is required}"
  : "${TARGET_SHA:?TARGET_SHA is required}"
  : "${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is required}"
  gh release edit "$TAG" --draft=false --latest
  tag_target="$(gh api "repos/${GITHUB_REPOSITORY}/git/ref/tags/${TAG}" --jq '.object.sha')"
  [[ "$tag_target" == "$TARGET_SHA" ]]
}

case "${1:-}" in
  resolve-previous) resolve_previous ;;
  metadata) metadata ;;
  intent) intent ;;
  upload) upload ;;
  verify) verify ;;
  publish) publish ;;
  *)
    echo "usage: $0 resolve-previous|metadata|intent|upload|verify|publish" >&2
    exit 2
    ;;
esac
