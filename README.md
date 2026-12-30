# rusty-smithy-registry-impl

Python tools for the [rusty-smithy plugin registry](https://github.com/Jacoby6000/rusty-smithy-plugin-registry).
The registry owns the catalog, schemas, examples, workflows and public actions.
It pins this implementation by Git commit. To check a manifest or rehearse a
registration, follow the [registry instructions](https://github.com/Jacoby6000/rusty-smithy-plugin-registry#readme).

## Test a change

Use Git, [uv](https://docs.astral.sh/uv/), Python 3.11 or newer and an
executable temporary directory. From this repository:

```sh
uv sync --locked
PY="$PWD/.venv/bin/python"
git clone https://github.com/Jacoby6000/rusty-smithy-plugin-registry.git ../catalog
cd ../catalog
git checkout --detach 27bd990c8119e6982939d94f18ffb4eab8898b54
"$PY" -I -m unittest discover -s registry_tools.tests -v
"$PY" -I -m registry_tools.indexes --check
```

The package includes its [tests](src/registry_tools/tests/) so a registry
checkout runs the same tests as the implementation it installs. The suite
uses simulated GitHub responses and temporary Git repositories. It needs
no network access or credentials after setup.

Run the tools from a trusted registry checkout. They read `schemas/v1/`
from that directory, including when validating other snapshots. For a
proposed registration, read the candidate's catalog files as data. Keep
the implementation pin, lockfile and schemas from the approved base.

## Origins

The implementation and tests moved from
[registry commit `27bd990`](https://github.com/Jacoby6000/rusty-smithy-plugin-registry/tree/27bd990c8119e6982939d94f18ffb4eab8898b54).
Earlier changes remain in that repository's history.
