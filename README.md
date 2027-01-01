# rusty-smithy-registry-impl

Validation and registration tools for the
[rusty-smithy plugin registry](https://github.com/Smithplates/rusty-smithy-plugin-registry).
The registry owns its schemas, reviewed package records, generated `plugin_db/`
files and manual registration process. A merge to its `main` branch publishes
one snapshot. This repository supplies the protected tag actions.

## Review plugin guides

The verifier reads each `docsDir` from the release's Git commit, including
when the manifest is a release asset. It records file paths, sizes and
SHA-256 hashes in the package review. Each verification reads at most
1,537 distinct Git trees and 16 MiB of tree responses. Source checks reject
collisions between rendered pages and assets. Publisher code is never run.

After approval, `registry_tools.site_workflow collect` recovers the original
approval on registry `main` and verifies the source files again. The separate
`open` job checks the artifact and the website catalog before proposing one
new directory per plugin version. A manual dispatch can select a single
`release-ID/plugin` after a sibling's review stops a batch. Recovery checks
the original branch catalog against current release status and advisories.
The site writer needs separate approval.
See the [registry runbook](https://github.com/Smithplates/rusty-smithy-plugin-registry/blob/main/docs/site-guides.md)
for permissions, review and recovery.

## Publish a plugin and request registration

Use a single workflow triggered by a new protected version tag. A GitHub
Release created with `GITHUB_TOKEN` can [suppress a second workflow](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow).
Chain three jobs with `needs`, each on a fresh `ubuntu-24.04` runner:

| Job | Permissions | Environment | Action in this repository |
| --- | --- | --- | --- |
| Build and test | `contents: read` | None | [stage](actions/stage/action.yml) or the publisher's own manifest builder |
| Publish and verify downloads | `contents: write` | `plugin-release` | [publish-release](actions/publish-release/action.yml) |
| Request review | `contents: read` | `registry-request` | [request-registration](actions/request-registration/action.yml) |

Use `Smithplates/rusty-smithy-registry-impl/actions/NAME@COMMIT` with
one reviewed full commit ID for all three actions. Review and protect the
publisher's workflow and `main`. Restrict tag creation to release maintainers,
prohibit tag moves and deletion, and enable immutable releases. Limit each
environment to matching protected tags. Require independent approval and
disable self-approval and bypass.

Keep `SMITHPLATES_RELEASES_ENABLED` unset until
[registry activation and enrollment](https://github.com/Smithplates/rusty-smithy-plugin-registry/blob/main/docs/publisher.md)
are complete. GitHub can create a missing environment without protection.
Gate both protected jobs on `vars.SMITHPLATES_RELEASES_ENABLED == 'true'`,
the enrolled public repository and owner IDs, and the first attempt of a
new protected tag push. Serialize by tag with cancellation disabled. Allow
PR and manual rehearsals to run only the build. Keep checkout, publisher
scripts and executable tests in that job.

### Build the release artifact

For a single Cargo package, run `actions/stage` from the checkout root
after tests. Set either `model` to a Smithy file under `models/` or `binary`
to a built Linux x86-64 executable under `target/release/`. Set
`dependencies` to the exact `Owner/Repo:tag` prerequisites, one per line.
The action creates `dist/` with the upload and `rusty-smithy.json`. Smoke-test
the staged binary using the manifest arguments and projected JSON on stdin.

For a plugin guide, set `docs-dir: docs/report/` alongside `binary`. This
confirms permission to redistribute all included pages and images with
attribution. The action checks the source tree before creating `dist/`,
preserves `docsDir` in the manifest and leaves the guide in the repository.
Commit it before tagging. This helper uses `Smithplates contributors` as
the author and requires `package.license` for guides. Use a custom manifest
for different credits. See the
[publisher guide](https://github.com/Smithplates/rusty-smithy-plugin-registry/blob/main/docs/publisher.md#include-plugin-guides)
for limits and the offline check.

For a custom distribution, stage a flat directory with the manifest,
each declared model and at most one `smithy-run-v1` executable for
`x86_64-unknown-linux-gnu`. Its filename must be `PLUGIN-x86_64-unknown-linux-gnu`
and its arguments `--settings {settings} --output {output}`. Keep internal
inventories outside the publication artifact. Upload the checked directory
with a commit-pinned `actions/upload-artifact` and expose its `artifact-id`
as a build job output.

### Publish and submit

Both protected actions take the following **reviewed literals**:

- `repository` (canonical `Owner/Repo`), `repository-id` and `owner-id`.
- `workflow` (filename under `.github/workflows/`, default `release.yml`)
  and `tag-prefix` (default `v`). Use ASCII letters, digits, underscores
  or hyphens. Start with a letter or digit and end with `v` immediately
  before the numeric manifest version. The main generator uses
  `rust-distribution.yml` and `rust-v`.

Each checks the protected push and GitHub identities, requires the tagged
commit on the first-parent history of `main` and reads the registry's
current `main` into a read-only snapshot. Check the logged registry SHA.
The registry must have `main` as its default branch, Issues enabled and
both `register.yml` and `validate.yml` active.

1. Pass `artifact-id` from the build to `actions/publish-release`.
   Specify the expected `models` (filenames, one per line), `plugin` (bare
   plugin ID) and `dependencies` (exact coordinates, one per line) in the
   workflow. Omitted fields expect empty sets. Dependencies must already be
   selectable in the registry. For `archives: 'true'`, also include
   `REPO-VERSION-src.tar.gz`, `REPO-VERSION-x86_64-unknown-linux-gnu.tar.gz`
   and a `sha256sum` file ending in `.sha256` for each. Use the lowercase
   repository name and the [Smithplates distribution layout](src/registry_tools/distribution.py).
   Each archive is limited to 32 MiB compressed and expanded, with up to
   1,024 files. The artifact can contain at most 50 uploads, including the
   manifest and sidecars.
   The action checks the same-run artifact, uploads a draft with
   `gh release create --draft --verify-tag` and compares every download
   with the build before publishing that draft by ID. It then verifies
   immutability and measures all public downloads again. Check the release
   ID, publication time and SHA-256 values in the job summary.
2. Map `release-id`, `published-at` and `manifest-sha256` from the action
   to publish job outputs. Pass all three through `needs` to
   `actions/request-registration`. Store `REGISTRY_ISSUE_TOKEN` only in the
   protected `registry-request` environment. Pass it as `registry-issue-token`.
   Use an expiring credential with **Issues: write** only on
   `Smithplates/rusty-smithy-plugin-registry`. It can also edit and close
   issues. Restrict enrollment accordingly.
3. The request action checks the public release and its declared files
   again, using read access. Only the issue step receives the registry
   credential. Follow `issue-url` to the review request. A maintainer
   must independently verify and approve the resulting catalog PR.

If publication fails, inspect the release and any draft before acting.
An upload or draft verification failure can leave an unpublished draft.
Check repository immutability during enrollment: the publisher has no
administration access and can only confirm it on the public release.
Never replace published files or move a tag. Use a new version for
corrections. After an uncertain submission check open and closed issues.
Use the [manual form](https://github.com/Smithplates/rusty-smithy-plugin-registry/blob/main/docs/registration.md)
only after confirming no request exists for the verified release. The
actions reject reruns and never retry an ambiguous issue POST.

## Development

Install [uv](https://docs.astral.sh/uv/), Git, Bash and `jq`. From this checkout:

```sh
uv sync --locked
uv run --locked --offline ruff check
uv run --locked --offline ruff format --check
uv run --locked --offline mypy --strict
uv run --locked --offline python -I -m unittest discover -s tests -t . -v
```

`uv` creates `.venv/` with the Python version in `.python-version`.
The package supports Python 3.11 and later. Keep `uv.lock` in sync with
`pyproject.toml`. Use an executable temporary directory for Git and shell tests.
The suite uses [local fixtures](tests/data/catalog/), simulated GitHub responses
and disposable Git repositories. It needs no credentials or network after setup.

## Check a catalog

From a trusted registry checkout, use the installed package to read the
schemas in `schemas/v1/`. For example, starting here:

```sh
PY="$PWD/.venv/bin/python"
git clone https://github.com/Smithplates/rusty-smithy-plugin-registry.git ../catalog
cd ../catalog
"$PY" -I -m registry_tools.contracts release examples/rusty-smithy.json
"$PY" -I -m registry_tools.contracts release examples/docs/rusty-smithy.json --source-root examples/docs
"$PY" -I -m registry_tools.indexes --check
```

The [Dockerfile](Dockerfile) installs the locked package without development
dependencies. Its entry point runs `python -I -B -m` in `/catalog`. From the
implementation checkout, with the registry at `../catalog`:

```sh
docker build -t registry-tools:local .
docker run --rm --network none -v "$PWD/../catalog:/catalog:ro" registry-tools:local
docker run --rm --network none -v "$PWD/../catalog:/catalog:ro" registry-tools:local \
  unittest discover -s /opt/registry/integration -v
```

The first command in the container checks the indexes. The second checks the
public action and workflow contracts. For a proposed registration, always use
the approved base's action pins and schemas. Validation reads candidate Git
blobs without checking out the candidate.

## Versions and releases

The CLI modules, action output `image` and container entry point follow
[SemVer](https://semver.org/spec/v2.0.0.html). Use normal `MAJOR.MINOR.PATCH`
versions. Increment the patch for compatible fixes, minor for additions and
major for breaking changes. During `0.x` development, use a new minor for
breaking changes. The package version is independent of the schema version.

1. Update `project.version` and run `uv lock`. Merge the reviewed change after
   checks pass. Restrict creation of `v*` tags to release maintainers and
   prohibit moving or deleting them.
2. For an approved release, push `v` followed by the exact version, for
   example `v0.1.0`, at the approved `main` commit. The
   [workflow](.github/workflows/contracts.yml) requires the tag's commit to
   appear on the first-parent history of `main`. It validates the version,
   runs the checks, builds and tests the container, then publishes that same
   Linux amd64 image as `ghcr.io/smithplates/rusty-smithy-registry-impl:0.1.0`.
   It checks the single-platform manifest by digest, pulls that digest and
   attaches a GitHub provenance attestation. Never reuse a version.
3. On first publication, make the GHCR package publicly readable and verify
   anonymous pulls. Pin [the setup action](action.yml) to the full release
   commit in the registry. Update the local uv dependency and lock in the same
   review. To roll back, restore the preceding reviewed pins.

If the upload succeeded but attestation failed, rerun the failed job while
the tested artifact is retained. Publication is serialized per version.
An existing image can only be attested again if its image ID matches the
tested artifact. For different bytes or an expired artifact, release a new
version. Never delete or move a published tag to retry.

The setup action requires a GitHub-hosted Linux runner with Bash, Git,
Python 3.11+, Docker and the GitHub CLI. Before a version is tagged, it builds
the pinned action checkout locally. Once the tag exists, the action pulls
that version, verifies provenance against the workflow, tag and pinned commit,
then returns the immutable image digest. Failed pulls and verification stop
the job. A new version requires an explicit pin update.

Earlier implementation history is in
[registry commit `27bd990`](https://github.com/Smithplates/rusty-smithy-plugin-registry/tree/27bd990c8119e6982939d94f18ffb4eab8898b54).
