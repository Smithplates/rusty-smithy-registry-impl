"""Generate or check the consumer snapshot from reviewed package history."""

import argparse
import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from tempfile import mkdtemp

from .contracts import parse
from .history import check_snapshot_ids
from .models import Package, Packages, Release, Search, SearchRow

# The host reads each catalog blob under this limit, including release evidence.
MAX_CATALOG_FILE = 8 * 1024**2


def files(root: Path) -> Iterator[Path]:
    """Inspect the entire tree before reading or replacing any files."""
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"expected a directory: {root}")
    for path in sorted(root.iterdir()):
        if path.is_symlink():
            raise ValueError(f"unexpected symlink: {path}")
        if path.is_dir():
            yield from files(path)
        elif path.is_file():
            if os.name == "posix" and path.stat().st_mode & 0o111:
                raise ValueError(f"unexpected executable: {path}")
            yield path
        else:
            raise ValueError(f"unexpected file type: {path}")


def load_packages(root: Path) -> Packages:
    packages: Packages = {}
    for path in files(root):
        relative = path.relative_to(root).as_posix()
        if relative == ".gitkeep" and not path.stat().st_size:
            continue
        if path.suffix != ".json" or relative.count("/") != 1:
            raise ValueError(f"unexpected registry path: {path}")
        try:
            package = parse("package", path.read_bytes())
        except ValueError as error:
            raise ValueError(f"{path}: {error}") from error
        key = package["repository"].lower()
        if relative != f"{key}.json":
            raise ValueError(f"{path}: expected {key}.json")
        packages[key] = package
    check_snapshot_ids(packages)
    return packages


def encode(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode()


def search_row(package: Package, release: Release) -> SearchRow:
    manifest = release["manifest"]
    row: SearchRow = {
        "repository": package["repository"],
        "repositoryId": package["repositoryId"],
        "tag": release["tag"],
        "status": release["status"],
        "publishedAt": release["publishedAt"],
        "keywords": sorted(manifest.get("keywords", [])),
        "languages": sorted(manifest.get("languages", [])),
        "plugins": {
            plugin["name"]: sorted(plugin["targets"]) for plugin in manifest.get("plugins", [])
        },
        "name": manifest["name"],
        "description": manifest["description"],
        "version": manifest["version"],
        "authors": manifest["authors"],
    }
    if "minimumCliVersion" in manifest:
        row["minimumCliVersion"] = manifest["minimumCliVersion"]
    return row


def generate(packages: Packages) -> dict[str, bytes]:
    keys = sorted(packages)
    result = {"plugin_list_index.txt": "".join(f"{key}\n" for key in keys).encode()}
    index: Search = {"schemaVersion": 1, "releases": []}
    for key in keys:
        package = packages[key]
        ordered = sorted(
            package["releases"], key=lambda r: (r["publishedAt"], r["tag"]), reverse=True
        )
        releases: list[Release] = []
        for release in ordered:
            index["releases"].append(search_row(package, release))
            assets = sorted(release["assets"], key=lambda a: a["asset"])
            releases.append({**release, "assets": assets})
        snapshot: Package = {**package, "releases": releases}
        result[f"packages/{key}.json"] = encode(snapshot)
    result["search-index.json"] = encode(index)
    for path, data in result.items():
        if len(data) > MAX_CATALOG_FILE:
            raise ValueError(f"plugin_db/{path} exceeds the host limit of {MAX_CATALOG_FILE} bytes")
    parse("search", result["search-index.json"])
    return result


def update(root: Path, *, check: bool) -> Packages:
    """Check or rebuild the consumer tree and return its source packages."""
    packages = load_packages(root / "registry")
    expected = generate(packages)
    target = root / "plugin_db"
    current: dict[str, bytes] = {}
    if target.exists() or target.is_symlink():
        current = {path.relative_to(target).as_posix(): path.read_bytes() for path in files(target)}
    if expected == current:
        return packages
    if check:
        changed = sorted(
            k for k in expected.keys() | current.keys() if expected.get(k) != current.get(k)
        )
        raise ValueError(f"stale plugin_db: {', '.join(changed)}")

    # Automatic cleanup would delete the backup if rollback failed.
    directory = Path(mkdtemp(dir=root, prefix=".plugin_db-"))
    stage = directory / "new"
    old = directory / "previous"
    try:
        for name, data in expected.items():
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        try:
            if target.exists():
                os.rename(target, old)
            os.rename(stage, target)
        finally:
            if old.exists() and not os.path.lexists(target):
                os.rename(old, target)
        if old.exists():
            shutil.rmtree(old)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
        if not old.exists():
            directory.rmdir()
    return packages


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--check", action="store_true", help="fail on any diff without writing")
    cli.add_argument("--root", type=Path, default=Path.cwd(), help="registry checkout")
    args = cli.parse_args()
    try:
        update(args.root, check=args.check)
    except (ValueError, OSError) as error:
        cli.error(str(error))
