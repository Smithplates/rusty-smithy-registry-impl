#!/usr/bin/env bash
set -euo pipefail
repo=Smithplates/rusty-smithy-registry-impl
image=ghcr.io/smithplates/rusty-smithy-registry-impl
version=$(python3 -I scripts/version.py)
ref=refs/tags/v$version
# Nested composites can inherit the caller's action_ref. The runner installs
# this root action under _actions/OWNER/REPO/REF and sets its own action_path.
directory=${GITHUB_ACTION_PATH%/}
source_sha=${directory##*/}
[[ $source_sha =~ ^[0-9a-f]{40}$ ]] || { echo "Pin the implementation action by commit." >&2; exit 1; }

# A release must come from this workflow and the exact revision the caller reviewed.
if git ls-remote --exit-code --refs "https://github.com/$repo.git" "$ref" >/dev/null; then
    docker pull "$image:$version"
    digest=$(docker image inspect --format '{{index .RepoDigests 0}}' "$image:$version")
    [[ ${digest%@*} == "$image" && ${digest#*@} =~ ^sha256:[0-9a-f]{64}$ ]]
    gh attestation verify "oci://$digest" --repo "$repo" --bundle-from-oci \
        --signer-workflow "$repo/.github/workflows/contracts.yml" \
        --source-digest "$source_sha" --source-ref "$ref"
else
    # Only an absent tag (exit 2) permits a build of the pinned action checkout.
    status=$?
    [[ $status == 2 ]] || exit "$status"
    echo "v$version is untagged. Building the pinned source revision."
    digest=$(docker build --platform linux/amd64 --provenance=false -q .)
    [[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
fi
printf 'image=%s\n' "$digest" >> "$GITHUB_OUTPUT"
