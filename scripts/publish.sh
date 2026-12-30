#!/usr/bin/env bash
set -euo pipefail

tag=$IMAGE:$VERSION
name=${IMAGE#ghcr.io/}
tested=$(docker image inspect --format '{{.Id}}' "$tag")
[[ $tested =~ ^sha256:[0-9a-f]{64}$ ]]
echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
token=$(curl -fsS -u "$GITHUB_ACTOR:$GH_TOKEN" \
    "https://ghcr.io/token?service=ghcr.io&scope=repository:$name:pull,push" |
    jq -er '(.token // .access_token) | select(type == "string" and length > 0)')
manifest=$(mktemp)
trap 'rm -f "$manifest"' EXIT
fetch() {
    curl -sS -o "$manifest" -w '%{http_code}' \
        -H "Authorization: Bearer $token" \
        -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json' \
        "https://ghcr.io/v2/$name/manifests/$VERSION"
}
status=$(fetch)
if [[ $status == 404 ]]; then
    docker push "$tag"
    status=$(fetch)
fi
[[ $status == 200 ]] || { echo "GHCR manifest check failed: HTTP $status" >&2; exit 1; }

# Docker's classic store identifies the config. Its containerd store can
# identify the manifest. Always pull and attest the single manifest by digest.
hash=$(sha256sum "$manifest")
digest=sha256:${hash%% *}
if ! jq -e --arg id "$tested" --arg digest "$digest" '
    .schemaVersion == 2 and (has("manifests") | not) and
    (.config.digest == $id or $digest == $id) and
    (.mediaType == "application/vnd.oci.image.manifest.v1+json" or
     .mediaType == "application/vnd.docker.distribution.manifest.v2+json")
' "$manifest" >/dev/null; then
    echo "Expected the tested single-platform image at $tag. Use a new version." >&2
    exit 1
fi
ref=$IMAGE@$digest
docker pull "$ref"
[[ $(docker image inspect --format '{{.Id}}' "$ref") == "$tested" ]]
echo "digest=$digest" >> "$GITHUB_OUTPUT"
echo "\`$ref\`" >> "$GITHUB_STEP_SUMMARY"
