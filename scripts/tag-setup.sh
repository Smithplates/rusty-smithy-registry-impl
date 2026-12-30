#!/usr/bin/env bash
# Runs on a fresh hosted runner. Never check out or execute publisher code.
set -euo pipefail
cd -- "$GITHUB_ACTION_PATH/../.."
[[ $GITHUB_EVENT_NAME == push && $GITHUB_REF == refs/tags/* && ${GITHUB_REF_PROTECTED,,} == true ]]
[[ $GITHUB_REPOSITORY == "$EXPECTED_REPOSITORY" && $GITHUB_SHA =~ ^[a-f0-9]{40}$ ]]
[[ $GITHUB_RUN_ATTEMPT == 1 && $GITHUB_WORKFLOW_SHA == "$GITHUB_SHA" ]]

history=$RUNNER_TEMP/publisher-history
git init -q --bare "$history"
git -C "$history" fetch -q --filter=tree:0 --no-tags \
    "https://github.com/$GITHUB_REPOSITORY.git" refs/heads/main
if ! git -C "$history" rev-list --first-parent FETCH_HEAD | grep -Fx "$GITHUB_SHA"; then
    echo 'Expected a release commit on the first-parent history of main.' >&2
    exit 1
fi

repo=Smithplates/rusty-smithy-plugin-registry
catalog=$RUNNER_TEMP/registry-main
if ! GH_HOST=github.com gh api "repos/$repo" |
    jq -se --arg repo "$repo" '
        length == 1 and (.[0] |
            .id == 1514154573 and .full_name == $repo and .private == false and
            .default_branch == "main" and .has_issues == true)
    ' >/dev/null; then
    echo "Expected public $repo (ID 1514154573) with default branch main and Issues enabled." >&2
    exit 1
fi

git init -q "$catalog"
git -C "$catalog" fetch -q --depth=1 --no-tags "https://github.com/$repo.git" refs/heads/main
git -C "$catalog" checkout -q --detach FETCH_HEAD
echo "Registry main: $(git -C "$catalog" rev-parse HEAD)"
for workflow in validate.yml register.yml; do
    path=.github/workflows/$workflow
    # Check the fetched tree so a symlink cannot supply a missing workflow.
    if ! git -C "$catalog" ls-tree HEAD -- "$path" | grep -E '^100(644|755) blob ' >/dev/null; then
        echo "Expected a regular file at $path on $repo main." >&2
        exit 1
    fi
    # The publisher token may lack Actions read access to the public registry.
    if ! env -u GH_TOKEN -u GITHUB_TOKEN GH_HOST=github.com \
        gh api "repos/$repo/actions/workflows/$workflow" |
        jq -se --arg path "$path" '
            length == 1 and (.[0] | .path == $path and .state == "active")
        ' >/dev/null; then
        echo "GitHub Actions must report $path as active in $repo." >&2
        exit 1
    fi
done

# The action directory includes actions/<name>. Resolve the implementation pin at its root.
GITHUB_ACTION_PATH=$(pwd -P)
export GITHUB_ACTION_PATH
bash scripts/image.sh
