"""Check the project's normal SemVer version and optional Git release tag."""

import re
import sys
import tomllib
from pathlib import Path


def version(value: str, tag: str | None = None) -> str:
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", value):
        raise ValueError("expected MAJOR.MINOR.PATCH without leading zeroes")
    if tag is not None and tag != "v" + value:
        raise ValueError(f"expected release tag v{value}")
    return value


if __name__ == "__main__":
    project = Path(__file__).resolve().parents[1] / "pyproject.toml"
    with project.open("rb") as stream:
        metadata = tomllib.load(stream)["project"]
    print(version(metadata["version"], *sys.argv[1:]))
