"""Build one v1 candidate from a published GitHub release. Never execute assets."""

import json
import re
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha1, sha256
from http.client import HTTPException, HTTPSConnection, IncompleteRead
from typing import NotRequired, Protocol, TypedDict, cast, overload
from urllib.parse import quote, urlsplit

from . import contracts, documentation
from .models import Docs, Manifest, Package, Packages, Proof, Release, Request, Tagged, Upload

API = "https://api.github.com"
CDNS = {
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
}
MANIFEST = "rusty-smithy.json"
MAX_UPLOADS = 1000
MAX_METADATA = 256 * 1024
MAX_JSON = 8 * 1024**2
# One repository root. Each required index.md pays for its docsDir ancestors;
# every other file adds at most MAX_PARTS - 1 directories under that root.
MAX_TREES = 1 + documentation.MAX_FILES * documentation.MAX_PARTS
MAX_TREE_BYTES = 16 * 1024**2
MAX_ASSET = 256 * 1024**2
MAX_TOTAL = 512 * 1024**2
CHUNK = 64 * 1024
TIMEOUT = 15
OCTETS = "application/octet-stream"
JSON = "application/vnd.github+json"


class _Reader(Protocol):
    def read(self, size: int, /) -> bytes: ...


class _Headers(Protocol):
    def items(self) -> Iterable[tuple[str, object]]: ...


class Response(_Reader, Protocol):
    @property
    def status(self) -> int: ...

    @property
    def headers(self) -> _Headers: ...


class Transport(Protocol):
    def __call__(
        self, url: str, /, *, headers: dict[str, str], timeout: int
    ) -> AbstractContextManager[Response]: ...


@contextmanager
def https_get(url: str, *, headers: Mapping[str, str], timeout: float) -> Iterator[Response]:
    """Make one GET. Redirects are handled explicitly by the caller."""
    parts = urlsplit(url)
    connection = HTTPSConnection(parts.netloc, timeout=timeout)
    try:
        connection.request(
            "GET", parts.path + ("?" + parts.query if parts.query else ""), headers=headers
        )
        with connection.getresponse() as response:
            yield response
    finally:
        connection.close()


_Fields = dict[str, list[str]]


def _response_headers(headers: _Headers) -> _Fields:
    # HTTPMessage.items() retains repeated fields, including separate Link lines.
    fields: _Fields = {}
    for name, value in headers.items():
        if not isinstance(value, str):
            raise TypeError("expected a string response header value")
        fields.setdefault(name.lower(), []).append(value)
    return fields


@overload
def _single_header(headers: _Fields, name: str, default: None = None) -> str | None: ...


@overload
def _single_header(headers: _Fields, name: str, default: str) -> str: ...


def _single_header(headers: _Fields, name: str, default: str | None = None) -> str | None:
    values = headers.get(name.lower(), ())
    if len(values) > 1:
        raise ValueError(f"duplicate {name}")
    return values[0] if values else default


def _content_length(headers: _Fields) -> int | None:
    length = _single_header(headers, "Content-Length")
    transfer = _single_header(headers, "Transfer-Encoding")
    if transfer is not None:
        if length is not None:
            raise ValueError("Transfer-Encoding with Content-Length")
        if transfer.lower() != "chunked":
            raise ValueError("unexpected transfer encoding")
    if _single_header(headers, "Content-Encoding", "identity").lower() != "identity":
        raise ValueError("unexpected content encoding")
    if length is None:
        return None
    if not re.fullmatch("[0-9]+", length):
        raise ValueError("invalid Content-Length")
    return int(length)


def measure(
    stream: _Reader,
    limit: int,
    *,
    length: int | None = None,
    expected: int | None = None,
    keep: bool = False,
) -> tuple[Proof, bytes]:
    """Bound and hash payload bytes from an HTTP response or a staged file."""
    if length is not None:
        if length > limit:
            raise ValueError("excessive Content-Length")
        if expected is not None and length != expected:
            raise ValueError("Content-Length disagrees with GitHub size")
        expected = length
    digest = sha256()
    size = 0
    data = bytearray()
    while chunk := stream.read(min(CHUNK, limit - size + 1)):
        size += len(chunk)
        if size > limit or (expected is not None and size > expected):
            raise ValueError("download exceeds size limit or declared size")
        digest.update(chunk)
        if keep:
            data.extend(chunk)
    # Bounded HTTPResponse.read(n) can return EOF without raising IncompleteRead.
    if length is not None and size < length:
        raise IncompleteRead(b"", length - size)
    if not size or (expected is not None and size != expected):
        raise ValueError("empty or truncated download")
    return {"size": size, "sha256": digest.hexdigest()}, bytes(data)


