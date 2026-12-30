"""Offline checks for v1 publisher and registry documents."""

import argparse
import json
import re
from collections.abc import Iterator
from datetime import datetime
from functools import cache
from hashlib import sha256
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from typing import Literal, Never, cast, overload
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import ObjectSchema, SchemaRegistry

from . import ROOT
from .models import Aliases, Asset, Coordinate, Manifest, Package, Release, Request, Search, Upload

Document = Manifest | Package | Request | Aliases | Search

DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", re.ASCII | re.IGNORECASE)
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII | re.IGNORECASE)


@cache
def validators() -> dict[str, Draft202012Validator]:
    schemas: dict[str, ObjectSchema] = {}
    registry: SchemaRegistry = Registry()
    for path in (ROOT / "schemas/v1").glob("*.schema.json"):
        schema = json.loads(path.read_bytes())
        Draft202012Validator.check_schema(schema)
        registry = registry.with_resource(schema["$id"], Resource.from_contents(schema))
        schemas[path.name.split(".")[0]] = schema
    if not schemas:
        raise ValueError("run from the registry checkout containing schemas/v1")
    return {
        kind: Draft202012Validator(schema, registry=registry)
        for kind, schema in schemas.items()
        if kind != "common"
    }


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def invalid_number(token: str | float) -> Never:
    raise ValueError(f"expected an integer, got {token!r}")


def check_strings(value: object) -> None:
    if isinstance(value, str):
        value.encode("utf-8")  # Reject unpaired surrogate escapes.
        if not value.isprintable():
            raise ValueError("non-printable character in text")
    elif isinstance(value, dict):
        for key, item in value.items():
            check_strings(key)
            check_strings(item)
    elif isinstance(value, list):
        for item in value:
            check_strings(item)
    elif isinstance(value, float):
        invalid_number(value)


def repository_key(repository: str) -> str:
    repository = repository.lower()
    owner, name = repository.split("/")
    if (
        owner.endswith("-")
        or "--" in owner
        or name in (".", "..")
        or name.endswith(".git")
        or DEVICE.fullmatch(owner)
        or DEVICE.fullmatch(name.split(".")[0])
    ):
        raise ValueError("invalid repository")
    return repository


def validate_repository(repository: str) -> str:
    """Validate a publisher repository before a release tag exists."""
    check_strings(repository)
    request = validators()["request"]
    schema = cast(ObjectSchema, request.schema)["properties"]["repository"]
    if not request.evolve(schema=schema).is_valid(repository):
        raise ValueError("invalid repository")
    return repository_key(repository)


def is_version_range(tag: str) -> bool:
    # Skip package prefixes. Wildcard text in prerelease or build metadata is literal.
    release, plus, metadata = tag.lower().partition("+")
    parts = release.split("-")
    for index, part in enumerate(parts):
        is_last = index == len(parts) - 1
        core = part.removeprefix("v")
        components = core.split(".")
        if is_last and plus and not metadata and all(n.isdigit() for n in components):
            return True
        major, *rest = components
        if rest:
            if major.isdigit():
                return "x" in rest or (is_last and bool(plus) and core.endswith("."))
            if major == "x" and all(n.isdigit() or n == "x" for n in rest):
                return True
        elif is_last and major == "x":
            return True
    return False


def coordinate(record: Coordinate) -> tuple[str, str]:
    repository = repository_key(record["repository"])
    tag = record["tag"]
    if (
        tag.lower() == "latest"
        or ".." in tag
        or tag.endswith((".", ".lock"))
        or is_version_range(tag)
    ):
        raise ValueError("expected an exact release tag")
    return repository, tag


def valid_host(host: str | None) -> bool:
    if not host or "%" in host:
        return False
    if ":" in host:
        IPv6Address(host)
        return True
    name = host.encode("idna").decode("ascii").removesuffix(".")
    if name.rsplit(".", 1)[-1].isdigit():
        IPv4Address(name)
        return True
    return len(name) <= 253 and all(DNS_LABEL.fullmatch(part) for part in name.split("."))


def check_plugin_name(name: str) -> None:
    if name.endswith(".") or DEVICE.fullmatch(name.split(".")[0]):
        raise ValueError(f"invalid plugin directory: {name}")


def advertised_assets(manifest: Manifest, repository: str | None = None) -> dict[str, str]:
    """Index declarations, allowing two commands to use the same executable."""
    if "documentation" in manifest:
        url = urlsplit(manifest["documentation"])
        if (
            not valid_host(url.hostname)
            or url.username is not None
            or url.port == 0
            or url.netloc.endswith(":")
            or "\\" in url.netloc
        ):
            raise ValueError("expected an HTTPS documentation URL with a valid host and port")

    dependencies: set[str] = set()
    for dependency in manifest.get("dependencies", []):
        repo, _ = coordinate(dependency)
        if repository is not None and repo == repository.lower():
            raise ValueError(f"self-dependency on {repo}")
        if repo in dependencies:
            raise ValueError(f"multiple dependencies on {repo}")
        dependencies.add(repo)

    assets: dict[str, str] = {}
    models: set[str] = set()
    names: set[str] = set()

    def declare(record: Asset) -> None:
        name = record["asset"]
        if (
            name.lower() == "rusty-smithy.json"
            or name.endswith(".")
            or DEVICE.fullmatch(name.split(".")[0])
        ):
            raise ValueError(f"reserved asset name: {name}")
        if name in models or assets.setdefault(name, record["sha256"]) != record["sha256"]:
            raise ValueError(f"conflicting asset: {name}")

    for model in manifest.get("models", []):
        declare(model)
        models.add(model["asset"])
    for plugin in manifest.get("plugins", []):
        name = plugin["name"]
        check_plugin_name(name)
        for order in (plugin.get("before", []), plugin.get("after", [])):
            for plugin_id in order:
                for component in plugin_id.split("::"):
                    check_plugin_name(component)
        if name in names:
            raise ValueError(f"duplicate plugin: {name}")
        names.add(name)
        for target in plugin["targets"].values():
            declare(target)
    if len({name.lower() for name in assets}) != len(assets):
        raise ValueError("case-insensitive asset collision")
    return assets


