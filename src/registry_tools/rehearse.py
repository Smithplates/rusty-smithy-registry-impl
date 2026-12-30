"""Prepare a disposable 0.1.0 catalog from ROOT/releases/Smithplates/<repo>/."""

import argparse
import os
import shutil
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from graphlib import TopologicalSorter
from io import BytesIO
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO
from urllib.parse import quote

from . import contracts, indexes, publisher, registration, validation
from . import release_verifier as verifier
from .models import Proof, Request

TAG = "v0.1.0"
OUTPUTS = ("requests", "registry", "plugin_db")


class LocalReleases:
    """Answer verifier GETs from synthetic identities and the original upload files."""

    def __init__(self) -> None:
        self.routes: dict[str, object] = {}
        self.ids = count(1)

    def add(
        self, repository: str, directory: Path, proofs: dict[str, Proof], tag: str = TAG
    ) -> None:
        root = f"{verifier.API}/repos/{repository}"
        encoded = quote(tag, safe="")
        repo_id, release_id = next(self.ids), next(self.ids)
        repo = {"id": repo_id, "full_name": repository, "private": False}
        self.routes[root.lower()] = self.routes[root] = repo
        self.routes[f"{root}/git/ref/tags/{encoded}"] = {
            "ref": f"refs/tags/{tag}",
            "object": {"type": "commit", "sha": f"{repo_id:040x}"},
        }
        assets = []
        for name, proof in sorted(proofs.items()):
            asset_id = next(self.ids)
            url = f"{root}/releases/assets/{asset_id}"
            self.routes[url] = directory / name
            assets.append(
                {
                    "id": asset_id,
                    "name": name,
                    "url": url,
                    "state": "uploaded",
                    "size": proof["size"],
                    "digest": "sha256:" + proof["sha256"],
                }
            )
        release = f"{root}/releases/{release_id}"
        self.routes[f"{root}/releases/tags/{encoded}"] = {
            "id": release_id,
            "url": release,
            "tag_name": tag,
            "draft": False,
            "published_at": "2000-01-01T00:00:00Z",
            "assets": assets,
        }
        # The verifier requests a final empty page after a full last page.
        for start in range(0, len(assets) + 1, 100):
            page = start // 100 + 1
            self.routes[f"{release}/assets?per_page=100&page={page}"] = assets[start : start + 100]

    @contextmanager
    def __call__(
        self, url: str, *, headers: Mapping[str, str], timeout: float
    ) -> Iterator[verifier.Response]:
        route = self.routes.get(url)
        if route is None:
            raise ValueError("unexpected request outside the staged releases")
        stream: BinaryIO
        if isinstance(route, Path):
            if route.is_symlink() or not route.is_file():
                raise ValueError("expected a regular staged upload")
            stream = route.open("rb")
        else:
            stream = BytesIO(indexes.encode(route))
        with stream:
            yield LocalResponse(stream)


class LocalResponse:
    status = 200

    def __init__(self, stream: BinaryIO) -> None:
        self.headers: dict[str, str] = {}
        self.stream = stream

    def read(self, n: int = -1) -> bytes:
        return self.stream.read(n)


