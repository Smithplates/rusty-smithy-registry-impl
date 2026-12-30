# rusty-smithy-registry-impl

Validation and registration tools for the
[rusty-smithy plugin registry](https://github.com/Smithplates/rusty-smithy-plugin-registry).
The registry owns its schemas, reviewed package records, generated `plugin_db/`
files and public actions. A merge to its `main` branch publishes one snapshot.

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
