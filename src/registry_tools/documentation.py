"""Standard-library checks for plugin guides in source trees and reviewed releases."""

import os
import re
import stat
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .coordinates import DEVICE
from .models import DocsFile, Manifest, PluginDocs, Release

MAX_FILES = 128
MAX_PARTS = 12
MAX_TOTAL = 8 * 1024**2
MAX_MARKDOWN = 512 * 1024
MAX_IMAGE = 2 * 1024**2

_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")
_IMAGES = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".webp": (b"RIFF",),
}


def _check_components(path: str) -> None:
    for part in path.split("/"):
        if not _COMPONENT.fullmatch(part) or part.endswith("."):
            raise ValueError("expected a portable relative documentation path with ASCII names")
        if DEVICE.fullmatch(part.partition(".")[0]):
            raise ValueError(f"reserved Windows device name: {part}")


def validate_path(value: str, *, directory: bool = False) -> str:
    """Return a portable path for lookup. Keep the publisher's spelling in the manifest."""
    if not isinstance(value, str):
        raise ValueError("expected a documentation path string")
    path = value.removesuffix("/") if directory else value
    if not 1 <= len(path) <= 240 or path.count("/") >= MAX_PARTS:
        raise ValueError("expected a relative documentation path of 1–240 characters, ≤12 parts")
    _check_components(path)
    if not directory and not path.endswith((".md", *_IMAGES)):
        raise ValueError(f"{path}: expected .md, .png, .jpg, .jpeg, .gif or .webp")
    return path


def _check_size(path: str, size: int) -> None:
    limit = MAX_MARKDOWN if path.endswith(".md") else MAX_IMAGE
    if type(size) is not int or not 0 < size <= limit:
        raise ValueError(f"{path}: expected 1–{limit} bytes")


def validate_file(path: str, data: bytes) -> None:
    """Check original bytes without rendering Markdown or decoding image pixels."""
    validate_path(path)
    _check_size(path, len(data))
    if path.endswith(".md"):
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"{path}: expected UTF-8 Markdown") from None
        if b"\0" in data:
            raise ValueError(f"{path}: NUL in Markdown")
    else:
        suffix = Path(path).suffix
        if not data.startswith(_IMAGES[suffix]) or (suffix == ".webp" and data[8:12] != b"WEBP"):
            raise ValueError(f"{path}: image signature disagrees with extension")


def _record_path(seen: dict[str, str], path: str, *, directory: bool) -> None:
    """Check every prefix, distinguishing a regular file from a directory of that name."""
    prefix = ""
    for part in path.split("/"):
        prefix += part
        key = prefix.lower()
        is_dir = directory or prefix != path
        spelling = prefix + "/" if is_dir else prefix
        if key in seen and (not is_dir or seen[key] != spelling):
            raise ValueError(f"documentation path collision: {prefix}")
        seen[key] = spelling
        prefix += "/"


def directories(manifest: Manifest) -> dict[str, str]:
    """Validate opt-ins and return plugin IDs mapped to repository-relative directories."""
    result: dict[str, str] = {}
    names: set[str] = set()
    paths: dict[str, str] = {}
    for plugin in manifest.get("plugins", []):
        if "docsDir" not in plugin:
            continue
        name = plugin["name"]
        if len(name) > 100 or len(manifest["version"]) > 100:
            raise ValueError("docsDir requires plugin name and version of at most 100 characters")
        if name.lower() in names:
            raise ValueError(f"case-insensitive docsDir plugin name collision: {name}")
        names.add(name.lower())
        try:
            path = validate_path(plugin["docsDir"], directory=True)
            _record_path(paths, path, directory=True)
        except ValueError as error:
            raise ValueError(f"{name}: docsDir: {error}") from error
        result[name] = path
    if result:
        license_id = manifest.get("license")
        authors = manifest.get("authors")
        if (
            not isinstance(license_id, str)
            or not license_id.strip()
            or not isinstance(authors, list)
            or not authors
            or not all(isinstance(author, str) and author.strip() for author in authors)
        ):
            raise ValueError("docsDir requires a non-blank license and authors")
    return result


@dataclass
class Budget:
    files: int = 0
    size: int = 0

    def add(self, path: str, size: int) -> None:
        _check_size(path, size)
        self.files += 1
        self.size += size
        if self.files > MAX_FILES or self.size > MAX_TOTAL:
            raise ValueError("documentation exceeds 128 files or 8 MiB per release")


def _page_path(path: str) -> str:
    if path == "index.md" or path.endswith("/index.md"):
        return path.removesuffix("index.md")
    return path.removesuffix(".md") + "/"


def _check_paths(name: str, paths: Collection[str]) -> None:
    inputs: dict[str, str] = {}
    routes: set[str] = set()
    for path in paths:
        _record_path(inputs, path, directory=False)
        if path.endswith(".md"):
            route = _page_path(path).lower()
            if route in routes:
                raise ValueError(f"{name}: duplicate documentation route for {path}")
            routes.add(route)
    if "index.md" not in paths:
        raise ValueError(f"{name}: docsDir must contain index.md")