def uploads(release: Release) -> Iterator[Upload]:
    yield from release["assets"]
    metadata = release["metadata"]
    if "assetId" in metadata:
        yield cast(Upload, metadata)


def check_package(package: Package) -> None:
    repo = package["repository"]
    tags: set[str] = set()
    versions: set[str] = set()
    releases: set[int] = set()
    asset_ids: set[int] = set()
    for release in package["releases"]:
        _, tag = coordinate({"repository": repo, "tag": release["tag"]})
        manifest = release["manifest"]
        version = manifest["version"]
        if tag in tags or version in versions or release["releaseId"] in releases:
            raise ValueError("duplicate tag, package version or release ID")
        tags.add(tag)
        versions.add(version)
        releases.add(release["releaseId"])
        datetime.fromisoformat(release["publishedAt"])
        expected = advertised_assets(manifest, repo)
        records = release["assets"]
        if len(records) != len(expected) or {a["asset"]: a["sha256"] for a in records} != expected:
            raise ValueError("verified assets must match the manifest exactly")
        for asset in uploads(release):
            asset_id = asset["assetId"]
            if asset_id in asset_ids:
                raise ValueError(f"duplicate asset ID: {asset_id}")
            asset_ids.add(asset_id)
            if asset["url"] != f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}":
                raise ValueError("asset URL disagrees with repository or asset ID")


def check_search(index: Search) -> None:
    repositories: dict[int, str] = {}
    ids: dict[str, int] = {}
    tags: set[tuple[str, str]] = set()
    versions: set[tuple[str, str]] = set()
    for entry in index["releases"]:
        datetime.fromisoformat(entry["publishedAt"])
        for plugin in entry["plugins"]:
            check_plugin_name(plugin)
        repo, tag = coordinate(entry)
        repo_id = entry["repositoryId"]
        if (
            ids.setdefault(repo, repo_id) != repo_id
            or repositories.setdefault(repo_id, repo) != repo
        ):
            raise ValueError(f"conflicting repository identity: {repo}")
        version = entry["version"]
        if (repo, tag) in tags or (repo, version) in versions:
            raise ValueError(f"duplicate search result: {repo}:{tag} ({version})")
        tags.add((repo, tag))
        versions.add((repo, version))


@overload
def parse(kind: Literal["release"], raw: bytes) -> Manifest: ...


@overload
def parse(kind: Literal["package"], raw: bytes) -> Package: ...


@overload
def parse(kind: Literal["request"], raw: bytes) -> Request: ...


@overload
def parse(kind: Literal["aliases"], raw: bytes) -> Aliases: ...


@overload
def parse(kind: Literal["search"], raw: bytes) -> Search: ...


def parse(kind: str, raw: bytes) -> Document:
    data: object = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=unique_object,
        parse_float=invalid_number,
        parse_constant=invalid_number,
    )
    validate(kind, data)
    return cast(Document, data)


def validate(kind: str, data: object) -> None:
    """Apply the same contract to a decoded or edited JSON document."""
    check_strings(data)
    try:
        validators()[kind].validate(data)
    except ValidationError as error:
        raise ValueError(f"{error.json_path}: {error.message}") from error

    if kind == "request":
        coordinate(cast(Request, data))
    elif kind == "release":
        advertised_assets(cast(Manifest, data))
    elif kind == "package":
        check_package(cast(Package, data))
    elif kind == "search":
        check_search(cast(Search, data))
    elif kind == "aliases":
        for name in cast(Aliases, data)["aliases"]:
            if name != repository_key(name):
                raise ValueError(f"expected lowercase alias: {name}")


def verify_metadata(release: Release, *, uploaded: bytes | None, tagged: bytes | None) -> None:
    """Check the reviewed manifest against the selected original bytes."""
    proof = release["metadata"]
    if (uploaded is not None) != ("assetId" in proof):
        raise ValueError("incorrect metadata provenance")
    raw = uploaded if uploaded is not None else tagged
    if raw is None:
        raise ValueError("missing rusty-smithy.json")
    if len(raw) != proof["size"] or sha256(raw).hexdigest() != proof["sha256"]:
        raise ValueError("manifest size or digest mismatch")
    if parse("release", raw) != release["manifest"]:
        raise ValueError("reviewed manifest differs from selected metadata")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("kind", choices=sorted(validators()))
    cli.add_argument("file", type=Path)
    args = cli.parse_args()
    try:
        parse(args.kind, args.file.read_bytes())
    except (ValueError, OSError) as error:
        cli.error(str(error))
