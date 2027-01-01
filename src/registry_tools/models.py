"""Validated v1 documents. Parse external bytes with registry_tools.contracts."""

from typing import Literal, NotRequired, TypedDict


class Coordinate(TypedDict):
    repository: str
    tag: str


class Request(Coordinate):
    schemaVersion: Literal[1]
    action: Literal["add-release"]


class Asset(TypedDict):
    asset: str
    sha256: str


class Plugin(TypedDict):
    name: str
    protocol: Literal["smithy-run-v1"]
    args: list[str]
    targets: dict[str, Asset]
    docsDir: NotRequired[str]
    before: NotRequired[list[str]]
    after: NotRequired[list[str]]


class Description(TypedDict):
    name: str
    authors: list[str]
    description: str
    version: str
    minimumCliVersion: NotRequired[str]


class Manifest(Description):
    schemaVersion: Literal[1]
    license: NotRequired[str]
    documentation: NotRequired[str]
    keywords: NotRequired[list[str]]
    languages: NotRequired[list[str]]
    dependencies: NotRequired[list[Coordinate]]
    models: NotRequired[list[Asset]]
    plugins: NotRequired[list[Plugin]]


class Proof(TypedDict):
    size: int
    sha256: str


class Tagged(Proof):
    commit: str


class Upload(Proof):
    asset: str
    assetId: int
    url: str


class DocsFile(Proof):
    path: str


class PluginDocs(TypedDict):
    files: list[DocsFile]


class Docs(TypedDict):
    sourceCommit: str
    plugins: dict[str, PluginDocs]


Status = Literal["active", "deprecated", "withdrawn"]


class Release(TypedDict):
    tag: str
    releaseId: int
    publishedAt: str
    status: Status
    advisory: NotRequired[str]
    releaseNotes: NotRequired[str]
    manifest: Manifest
    metadata: Tagged | Upload
    assets: list[Upload]
    docs: NotRequired[Docs]


class Package(TypedDict):
    schemaVersion: Literal[1]
    repository: str
    repositoryId: int
    releases: list[Release]


Packages = dict[str, Package]


class Aliases(TypedDict):
    schemaVersion: Literal[1]
    aliases: dict[str, int]


class SearchRow(Coordinate, Description):
    repositoryId: int
    status: Status
    publishedAt: str
    keywords: list[str]
    languages: list[str]
    plugins: dict[str, list[str]]


class Search(TypedDict):
    schemaVersion: Literal[1]
    releases: list[SearchRow]
