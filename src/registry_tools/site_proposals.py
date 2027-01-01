"""Construct guide proposals from registry approvals and verified source bytes."""

import base64
import json
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import quote

from . import contracts, documentation, indexes, release_verifier
from .approval_history import Approval, History
from .models import DocsFile, Package, Release
from .registration import git

REGISTRY = "Smithplates/rusty-smithy-plugin-registry"


def _credit(value: str) -> str:
    return value if len(value) <= 2000 else value[:2000] + "… (see metadata.json)"


class Metadata(Approval):
    schemaVersion: int
    repositoryId: int
    releaseId: int
    tag: str
    plugin: str
    version: str
    sourceCommit: str
    docsDir: str
    authors: list[str]
    license: str
    files: list[DocsFile]


@dataclass(frozen=True)
class Proposal:
    metadata: Metadata
    files: dict[str, bytes]
    repository: str

    @property
    def directory(self) -> str:
        m = self.metadata
        return f"content/plugins/{m['repositoryId']}/{m['plugin']}/{m['version']}"

    @property
    def branch(self) -> str:
        return "guides/" + sha256(self.directory.encode()).hexdigest()

    def paths(self) -> dict[str, bytes]:
        return {
            f"{self.directory}/metadata.json": indexes.encode(self.metadata),
            **{f"{self.directory}/docs/{path}": data for path, data in self.files.items()},
        }

    def review(self) -> tuple[str, str]:
        m = self.metadata
        repo = f"https://github.com/{self.repository}"
        source = f"{repo}/tree/{m['sourceCommit']}/{m['docsDir'].rstrip('/')}"
        approval = f"https://github.com/{REGISTRY}/commit/{m['registryCommit']}"
        # Keep publisher text inside an indented code block. Full credit is in metadata.json.
        credit = f"{_credit(', '.join(m['authors']))} · {_credit(m['license'])}"
        rows = [f"    {f['sha256']}  {f['size']}  {f['path']}" for f in m["files"]]
        title = f"Add {m['plugin']} {m['version']} guides from {self.repository}"
        if len(title) > 256:
            title = f"Add {m['plugin']} {m['version']} guides"
        body = [
            f"[Release `{m['tag']}`]({repo}/releases/tag/{quote(m['tag'])}) · "
            f"[Source]({source}) · [Registry approval]({approval})",
            f"Add `{self.directory}/` for `{self.repository}` release {m['releaseId']}.",
            f"Publisher credits and license:\n\n    {credit}",
            "Verify permission to redistribute the text and images. Review the preview and "
            "the file list against the approved source before merging.",
            "SHA-256, bytes and path:\n\n" + "\n".join(rows),
        ]
        return title, "\n\n".join(body)


@dataclass(frozen=True)
class Approved:
    package: Package
    release: Release
    approval: Approval

    def proposals(self, files: dict[str, dict[str, bytes]]) -> list[Proposal]:
        release = self.release
        manifest = release["manifest"]
        docs = release["docs"]
        if files.keys() != docs["plugins"].keys():
            raise ValueError("unexpected plugin inventory")
        result = []
        for plugin in manifest["plugins"]:
            if "docsDir" not in plugin:
                continue
            name = plugin["name"]
            records = docs["plugins"][name]["files"]
            data = files[name]
            if data.keys() != {row["path"] for row in records}:
                raise ValueError(f"{name}: unexpected file inventory")
            for row in records:
                path = row["path"]
                raw = data[path]
                documentation.validate_file(path, raw)
                if len(raw) != row["size"] or sha256(raw).hexdigest() != row["sha256"]:
                    raise ValueError(f"{name}/{path}: differs from approved bytes")
            metadata: Metadata = {
                **self.approval,
                "schemaVersion": 1,
                "repositoryId": self.package["repositoryId"],
                "releaseId": release["releaseId"],
                "tag": release["tag"],
                "plugin": name,
                "version": manifest["version"],
                "sourceCommit": docs["sourceCommit"],
                "docsDir": plugin["docsDir"],
                "license": manifest["license"],
                "authors": manifest["authors"],
                "files": records,
            }
            result.append(Proposal(metadata, data, self.package["repository"]))
        return result


def select(history: History, revisions: set[str]) -> dict[str, Approved]:
    result = {}
    for package in history.packages.values():
        for release in package["releases"]:
            key = str(release["releaseId"])
            approval = history.approvals[key]
            if (
                approval["registryCommit"] in revisions
                and "docs" in release
                and release["status"] in ("active", "deprecated")
            ):
                result[key] = Approved(package, release, approval)
    return result


def collect(batch: dict[str, Approved], token: str) -> bytes:
    # Never transfer writable paths, commands or metadata from the collection job.
    payload = {}
    for key, approved in batch.items():
        pkg = approved.package
        files = release_verifier.fetch_docs(
            pkg["repository"], pkg["repositoryId"], approved.release, token=token
        )
        approved.proposals(files)
        payload[key] = {
            name: {path: base64.b64encode(raw).decode() for path, raw in data.items()}
            for name, data in files.items()
        }
    return indexes.encode(payload)


def restore(batch: dict[str, Approved], raw: bytes) -> list[Proposal]:
    payload = json.loads(raw.decode("utf-8"), object_pairs_hook=contracts.unique_object)
    if not isinstance(payload, dict) or payload.keys() != batch.keys():
        raise ValueError("artifact does not match the approved releases")
    result = []
    for key, approved in batch.items():
        try:
            files = {
                name: {path: base64.b64decode(data, validate=True) for path, data in items.items()}
                for name, items in payload[key].items()
            }
        except (AttributeError, TypeError, ValueError) as error:
            raise ValueError("invalid guide artifact") from error
        result.extend(approved.proposals(files))
    return result


def check_catalog(history: History, pin: bytes, package: bytes, proposal: Proposal) -> None:
    """Allow unrelated registry changes since the site's verified catalog pin."""
    key = proposal.repository.lower()
    message = f"refresh the website catalog for {key} before proposing guides"
    meta = json.loads(pin.decode("utf-8"), object_pairs_hook=contracts.unique_object)
    commit = meta.get("registryCommit") if isinstance(meta, dict) else None
    if (
        not isinstance(commit, str)
        or commit not in history.revisions
        or pin != history.metadata(commit)
    ):
        raise ValueError(message)
    path = f"plugin_db/packages/{key}.json"
    if not git("ls-tree", "-z", commit, "--", path) or package != git(
        "cat-file", "blob", f"{commit}:{path}"
    ):
        raise ValueError(message)
    pinned = contracts.parse("package", package)
    current = history.packages[key]
    release_id = proposal.metadata["releaseId"]
    old = next((r for r in pinned["releases"] if r["releaseId"] == release_id), None)
    if (
        pinned["repository"] != current["repository"]
        or pinned["repositoryId"] != current["repositoryId"]
        or old is None
    ):
        raise ValueError(message)
    # Replay proves immutability of everything except status, advisory and asset URLs.
    new = next(r for r in current["releases"] if r["releaseId"] == release_id)
    if old["status"] != new["status"] or old.get("advisory") != new.get("advisory"):
        raise ValueError(message)