def check_source_paths(name: str, paths: Collection[str]) -> None:
    """Check a guide's validated source paths and the files the website writes for them."""
    _check_paths(name, paths)
    outputs: dict[str, str] = {}
    for path in paths:
        output = _page_path(path) + "index.html" if path.endswith(".md") else path
        try:
            _check_components(output)
            _record_path(outputs, output, directory=False)
        except ValueError as error:
            raise ValueError(f"{name}: {path}: invalid output path {output}: {error}") from error


def _check_files(name: str, files: list[DocsFile]) -> None:
    previous = ""
    for file in files:
        if not isinstance(file, dict) or file.keys() != {"path", "size", "sha256"}:
            raise ValueError(f"{name}: expected path, size and sha256 for each documentation file")
        path = validate_path(file["path"])
        if not isinstance(file["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", file["sha256"]):
            raise ValueError(f"{name}: invalid SHA-256 for {path}")
        if path <= previous:
            raise ValueError(f"{name}: docs files must be in strictly increasing ASCII path order")
        previous = path
    _check_paths(name, [file["path"] for file in files])


def _check_overlaps(roots: dict[str, str], plugins: dict[str, PluginDocs]) -> None:
    """A shared or nested directory must have one inventory at the source commit."""
    for parent, root in roots.items():
        for child, path in roots.items():
            if parent == child or not (path + "/").startswith(root + "/"):
                continue
            prefix = (path + "/").removeprefix(root + "/")
            subtree: list[DocsFile] = [
                {**file, "path": file["path"].removeprefix(prefix)}
                for file in plugins[parent]["files"]
                if file["path"].startswith(prefix)
            ]
            if subtree != plugins[child]["files"]:
                raise ValueError(f"{parent} and {child}: conflicting docs evidence for {path}")


def check_docs(release: Release) -> None:
    """Bind reviewed file inventories to the exact opt-ins and peeled metadata commit."""
    expected = directories(release["manifest"])
    if not expected and "docs" not in release:
        return
    docs = release.get("docs")
    if not isinstance(docs, dict) or docs.keys() != {"sourceCommit", "plugins"}:
        raise ValueError("expected docs evidence with sourceCommit and plugins")
    plugins = docs["plugins"]
    if not expected or not isinstance(plugins, dict) or plugins.keys() != expected.keys():
        raise ValueError("docs evidence must match exactly the plugins with docsDir")
    commit = docs["sourceCommit"]
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("invalid docs sourceCommit")
    metadata = release["metadata"]
    if "assetId" not in metadata and metadata["commit"] != commit:
        raise ValueError("docs sourceCommit must match the tagged manifest commit")
    budget = Budget()
    for name, plugin in plugins.items():
        if (
            not isinstance(plugin, dict)
            or plugin.keys() != {"files"}
            or not isinstance(plugin["files"], list)
        ):
            raise ValueError(f"{name}: expected docs evidence with a files array")
        files = plugin["files"]
        if len(files) + budget.files > MAX_FILES:
            raise ValueError("documentation exceeds 128 files per release")
        _check_files(name, files)
        for file in files:
            budget.add(file["path"], file["size"])
    _check_overlaps(expected, plugins)


def _local_files(root: Path, directory: Path, budget: Budget) -> Iterator[DocsFile]:
    with os.scandir(directory) as entries:
        for entry in entries:
            file = Path(entry.path)
            path = file.relative_to(root).as_posix()
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                validate_path(path, directory=True)
                yield from _local_files(root, file, budget)
                continue
            validate_path(path)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"{path}: expected a regular documentation file")
            budget.add(path, info.st_size)
            with file.open("rb") as stream:
                data = stream.read(info.st_size + 1)
            if len(data) != info.st_size:
                raise ValueError(f"{path}: file size changed during preflight")
            validate_file(path, data)
            yield {"path": path, "size": len(data), "sha256": sha256(data).hexdigest()}


def preflight(manifest: Manifest, root: Path) -> dict[str, PluginDocs]:
    """Check a publisher working tree without running Git or any publisher code."""
    declared = directories(manifest)
    if declared and root.is_symlink():
        raise ValueError("expected a publisher source root without symlinks")
    budget = Budget()
    result: dict[str, PluginDocs] = {}
    for name, path in declared.items():
        directory = root
        for part in path.split("/"):
            directory /= part
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError(f"{name}: missing or unsafe docsDir: {path}")
            if os.path.lexists(directory / ".git"):
                raise ValueError(f"{name}: docsDir crosses a nested repository: {path}")
        files = sorted(_local_files(directory, directory, budget), key=lambda file: file["path"])
        check_source_paths(name, [file["path"] for file in files])
        result[name] = {"files": files}
    return result
