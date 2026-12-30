"""Publish a checked tag build and request review in the same workflow run."""

import json
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TypedDict

from . import contracts, distribution, indexes, publisher
from . import release_verifier as verifier
from .models import Manifest, Proof, Request
from .validation import load_snapshot

TARGET = "x86_64-unknown-linux-gnu"
VERSION = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
# Allow for uploads and three verification passes within the Actions API budget.
MAX_TAG_FILES = 50


class Push(TypedDict):
    repository: Mapping[str, object]
    ref: str
    created: bool
    deleted: bool
    forced: bool
    before: str
    after: str


@dataclass(frozen=True)
class Build:
    owner: verifier.Publisher
    request: Request
    version: str
    commit: str


def authorize(env: Mapping[str, str], event: Push) -> Build:
    name = env["EXPECTED_REPOSITORY"]
    workflow = env["EXPECTED_WORKFLOW"]
    prefix = env["TAG_PREFIX"]
    ref = env["GITHUB_REF"]
    sha = env["GITHUB_SHA"]
    tag = ref.removeprefix("refs/tags/")
    version = tag.removeprefix(prefix)
    if (
        env["GITHUB_SERVER_URL"] != "https://github.com"
        or env["GITHUB_EVENT_NAME"] != "push"
        or env["GITHUB_RUN_ATTEMPT"] != "1"
        or env["GITHUB_REPOSITORY"] != name
        or env["GITHUB_REPOSITORY_ID"] != env["EXPECTED_REPOSITORY_ID"]
        or env["GITHUB_REPOSITORY_OWNER_ID"] != env["EXPECTED_OWNER_ID"]
        or env["GITHUB_REF_PROTECTED"].lower() != "true"
        or not re.fullmatch(r"[A-Za-z0-9_-]+\.ya?ml", workflow)
        or env["GITHUB_WORKFLOW_REF"] != f"{name}/.github/workflows/{workflow}@{ref}"
        or not re.fullmatch("[0-9a-f]{40}", sha)
        or env["GITHUB_WORKFLOW_SHA"] != sha
        or not re.fullmatch(r"(?:[A-Za-z0-9][A-Za-z0-9_-]*)?v", prefix)
        or not re.fullmatch(VERSION, version)
        or ref != f"refs/tags/{prefix}{version}"
        or event["ref"] != ref
        or event["created"] is not True
        or event["deleted"] is not False
        or event["forced"] is not False
        or event["before"] != "0" * 40
        or not re.fullmatch("[0-9a-f]{40}", event["after"])
    ):
        raise ValueError("expected the first run of a protected release tag creation")
    owner = verifier.Publisher(
        name, int(env["EXPECTED_REPOSITORY_ID"]), int(env["EXPECTED_OWNER_ID"])
    )
    owner.check_repository(event["repository"])
    return Build(owner, publisher.request(name, tag), version, sha)


def check_manifest(env: Mapping[str, str], build: Build, manifest: Manifest) -> None:
    """The workflow specifies the release contract independently of the artifact."""
    models = env["MODELS"].split()
    plugin = env["PLUGIN"]
    deps = env["DEPENDENCIES"].split()
    plugins = manifest.get("plugins", [])
    if (
        manifest["version"] != build.version
        or sorted(m["asset"] for m in manifest.get("models", [])) != sorted(models)
        or sorted(f"{d['repository']}:{d['tag']}" for d in manifest.get("dependencies", []))
        != sorted(deps)
        or len(plugins) != int(bool(plugin))
    ):
        raise ValueError("unexpected version, models, dependencies or plugins")
    if plugins:
        entry = plugins[0]
        if (
            entry["name"] != plugin
            or entry["protocol"] != "smithy-run-v1"
            or entry["args"] != ["--settings", "{settings}", "--output", "{output}"]
            or entry.get("before")
            or entry.get("after")
            or set(entry["targets"]) != {TARGET}
            or entry["targets"][TARGET]["asset"] != f"{plugin}-{TARGET}"
        ):
            raise ValueError("unexpected plugin contract")


def archives(files: dict[str, Path], build: Build) -> dict[str, Proof]:
    """Separate the two archives and canonical sha256sum sidecars from v1 inputs."""
    base = build.owner.repository.split("/")[1].lower() + "-" + build.version
    proofs: dict[str, Proof] = {}
    paths: dict[str, Path] = {}
    for suffix in ("src", TARGET):
        name = f"{base}-{suffix}.tar.gz"
        sidecar = name + ".sha256"
        paths[suffix] = files.pop(name)
        with paths[suffix].open("rb") as stream:
            proofs[name], _ = verifier.measure(stream, verifier.MAX_ASSET)
        with files.pop(sidecar).open("rb") as stream:
            proofs[sidecar], text = verifier.measure(stream, 1024, keep=True)
        if text != f"{proofs[name]['sha256']}  {name}\n".encode():
            raise ValueError("incorrect distribution archive checksum")
    for suffix, path in paths.items():
        distribution.check_archive(path, base, suffix, files)
    return proofs


