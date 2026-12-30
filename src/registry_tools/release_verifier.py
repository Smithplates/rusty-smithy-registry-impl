"""Build one v1 candidate from a published GitHub release. Never execute assets."""

import json
import re
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from hashlib import sha1, sha256
from http.client import HTTPException, HTTPSConnection, IncompleteRead
from typing import NotRequired, Protocol, TypedDict, cast, overload
from urllib.parse import quote, urlsplit

from . import contracts
from .models import Manifest, Package, Packages, Proof, Release, Request, Tagged, Upload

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
MAX_ASSET = 256 * 1024**2
MAX_TOTAL = 512 * 1024**2
CHUNK = 64 * 1024
TIMEOUT = 15
OCTETS = "application/octet-stream"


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
        _, raw, headers = self.get(path, accept="application/vnd.github+json", limit=MAX_JSON)
        data: object = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=contracts.unique_object,
            parse_constant=contracts.invalid_number,
        )
        return data, headers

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


def _tagged_manifest(client: _GitHub, commit: str) -> tuple[Tagged, bytes]:
    # The contents API can follow symlinks. Require a regular root blob instead.
    revision = cast(_Commit, client.json("/git/commits/" + commit))
    if revision["sha"] != commit:
        raise ValueError("unexpected commit SHA")
    tree_id = _sha(revision["tree"]["sha"])
    tree = cast(_Tree, client.json("/git/trees/" + tree_id))
    if tree["sha"] != tree_id or tree["truncated"] is not False:
        raise ValueError("incomplete or unexpected root tree")
    matches = [entry for entry in tree["tree"] if entry["path"] == MANIFEST]
    if len(matches) != 1 or matches[0]["mode"] not in ("100644", "100755"):
        raise ValueError(f"expected one regular {MANIFEST} at the tagged root")
    blob = matches[0]
    if blob["type"] != "blob":
        raise ValueError("expected metadata blob")
    proof, raw, _ = client.get(
        "/git/blobs/" + _sha(blob["sha"]),
        accept="application/vnd.github.raw+json",
        limit=MAX_METADATA,
        expected=_positive(blob["size"]),
    )
    git_blob = sha1(f"blob {len(raw)}\0".encode("ascii"), usedforsecurity=False)
    git_blob.update(raw)
    if git_blob.hexdigest() != blob["sha"]:
        raise ValueError(f"{MANIFEST}: Git blob ID mismatch")
    return {"commit": commit, **proof}, raw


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
class _Snapshot:
    repository: str
    repository_id: int
    release_id: int
    published: str
    tip: str
    commit: str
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
    client: _GitHub, repository: str, tag: str, publisher: PublishedRelease | None
) -> _Snapshot:
    repo = cast(_Repository, client.json(""))
    canonical = repo["full_name"]
    if not canonical.isascii() or canonical.lower() != repository or repo["private"] is not False:
        raise ValueError("expected the requested public GitHub repository")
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
    if publisher is not None:
        publisher.check(repo, release, commit)
    assets = _inventory(client, release_id, release["assets"])
    return _Snapshot(
        canonical, _positive(repo["id"]), release_id, release["published_at"], tip, commit, assets
    )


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

    override = source.assets.get(MANIFEST)
    metadata: Tagged | Upload
    if override is None:
        metadata, raw = _tagged_manifest(client, source.commit)
    else:
        if override.name != MANIFEST:
            raise ValueError("incorrect metadata filename case")
        metadata, raw = override.download(client, MAX_METADATA, keep=True)
    manifest = contracts.parse("release", raw)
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

    if _snapshot(client, repository, tag, publisher) != source:
        raise ValueError("repository, tag or release changed during verification")
    release: Release = {
        "tag": tag,
        "releaseId": source.release_id,
        "publishedAt": source.published,
        "status": "active",
        "metadata": metadata,
        "manifest": manifest,
        "assets": records,
    }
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
