"""Stage one Smithplates model or provider from the publisher's checkout."""

import json
import os
import re
import stat
import sys
import tomllib
from hashlib import sha256
from pathlib import Path

if __name__ == "__main__":
    # Under -I, load the helper from the pinned action alongside this script.
    source = Path(__file__).resolve().parents[1] / "src"
    if not (source / "registry_tools/__init__.py").is_file():
        raise SystemExit("Missing pinned registry action sources.")
    sys.path.insert(0, str(source))

from registry_tools.coordinates import DEVICE as DEVICE
from registry_tools.coordinates import check_coordinate
from registry_tools.coordinates import is_exact_tag as is_exact_tag
from registry_tools.documentation import preflight
from registry_tools.models import Asset, Coordinate, Manifest, Plugin

TARGET = "x86_64-unknown-linux-gnu"
MAX_METADATA = 256 * 1024
MAX_ASSET = 256 * 1024**2
MODEL = re.compile(r"models/[A-Za-z0-9][A-Za-z0-9_.+-]*\.smithy")


def read_file(path: Path, limit: int, *, executable: bool = False) -> bytes:
    if any(parent.is_symlink() for parent in reversed(path.parents)):
        raise ValueError("unexpected symlink in input path")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        raise ValueError("expected a regular nonempty file within the size limit")
    if executable and not info.st_mode & stat.S_IXUSR:
        raise ValueError("expected an executable release build")
    with path.open("rb") as stream:
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size:
        raise ValueError("input size changed while staging")
    return data


def cargo() -> dict[str, str]:
    package = tomllib.loads(read_file(Path("Cargo.toml"), MAX_METADATA).decode()).get("package")
    if not isinstance(package, dict):
        raise ValueError("expected [package] in Cargo.toml")
    fields: dict[str, str] = {}
    for key in ("name", "version", "description", "license"):
        if key == "license" and key not in package:
            continue
        value = package.get(key)
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise ValueError(f"expected a printable package.{key} string in Cargo.toml")
        fields[key] = value
    name, version = fields["name"], fields["version"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name) or DEVICE.fullmatch(name):
        raise ValueError("invalid Cargo package name")
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version):
        raise ValueError("expected MAJOR.MINOR.PATCH without leading zeroes")
    expected = f"v{version}"
    if not is_exact_tag(expected):
        raise ValueError("v<package.version> must fit the 255-character release tag limit")
    ref = os.getenv("GITHUB_REF", "")
    tag = os.getenv("GITHUB_REF_TYPE") == "tag" or ref.startswith("refs/tags/")
    if os.getenv("GITHUB_EVENT_NAME") == "push" and tag and ref != f"refs/tags/{expected}":
        raise ValueError("expected the pushed tag to match v<package.version>")
    return fields


def parse_dependencies(raw: str) -> list[Coordinate]:
    if not raw:
        return []
    seen = {os.getenv("GITHUB_REPOSITORY", "").lower()}
    result: list[Coordinate] = []
    for line in raw.replace("\r\n", "\n").removesuffix("\n").split("\n"):
        repository, _, tag = line.partition(":")
        try:
            key, _ = check_coordinate(repository, tag)
        except ValueError:
            raise ValueError("expected one Owner/Repo:exact-tag dependency per line") from None
        if key in seen:
            raise ValueError("duplicate or self dependency")
        seen.add(key)
        result.append({"repository": repository, "tag": tag})
    return result


def stage(model: str, binary: str, dependencies: str, docs_dir: str | None = None) -> None:
    if bool(model) == bool(binary):
        raise ValueError("supply exactly one of model or binary")
    if model and docs_dir is not None:
        raise ValueError("docsDir requires a plugin binary")
    package = cargo()
    name = package["name"]
    source = Path(model or binary)
    if model:
        if not MODEL.fullmatch(model) or DEVICE.fullmatch(source.name.split(".")[0]):
            raise ValueError("expected models/NAME.smithy")
        filename = source.name
    else:
        if binary != f"target/release/{name}":
            raise ValueError("expected target/release/<package.name>")
        filename = f"{name}-{TARGET}"

    manifest: Manifest = {
        "schemaVersion": 1,
        "name": name,
        "description": package["description"],
        "version": package["version"],
        "authors": ["Smithplates contributors"],
    }
    if "license" in package:
        manifest["license"] = package["license"]
    if coordinates := parse_dependencies(dependencies):
        manifest["dependencies"] = coordinates
    data = read_file(source, MAX_ASSET, executable=bool(binary))
    asset: Asset = {"asset": filename, "sha256": sha256(data).hexdigest()}
    if model:
        manifest["models"] = [asset]
    else:
        plugin: Plugin = {
            "name": name,
            "protocol": "smithy-run-v1",
            "args": ["--settings", "{settings}", "--output", "{output}"],
            "targets": {TARGET: asset},
        }
        manifest["plugins"] = [plugin]
        if docs_dir is not None:
            plugin["docsDir"] = docs_dir
            preflight(manifest, Path.cwd())
    raw = (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()
    if len(raw) > MAX_METADATA:
        raise ValueError("manifest exceeds the size limit")

    dist = Path("dist")
    dist.mkdir()
    with (dist / filename).open("xb") as upload:
        upload.write(data)
        if binary:
            os.fchmod(upload.fileno(), 0o755)
    with (dist / "rusty-smithy.json").open("xb") as metadata:
        metadata.write(raw)


if __name__ == "__main__":
    try:
        stage(
            os.getenv("MODEL", ""),
            os.getenv("BINARY", ""),
            os.getenv("DEPENDENCIES", ""),
            os.getenv("DOCS_DIR") or None,
        )
    except FileExistsError:
        raise SystemExit("Expected a fresh checkout without dist/.") from None
    except (OSError, RecursionError, tomllib.TOMLDecodeError, UnicodeError):
        raise SystemExit("Check Cargo.toml, the input file and write access to dist/.") from None
    except ValueError as error:
        raise SystemExit(str(error)) from None