def _json(raw: bytes) -> object:
    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=contracts.unique_object,
        parse_constant=contracts.invalid_number,
    )


class _GitHub:
    def __init__(self, repository: str, token: str | None, transport: Transport) -> None:
        self.root = f"{API}/repos/{repository}"
        self.token = token
        self.transport = transport

    def get(
        self,
        path: str,
        *,
        accept: str,
        limit: int,
        expected: int | None = None,
        keep: bool = True,
    ) -> tuple[Proof, bytes, _Fields]:
        if expected is not None and not 0 < expected <= limit:
            raise ValueError(f"{path}: invalid size or download limit exceeded")
        for attempt in range(3):
            url = self.root + path
            try:
                for hop in range(4):
                    headers = {"Accept": accept, "User-Agent": "rusty-smithy-registry"}
                    if hop == 0:
                        headers["X-GitHub-Api-Version"] = "2026-03-10"
                        if self.token:
                            headers["Authorization"] = f"Bearer {self.token}"
                    with self.transport(url, headers=headers, timeout=TIMEOUT) as response:
                        status = response.status
                        fields = _response_headers(response.headers)
                        length = _content_length(fields)
                        if status == 200:
                            proof, raw = measure(
                                response, limit, length=length, expected=expected, keep=keep
                            )
                            return proof, raw, fields
                        if "retry-after" in fields:
                            raise ValueError(
                                f"{path or 'repository'}: GitHub HTTP {status} with Retry-After"
                            )
                        if status in (301, 302, 303, 307, 308) and accept == OCTETS:
                            url = _single_header(fields, "Location", "")
                            if re.search(r"[,\x00-\x20\x7f]", url):
                                raise ValueError("unsafe asset redirect")
                            parts = urlsplit(url)
                            if parts.scheme != "https" or parts.netloc not in CDNS:
                                raise ValueError("unsafe asset redirect")
                            continue
                        if status not in (408, 500, 502, 503, 504):
                            raise ValueError(f"{path or 'repository'}: GitHub HTTP {status}")
                        failure = f"HTTP {status}"
                        break
                else:
                    raise ValueError("too many asset redirects")
            except (OSError, HTTPException) as error:
                # Never include signed CDN URLs or headers in diagnostics.
                failure = type(error).__name__
            if attempt < 2:
                time.sleep(2**attempt)
        raise ValueError(f"{path or 'repository'}: {failure} after three attempts")

    def json_with_headers(self, path: str) -> tuple[object, _Fields]:
        _, raw, headers = self.get(path, accept=JSON, limit=MAX_JSON)
        return _json(raw), headers

    def json(self, path: str) -> object:
        data, _ = self.json_with_headers(path)
        return data


