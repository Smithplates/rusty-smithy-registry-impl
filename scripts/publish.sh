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
status=$(curl -sS --head -o /dev/null -w '%{http_code}' \
    -H "Authorization: Bearer $token" \
    -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json' \
    "https://ghcr.io/v2/$name/manifests/$VERSION")
case $status in
    404) docker push "$tag" ;;
    200)
        # A failed attestation can be resumed with the same tested image.
        docker pull "$tag"
        if [[ $(docker image inspect --format '{{.Id}}' "$tag") != "$tested" ]]; then
            echo "Refusing to replace $tag. Use a new version." >&2
            exit 1
        fi
        ;;
    *) echo "GHCR manifest check failed: HTTP $status" >&2; exit 1 ;;
esac
ref=$(docker image inspect --format '{{index .RepoDigests 0}}' "$tag")
[[ ${ref%@*} == "$IMAGE" && ${ref#*@} =~ ^sha256:[0-9a-f]{64}$ ]]
echo "digest=${ref#*@}" >> "$GITHUB_OUTPUT"
echo "\`$ref\`" >> "$GITHUB_STEP_SUMMARY"