def preflight(
    env: Mapping[str, str], build: Build, directory: Path, catalog: Path
) -> dict[str, Proof]:
    packages, aliases = load_snapshot(catalog)
    key, tag = contracts.coordinate(build.request)
    for repository, package in packages.items():
        if (repository == key) != (package["repositoryId"] == build.owner.repository_id):
            raise ValueError("repository identity conflict")
        if repository == key and any(r["tag"] == tag for r in package["releases"]):
            raise ValueError("tag already registered")
    manifest, files, metadata = publisher.read_stage(directory)
    if len(files) > MAX_TAG_FILES:
        raise ValueError("too many files for automated publication")
    check_manifest(env, build, manifest)
    if env["ARCHIVES"] not in ("true", "false"):
        raise ValueError("expected true or false for archives")
    extra = archives(files, build) if env["ARCHIVES"] == "true" else {}
    return extra | publisher.check_uploads(manifest, files, metadata, key, packages, aliases)


def publication(env: Mapping[str, str], build: Build) -> verifier.PublishedRelease:
    if (
        not re.fullmatch(r"[1-9][0-9]*", env["RELEASE_ID"])
        or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", env["PUBLISHED_AT"]
        )
        or not re.fullmatch(r"[0-9a-f]{64}", env["MANIFEST_SHA256"])
    ):
        raise ValueError("missing or invalid publication outputs")
    return verifier.PublishedRelease(
        build.owner.repository,
        build.owner.repository_id,
        build.owner.owner_id,
        int(env["RELEASE_ID"]),
        env["PUBLISHED_AT"],
        build.commit,
        require_immutable=True,
    )


def run(command: str, env: Mapping[str, str], directory: Path, catalog: Path) -> dict[str, str]:
    event: Push = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_bytes())
    build = authorize(env, event)
    tag = build.request["tag"]
    if command in ("preflight", "draft", "confirm"):
        proofs = preflight(env, build, directory, catalog)
        token = env["SOURCE_TOKEN"]
        tip = verifier.check_push(build.owner, tag, build.commit, event["after"], token)
        digest = sha256(indexes.encode([tip, proofs])).hexdigest()
        if command == "preflight":
            return {"checked": digest}
        if digest != env["CHECKED"]:
            raise ValueError("staged files or tag changed")
        if not re.fullmatch(r"[1-9][0-9]*", env["DRAFT_ID"]):
            raise ValueError("expected a draft release ID")
        draft_id = int(env["DRAFT_ID"])
        if command == "draft":
            verifier.check_draft(build.owner, tag, draft_id, proofs, token)
            if tip != verifier.check_push(build.owner, tag, build.commit, event["after"], token):
                raise ValueError("tag changed while checking draft uploads")
            return {}
        published = verifier.confirm_uploads(
            build.owner, tag, build.commit, tip, draft_id, proofs, token
        )
        outputs = {
            "release-id": str(published.release_id),
            "published-at": published.published_at,
            "manifest-sha256": proofs[verifier.MANIFEST]["sha256"],
        }
        # Only fixed-format values can cross the runner output boundary.
        publication({key.upper().replace("-", "_"): val for key, val in outputs.items()}, build)
        return outputs

    published = publication(env, build)
    digest = env["MANIFEST_SHA256"]
    receipt = sha256(
        indexes.encode(
            [
                event,
                env["GITHUB_RUN_ID"],
                build.commit,
                published.release_id,
                published.published_at,
                digest,
            ]
        )
    ).hexdigest()
    if command == "verify":
        token = env["SOURCE_TOKEN"]
        verifier.check_push(build.owner, tag, build.commit, event["after"], token)
        release = publisher.verify(build.request, published, token, catalog=catalog)
        if (
            "assetId" not in release["metadata"]
            or release["metadata"]["sha256"] != digest
            or release["manifest"]["version"] != build.version
        ):
            raise ValueError("release differs from the checked upload")
        return {"receipt": receipt}
    if command != "submit" or receipt != env["VERIFIED_EVENT"]:
        raise ValueError("expected verified tag and publication")
    return {"issue-url": publisher.submit(build.request, published, env["REGISTRY_ISSUE_TOKEN"])}


def main(args: list[str]) -> None:
    messages = {
        "preflight": "Check tag protection, identity, manifest, uploads and approved prerequisites.",
        "draft": "Inspect the draft, tag and uploaded files before publication.",
        "confirm": "Inspect the published release and compare every upload with the tag build.",
        "verify": "Check the protected tag, release evidence and catalog prerequisites.",
        "submit": "Check open and closed registry requests before retrying. Verify Issues access.",
    }
    try:
        (command,) = args
        outputs = run(command, os.environ, Path("/uploads"), publisher.ROOT)
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            for name, value in outputs.items():
                print(f"{name}={value}", file=output)
    except Exception:
        raise SystemExit(messages.get(" ".join(args), "Unknown publisher command.")) from None


if __name__ == "__main__":
    main(sys.argv[1:])
