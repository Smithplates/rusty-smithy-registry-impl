#!/usr/bin/env bash
set -euo pipefail
[[ $CHECKED =~ ^[0-9a-f]{64}$ ]]
export GH_TOKEN=$SOURCE_TOKEN
url=$(gh release create "$GITHUB_REF_NAME" --repo "$GITHUB_REPOSITORY" \
    --draft --verify-tag --target "$GITHUB_SHA" --title "$GITHUB_REF_NAME" \
    --generate-notes "$RUNNER_TEMP"/uploads/*)

# A tag lookup must return the draft we just created. Publish only that ID.
draft=$(gh release view "$GITHUB_REF_NAME" --repo "$GITHUB_REPOSITORY" \
    --json databaseId,url,isDraft,tagName)
DRAFT_ID=$(jq -er --arg url "$url" --arg tag "$GITHUB_REF_NAME" \
    'select(.isDraft and .url == $url and .tagName == $tag) | .databaseId' <<<"$draft")
[[ -n $url && $DRAFT_ID =~ ^[1-9][0-9]*$ ]]
export DRAFT_ID
runner="$GITHUB_ACTION_PATH/../../scripts/tag-run.sh"
bash "$runner" draft
gh api --method PATCH "repos/$GITHUB_REPOSITORY/releases/$DRAFT_ID" -F draft=false --silent
bash "$runner" confirm

{
    echo '### Verified immutable release'
    echo '```'
    printf '%s:%s at %s\n' "$GITHUB_REPOSITORY" "$GITHUB_REF_NAME" "$GITHUB_SHA"
    cat "$GITHUB_OUTPUT"
    (cd "$RUNNER_TEMP/uploads" && sha256sum -- *)
    echo '```'
} >> "$GITHUB_STEP_SUMMARY"
