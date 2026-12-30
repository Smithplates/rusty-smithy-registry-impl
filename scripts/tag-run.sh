#!/usr/bin/env bash
set -euo pipefail
args=(--rm --read-only --user "$(id -u):$(id -g)"
    -v "$RUNNER_TEMP/registry-main:/catalog:ro" -v "$GITHUB_EVENT_PATH:/event:ro"
    -v "$GITHUB_OUTPUT:/output" -e GITHUB_EVENT_PATH=/event -e GITHUB_OUTPUT=/output
    -e GITHUB_SERVER_URL -e GITHUB_EVENT_NAME -e GITHUB_RUN_ATTEMPT -e GITHUB_RUN_ID
    -e GITHUB_REPOSITORY -e GITHUB_REPOSITORY_ID -e GITHUB_REPOSITORY_OWNER_ID
    -e GITHUB_REF -e GITHUB_REF_PROTECTED -e GITHUB_SHA -e GITHUB_WORKFLOW_REF
    -e GITHUB_WORKFLOW_SHA -e EXPECTED_REPOSITORY -e EXPECTED_REPOSITORY_ID
    -e EXPECTED_OWNER_ID -e EXPECTED_WORKFLOW -e TAG_PREFIX)
case "$1" in
    preflight|draft|confirm)
        args+=(-v "$RUNNER_TEMP/uploads:/uploads:ro" -e MODELS -e PLUGIN -e DEPENDENCIES
               -e ARCHIVES -e SOURCE_TOKEN -e CHECKED -e DRAFT_ID)
        ;;
    verify|submit)
        args+=(-e RELEASE_ID -e PUBLISHED_AT -e MANIFEST_SHA256)
        if [[ $1 == verify ]]; then
            args+=(-e SOURCE_TOKEN)
        else
            args+=(-e REGISTRY_ISSUE_TOKEN -e VERIFIED_EVENT)
        fi
        ;;
    *) exit 2 ;;
esac
docker run "${args[@]}" "$IMAGE" registry_tools.tag_release "$1"