def _positive(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("expected a positive GitHub ID or size")
    return value


def _sha(value: str) -> str:
    if not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("invalid Git object SHA")
    return value


# GitHub response shapes describe the fields read at each endpoint. The checks
# below and verify_release's exception handling still apply to untrusted JSON.
class _GitObject(TypedDict):
    sha: str


class _Target(_GitObject):
    type: str


class _Ref(TypedDict):
    ref: str
    object: _Target


class _AnnotatedTag(_GitObject):
    object: _Target


class _Commit(_GitObject):
    tree: _GitObject


class _TreeEntry(_Target):
    path: str
    mode: str
    size: NotRequired[int]


class _Tree(_GitObject):
    truncated: bool
    tree: list[_TreeEntry]


def _regular_blob(entry: _TreeEntry) -> bool:
    return entry["type"] == "blob" and entry["mode"] in ("100644", "100755")


def _resolve_tag(client: _GitHub, tag: str) -> tuple[str, str]:
    ref = cast(_Ref, client.json("/git/ref/tags/" + quote(tag, safe="")))
    if ref["ref"] != "refs/tags/" + tag:
        raise ValueError("unexpected Git tag")
    obj = ref["object"]
    tip = _sha(obj["sha"])
    for _ in range(8):
        sha = _sha(obj["sha"])
        if obj["type"] == "commit":
            return tip, sha
        if obj["type"] != "tag":
            break
        annotated = cast(_AnnotatedTag, client.json("/git/tags/" + sha))
        if annotated["sha"] != sha:
            raise ValueError("unexpected annotated tag SHA")
        obj = annotated["object"]
    raise ValueError("tag did not resolve to a commit")


@dataclass(frozen=True)
class _Asset:
    name: str
    id: int
    state: str
    size: int
    digest: str | None

    def download(self, client: _GitHub, limit: int, *, keep: bool = False) -> tuple[Upload, bytes]:
        if self.state != "uploaded":
            raise ValueError(f"{self.name}: asset is not uploaded")
        path = f"/releases/assets/{self.id}"
        proof, raw, _ = client.get(path, accept=OCTETS, limit=limit, expected=self.size, keep=keep)
        if self.digest is not None and self.digest != "sha256:" + proof["sha256"]:
            raise ValueError(f"{self.name}: GitHub digest mismatch")
        return {"asset": self.name, "assetId": self.id, "url": client.root + path, **proof}, raw


_BACK_LINK = r'<[^<>]+>\s*;\s*rel\s*=\s*(?:"(?:prev|first)"|prev|first)'
_FINAL_LINKS = re.compile(rf"\s*{_BACK_LINK}(?:\s*,\s*{_BACK_LINK})*\s*", re.ASCII | re.IGNORECASE)


class _AssetRow(TypedDict):
    name: str
    id: int
    url: str
    state: str
    size: int
    digest: NotRequired[str | None]


def _paged_assets(client: _GitHub, release_id: int) -> Iterator[_AssetRow]:
    # A full final page requires one more request to confirm the inventory ends.
    for page in range(1, MAX_UPLOADS // 100 + 2):
        path = f"/releases/{release_id}/assets?per_page=100&page={page}"
        rows, headers = client.json_with_headers(path)
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError("invalid or excessive GitHub asset list")
        yield from cast(list[_AssetRow], rows)
        if len(rows) < 100:
            for value in headers.get("link", ()):
                if not _FINAL_LINKS.fullmatch(value):
                    raise ValueError("incomplete GitHub asset list")
            return


def _index_assets(client: _GitHub, rows: Iterable[_AssetRow]) -> dict[str, _Asset]:
    assets: dict[str, _Asset] = {}
    ids: set[int] = set()
    for row in rows:
        if len(assets) >= MAX_UPLOADS:
            raise ValueError("excessive GitHub asset list")
        name = row["name"]
        key = name.lower()
        asset_id = _positive(row["id"])
        if key in assets or asset_id in ids:
            raise ValueError("duplicate release asset name or ID")
        ids.add(asset_id)
        if row["url"] != f"{client.root}/releases/assets/{asset_id}":
            raise ValueError("unexpected release asset URL")
        if type(row["size"]) is not int:
            raise ValueError("invalid asset size")
        assets[key] = _Asset(name, asset_id, row["state"], row["size"], row.get("digest"))
    return assets


def _inventory(client: _GitHub, release_id: int, embedded: list[_AssetRow]) -> dict[str, _Asset]:
    if not isinstance(embedded, list):
        raise TypeError("expected an embedded GitHub asset list")
    assets = _index_assets(client, _paged_assets(client, release_id))
    for key, row in _index_assets(client, embedded).items():
        asset = assets.get(key)
        if (
            asset is None
            or asset.name != row.name
            or asset.id != row.id
            or asset.state != row.state
            or asset.size != row.size
            or (asset.digest is not None and row.digest is not None and asset.digest != row.digest)
        ):
            raise ValueError("release asset inventory changed")
        if asset.digest is None and row.digest is not None:
            assets[key] = row
    return assets


@dataclass(frozen=True)
class _Identity:
    repository: str
    repository_id: int
    release_id: int
    published: str
    commit: str


@dataclass(frozen=True)
class _Snapshot(_Identity):
    tip: str
    assets: dict[str, _Asset]


class _Repository(TypedDict):
    full_name: str
    id: int
    private: bool


class _GitHubRelease(TypedDict):
    id: int
    tag_name: str
    draft: bool
    published_at: str | None
    url: str
    assets: list[_AssetRow]


@dataclass(frozen=True)
class Publisher:
    repository: str
    repository_id: int
    owner_id: int

    def check_repository(self, repo: Mapping[str, object]) -> None:
        if (
            repo["full_name"] != self.repository
            or _positive(repo["id"]) != self.repository_id
            or _positive(cast(Mapping[str, object], repo["owner"])["id"]) != self.owner_id
            or repo["fork"] is not False
            or repo["private"] is not False
        ):
            raise ValueError("unexpected publisher")


@dataclass(frozen=True)
class PublishedRelease(Publisher):
    """Additional constraints for the opt-in publisher workflow."""

    release_id: int
    published_at: str
    commit: str
    require_immutable: bool = False

    def check(self, repo: Mapping[str, object], release: Mapping[str, object], commit: str) -> None:
        self.check_repository(repo)
        if (
            _positive(release["id"]) != self.release_id
            or release["draft"] is not False
            or (self.require_immutable and release.get("immutable") is not True)
            or not self.published_at
            or release["published_at"] != self.published_at
            or _sha(commit) != self.commit
        ):
            raise ValueError("unexpected publisher or published release")


def _snapshot(
    client: _GitHub,
    repository: str,
    tag: str,
    publisher: PublishedRelease | None,
    expected: _Identity | None = None,
) -> _Snapshot:
    repo = cast(_Repository, client.json(""))
    canonical = repo["full_name"]
    repository_id = _positive(repo["id"])
    if not canonical.isascii() or canonical.lower() != repository or repo["private"] is not False:
        raise ValueError("expected the requested public GitHub repository")
    if expected and (canonical != expected.repository or repository_id != expected.repository_id):
        raise ValueError("GitHub repository identity changed")
    client.root = f"{API}/repos/{canonical}"
    release = cast(_GitHubRelease, client.json("/releases/tags/" + quote(tag, safe="")))
    release_id = _positive(release["id"])
    if (
        release["tag_name"] != tag
        or release["draft"] is not False
        or not release["published_at"]
        or release["url"] != f"{client.root}/releases/{release_id}"
    ):
        raise ValueError("expected the exact published GitHub release")
    tip, commit = _resolve_tag(client, tag)
    if expected and (
        release_id != expected.release_id
        or release["published_at"] != expected.published
        or commit != expected.commit
    ):
        raise ValueError("GitHub release or tag commit changed")
    if publisher is not None:
        publisher.check(repo, release, commit)
    assets = _inventory(client, release_id, release["assets"])
    return _Snapshot(
        canonical, repository_id, release_id, release["published_at"], commit, tip, assets
    )


class _ReleaseFiles:
    """Read one peeled commit. Share immutable objects only within this verification."""

    def __init__(self, client: _GitHub, source: _Snapshot) -> None:
        self.client = client
        self.source = source
        self.trees: dict[str, dict[str, _TreeEntry]] = {}
        self.tree_bytes_left = MAX_TREE_BYTES
        self.blobs: dict[str, tuple[Proof, bytes]] = {}

    @cached_property
    def root(self) -> dict[str, _TreeEntry]:
        commit = self.source.commit
        revision = cast(_Commit, self.client.json("/git/commits/" + commit))
        if revision["sha"] != commit:
            raise ValueError("unexpected commit SHA")
        return self._tree(revision["tree"]["sha"])

    def _tree(self, oid: str) -> dict[str, _TreeEntry]:
        # Never request a recursive tree. Only descend along docsDir and below it.
        _sha(oid)
        if oid in self.trees:
            return self.trees[oid]
        if len(self.trees) >= MAX_TREES or not self.tree_bytes_left:
            raise ValueError("release exceeds Git tree read limits")
        _, raw, _ = self.client.get(
            "/git/trees/" + oid, accept=JSON, limit=min(MAX_JSON, self.tree_bytes_left)
        )
        self.tree_bytes_left -= len(raw)
        tree = cast(_Tree, _json(raw))
        if (
            tree["sha"] != oid
            or tree["truncated"] is not False
            or not isinstance(tree["tree"], list)
        ):
            raise ValueError("incomplete or unexpected Git tree")
        entries: dict[str, _TreeEntry] = {}
        for entry in tree["tree"]:
            name = entry["path"]
            if not isinstance(name, str) or not name or "/" in name or name in entries:
                raise ValueError("invalid or duplicate Git tree entry")
            entries[name] = entry
        self.trees[oid] = entries
        return entries

    def _blob(self, entry: _TreeEntry, limit: int) -> tuple[Proof, bytes]:
        oid = _sha(entry["sha"])
        size = _positive(entry["size"])
        if oid not in self.blobs:
            proof, raw, _ = self.client.get(
                "/git/blobs/" + oid,
                accept="application/vnd.github.raw+json",
                limit=limit,
                expected=size,
            )
            git_blob = sha1(f"blob {len(raw)}\0".encode("ascii"), usedforsecurity=False)
            git_blob.update(raw)
            if git_blob.hexdigest() != oid:
                raise ValueError(f"{entry['path']}: Git blob ID mismatch")
            self.blobs[oid] = proof, raw
        proof, raw = self.blobs[oid]
        if len(raw) != size or size > limit:
            raise ValueError(f"{entry['path']}: inconsistent Git blob size")
        return proof, raw

    def manifest(self) -> tuple[Tagged | Upload, Manifest]:
        override = self.source.assets.get(MANIFEST)
        metadata: Tagged | Upload
        if override is None:
            entry = self.root.get(MANIFEST)
            if entry is None or not _regular_blob(entry):
                raise ValueError(f"expected one regular {MANIFEST} at the tagged root")
            proof, raw = self._blob(entry, MAX_METADATA)
            metadata = {"commit": self.source.commit, **proof}
        else:
            if override.name != MANIFEST:
                raise ValueError("incorrect metadata filename case")
            metadata, raw = override.download(self.client, MAX_METADATA, keep=True)
        return metadata, contracts.parse("release", raw)

    def _directory(self, path: str) -> dict[str, _TreeEntry]:
        # The contents API can follow symlinks. Require each component to be a tree.
        entries = self.root
        for part in path.split("/"):
            entry = entries.get(part)
            if (
                entry is None
                or entry["type"] != "tree"
                or entry["mode"] != "040000"
                or any(name != part and name.casefold() == part.lower() for name in entries)
            ):
                raise ValueError(f"missing or unsafe docsDir: {path}")
            entries = self._tree(entry["sha"])
        return entries

    def _walk(
        self, entries: dict[str, _TreeEntry], prefix: str = ""
    ) -> Iterator[tuple[str, _TreeEntry]]:
        # Each branch must yield a file, even when many paths reuse a cached tree.
        if not entries:
            raise ValueError("empty documentation tree")
        for name, entry in entries.items():
            path = prefix + name
            if entry["type"] == "tree" and entry["mode"] == "040000":
                documentation.validate_path(path, directory=True)
                yield from self._walk(self._tree(entry["sha"]), path + "/")
            elif _regular_blob(entry):
                yield documentation.validate_path(path), entry
            else:
                raise ValueError(f"{path!r}: expected a regular documentation file or directory")

    def docs(
        self, manifest: Manifest, approved: Docs | None = None
    ) -> tuple[Docs, dict[str, dict[str, bytes]]]:
        # Check every path and declared size before fetching any guide blobs.
        budget = documentation.Budget()
        inventory: dict[str, dict[str, _TreeEntry]] = {}
        for name, root in documentation.directories(manifest).items():
            entries = self._directory(root)
            if "index.md" not in entries or not _regular_blob(entries["index.md"]):
                raise ValueError(f"{name}: docsDir must contain index.md")
            files: dict[str, _TreeEntry] = {}
            for path, entry in self._walk(entries):
                budget.add(path, entry["size"])
                files[path] = entry
            documentation.check_source_paths(name, files)
            if approved is not None:
                records = approved["plugins"][name]["files"]
                expected = {f["path"]: f["size"] for f in records}
                if expected != {path: entry["size"] for path, entry in files.items()}:
                    raise ValueError(f"{name}: documentation inventory changed")
            inventory[name] = files

        docs: Docs = {"sourceCommit": self.source.commit, "plugins": {}}
        contents: dict[str, dict[str, bytes]] = {}
        for name, files in inventory.items():
            docs["plugins"][name] = {"files": []}
            contents[name] = {}
            for path, entry in sorted(files.items()):
                proof, raw = self._blob(entry, entry["size"])
                documentation.validate_file(path, raw)
                docs["plugins"][name]["files"].append({"path": path, **proof})
                contents[name][path] = raw
        if approved is not None and docs != approved:
            raise ValueError("documentation differs from approved evidence")
        return docs, contents


def check_push(
    publisher: Publisher,
    tag: str,
    commit: str,
    after: str,
    token: str,
    *,
    transport: Transport = https_get,
) -> str:
    """A push can report an annotated object or its peeled commit."""
    client = _GitHub(publisher.repository, token, transport)
    publisher.check_repository(cast(_Repository, client.json("")))
    tip, peeled = _resolve_tag(client, tag)
    if peeled != commit or after not in (tip, peeled):
        raise ValueError("unexpected tag target")
    return tip


def _measure_uploads(
    client: _GitHub, assets: dict[str, _Asset], expected: dict[str, Proof]
) -> None:
    if {asset.name for asset in assets.values()} != expected.keys():
        raise ValueError("unexpected release upload set")
    for asset in assets.values():
        proof = expected[asset.name]
        upload, _ = asset.download(client, proof["size"])
        if upload["size"] != proof["size"] or upload["sha256"] != proof["sha256"]:
            raise ValueError("published bytes differ from staged bytes")


def check_draft(
    publisher: Publisher, tag: str, release_id: int, expected: dict[str, Proof], token: str
) -> None:
    """Read the new draft by ID. Never publish a different or incomplete upload."""
    client = _GitHub(publisher.repository, token, https_get)
    path = f"/releases/{release_id}"

    def inventory() -> dict[str, _Asset]:
        draft = cast(_GitHubRelease, client.json(path))
        if (
            _positive(draft["id"]) != release_id
            or draft["url"] != client.root + path
            or draft["tag_name"] != tag
            or draft["draft"] is not True
            or draft["published_at"] is not None
        ):
            raise ValueError("unexpected draft release")
        return _inventory(client, release_id, draft["assets"])

    assets = inventory()
    _measure_uploads(client, assets, expected)
    if inventory() != assets:
        raise ValueError("draft changed while checking uploads")


def confirm_uploads(
    publisher: Publisher,
    tag: str,
    commit: str,
    tip: str,
    release_id: int,
    expected: dict[str, Proof],
    token: str,
) -> PublishedRelease:
    """Remeasure all published files, including any non-registry downloads."""
    client = _GitHub(publisher.repository, token, https_get)
    key = publisher.repository.lower()
    snapshot = _snapshot(client, key, tag, None)
    if (
        snapshot.repository != publisher.repository
        or snapshot.repository_id != publisher.repository_id
        or snapshot.commit != commit
        or snapshot.tip != tip
        or snapshot.release_id != release_id
    ):
        raise ValueError("unexpected release identity or tag")
    _measure_uploads(client, snapshot.assets, expected)
    result = PublishedRelease(
        publisher.repository,
        publisher.repository_id,
        publisher.owner_id,
        snapshot.release_id,
        snapshot.published,
        commit,
        require_immutable=True,
    )
    if _snapshot(client, key, tag, result) != snapshot:
        raise ValueError("release changed while checking published bytes")
    return result


def verify_move(
    package: Package, *, token: str | None = None, transport: Transport = https_get
) -> None:
    """Confirm both GitHub lookups, even if every release has been withdrawn."""
    name = package["repository"]
    repo_id = package["repositoryId"]
    client = _GitHub(name, token, transport)
    for root in (client.root, f"{API}/repositories/{repo_id}"):
        client.root = root
        repo = cast(_Repository, client.json(""))
        if (
            not isinstance(repo, dict)
            or repo.get("full_name") != name
            or repo.get("private") is not False
            or _positive(repo.get("id")) != repo_id
        ):
            raise ValueError("repository move disagrees with GitHub")


def check_dependencies(
    manifest: Manifest, packages: Packages, former_names: Mapping[str, str] | None = None
) -> None:
    """Require selectable prerequisites in a validated snapshot."""
    for dependency in manifest.get("dependencies", []):
        key, required = contracts.coordinate(dependency)
        if former_names:
            key = former_names.get(key, key)
        package = packages.get(key)
        if (
            not package
            or package["repository"].lower() != key
            or not any(
                item["tag"] == required and item["status"] in ("active", "deprecated")
                for item in package["releases"]
            )
        ):
            raise ValueError(f"unavailable dependency: {key}:{required}")


def _verify(
    client: _GitHub,
    repository: str,
    tag: str,
    packages: Packages,
    former_names: Mapping[str, str] | None,
    publisher: PublishedRelease | None,
) -> Package:
    source = _snapshot(client, repository, tag, publisher)
    for key, package in packages.items():
        if (key == repository) != (package["repositoryId"] == source.repository_id):
            raise ValueError("repository identity conflicts with the catalog")

    files = _ReleaseFiles(client, source)
    metadata, manifest = files.manifest()
    expected = contracts.advertised_assets(manifest, repository)
    check_dependencies(manifest, packages, former_names)

    records: list[Upload] = []
    remaining = MAX_TOTAL
    for name, digest in expected.items():
        asset = source.assets.get(name.lower())
        if not asset or asset.name != name:
            raise ValueError(f"missing exact release asset: {name}")
        record, _ = asset.download(client, min(MAX_ASSET, remaining))
        if record["sha256"] != digest:
            raise ValueError(f"{name}: manifest SHA-256 mismatch")
        remaining -= record["size"]
        records.append(record)

    release: Release = {
        "tag": tag,
        "releaseId": source.release_id,
        "publishedAt": source.published,
        "status": "active",
        "metadata": metadata,
        "manifest": manifest,
        "assets": records,
    }
    docs, _ = files.docs(manifest)
    if docs["plugins"]:
        release["docs"] = docs
    if _snapshot(client, repository, tag, publisher, source) != source:
        raise ValueError("repository, tag or release changed during verification")
    candidate: Package = {
        "schemaVersion": 1,
        "repository": source.repository,
        "repositoryId": source.repository_id,
        "releases": [release],
    }
    contracts.validate("package", candidate)
    return candidate


def verify_release(
    request: Request,
    packages: Packages,
    *,
    token: str | None = None,
    transport: Transport = https_get,
    former_names: Mapping[str, str] | None = None,
    publisher: PublishedRelease | None = None,
) -> Package:
    """Verify a v1 request against validated packages keyed by lowercase owner/repo.

    Only supply verified former names for rechecking already approved manifests.
    A PublishedRelease binds both remote snapshots to a publisher event.
    Return a one-release package. Raise ValueError on failure; never update history.
    """
    try:
        contracts.validate("request", request)
        repository = request["repository"].lower()
        return _verify(
            _GitHub(repository, token, transport),
            repository,
            request["tag"],
            packages,
            former_names,
            publisher,
        )
    except (KeyError, TypeError, AttributeError, RecursionError) as error:
        raise ValueError("invalid or incomplete GitHub response or document") from error


def fetch_docs(
    repository: str,
    repository_id: int,
    release: Release,
    *,
    token: str | None = None,
    transport: Transport = https_get,
) -> dict[str, dict[str, bytes]]:
    """Recheck a reviewed release under its current canonical repository name.

    Return original bytes by plugin ID and docs-relative path, or {} without opt-ins.
    The caller selects eligible releases from approved registry history.
    """
    try:
        package: Package = {
            "schemaVersion": 1,
            "repository": repository,
            "repositoryId": repository_id,
            "releases": [release],
        }
        contracts.validate("package", package)
        if "docs" not in release:
            return {}
        approved = release["docs"]
        identity = _Identity(
            repository,
            repository_id,
            release["releaseId"],
            release["publishedAt"],
            approved["sourceCommit"],
        )
        client = _GitHub(repository, token, transport)
        key, tag = repository.lower(), release["tag"]
        source = _snapshot(client, key, tag, None, identity)
        if (MANIFEST in source.assets) != ("assetId" in release["metadata"]):
            raise ValueError("release manifest provenance changed")
        # Bind release uploads by identity without downloading executable or model payloads.
        for upload in contracts.uploads(release):
            asset = source.assets.get(upload["asset"].lower())
            if (
                asset is None
                or asset.name != upload["asset"]
                or asset.id != upload["assetId"]
                or asset.size != upload["size"]
                or asset.state != "uploaded"
                or (asset.digest is not None and asset.digest != "sha256:" + upload["sha256"])
            ):
                raise ValueError(f"{upload['asset']}: release upload changed")
        files = _ReleaseFiles(client, source)
        metadata, manifest = files.manifest()
        if metadata != release["metadata"] or manifest != release["manifest"]:
            raise ValueError("release manifest changed")
        _, contents = files.docs(manifest, approved)
        if _snapshot(client, key, tag, None, source) != source:
            raise ValueError("repository, tag or release changed during verification")
        return contents
    except (KeyError, TypeError, AttributeError, RecursionError) as error:
        raise ValueError("invalid or incomplete GitHub response or document") from error