def plan(root: Path, tags: Iterable[str] = ()) -> Iterator[tuple[Path, Request, Proof]]:
    overrides: dict[str, str] = {}
    for value in tags:
        repository, _, tag = value.partition(":")
        key, tag = contracts.coordinate(publisher.request(repository, tag))
        if key in overrides:
            raise ValueError(f"duplicate tag override: {repository}")
        overrides[key] = tag

    releases = root / "releases"
    owner = releases / "Smithplates"
    for folder in (releases, owner):
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError(f"expected a staging directory: {folder}")
    staged = {}
    graph: TopologicalSorter[tuple[str, str]] = TopologicalSorter()
    for directory in sorted(owner.iterdir(), key=lambda d: d.name.lower()):
        repository = f"{owner.name}/{directory.name}"
        try:
            request = publisher.request(repository, overrides.get(repository.lower(), TAG))
            manifest, _, metadata = publisher.read_stage(directory)
        except ValueError as error:
            raise ValueError(f"{repository}: {error}") from error
        coordinate = contracts.coordinate(request)
        if coordinate in staged:
            raise ValueError(f"duplicate repository: {repository}")
        if manifest["version"] != "0.1.0":
            raise ValueError(f"{repository}: expected rehearsal version 0.1.0")
        staged[coordinate] = directory, request, metadata
        graph.add(coordinate, *(contracts.coordinate(d) for d in manifest.get("dependencies", [])))
    if not staged:
        raise ValueError("stage at least one package")
    unknown = overrides.keys() - {key for key, _ in staged}
    if unknown:
        raise ValueError("tag override for unstaged repository: " + ", ".join(sorted(unknown)))
    for coordinate in graph.static_order():
        if coordinate not in staged:
            raise ValueError("unavailable dependency: " + ":".join(coordinate))
        yield staged[coordinate]


def build(root: Path, work: Path, tags: Iterable[str] = ()) -> Path:
    before = work / "empty"
    (before / "registry").mkdir(parents=True)
    indexes.update(before, check=False)
    releases = LocalReleases()
    for number, (directory, request, metadata) in enumerate(plan(root, tags), 1):
        repository = request["repository"]
        key, _ = contracts.coordinate(request)
        path = work / "requests" / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(indexes.encode(request))
        after = work / str(number)
        try:
            packages = indexes.load_packages(before / "registry")
            proofs = publisher.check_stage(directory, repository, packages)
            if proofs[verifier.MANIFEST] != metadata:
                raise ValueError("manifest changed during rehearsal")
            releases.add(repository, directory, proofs, request["tag"])
            registration.prepare(
                before,
                after,
                contracts.parse("request", path.read_bytes()),
                transport=releases,
            )
        except ValueError as error:
            raise ValueError(f"{repository}: {error}") from error
        shutil.rmtree(before)
        before = after
    (work / "requests").rename(before / "requests")
    return before


def contents(directory: Path) -> dict[str, bytes]:
    return {p.relative_to(directory).as_posix(): p.read_bytes() for p in indexes.files(directory)}


def rehearse(root: Path, tags: Iterable[str] = ()) -> None:
    if root.is_symlink() or not root.is_dir() or root.resolve().is_relative_to(publisher.ROOT):
        raise ValueError("use a disposable directory outside the registry checkout")
    for entry in root.iterdir():
        if entry.name.casefold() in (".git", "history"):
            raise ValueError("use a disposable directory without Git or registry history")
        if entry.name.casefold() in OUTPUTS and entry.name not in OUTPUTS:
            raise ValueError(f"unexpected output spelling: {entry.name}")
    with TemporaryDirectory(dir=root, prefix=".rehearse-") as tmp:
        ready = build(root, Path(tmp), tags)
        if any(os.path.lexists(root / name) for name in OUTPUTS):
            # A retry must never replace reviewed bytes or undo a withdrawal.
            validation.validate_transition(root, ready)
            for name in OUTPUTS:
                if contents(root / name) != contents(ready / name):
                    raise ValueError(f"existing {name} differs; use a fresh directory")
            return

        try:
            for name in OUTPUTS:
                (ready / name).rename(root / name)
        except BaseException:
            for name in reversed(OUTPUTS):
                if not (ready / name).exists():
                    (root / name).rename(ready / name)
            raise


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--tag",
        action="append",
        default=[],
        metavar="OWNER/REPO:TAG",
        help=f"Override the exact tag for one staged repository (repeatable; default {TAG}).",
    )
    cli.add_argument("root", type=Path, metavar="ROOT")
    args = cli.parse_args()
    try:
        rehearse(args.root, args.tag)
    except (ValueError, OSError, RecursionError) as error:
        cli.error(str(error))
