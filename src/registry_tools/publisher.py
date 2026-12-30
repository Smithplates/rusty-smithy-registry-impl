"""Publisher checks, manual requests and opt-in release submission."""

import json
import os
import sys
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from typing import TypedDict, cast

import registry_tools

from . import contracts, history, indexes
from . import release_verifier as verifier
from .models import Aliases, Manifest, Packages, Proof, Release, Request
from .registration import Issue, parse_issue, parse_request_body
from .registration_workflow import registry_api
from .validation import load_snapshot

ROOT = registry_tools.ROOT
REGISTRY = "Smithplates/rusty-smithy-plugin-registry"
WORKFLOW = ".github/workflows/request-registration.yml"


class _PublishedRelease(TypedDict):
    tag_name: str
    id: int
    published_at: str
    draft: bool


class _ReleaseEvent(TypedDict):
    action: str
    repository: Mapping[str, object]
    release: _PublishedRelease


def request(repository: str, tag: str) -> Request:
    data: Request = {
        "schemaVersion": 1,
        "action": "add-release",
        "repository": repository,
        "tag": tag,
    }
    contracts.validate("request", data)
    return data


def read_stage(directory: Path) -> tuple[Manifest, dict[str, Path], Proof]:
    """Read bounded metadata and list regular files without opening payloads."""
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("expected a staging directory")
    files = {path.name: path for path in directory.iterdir()}
    if len(files) > verifier.MAX_UPLOADS:
        raise ValueError("too many staged uploads including the manifest")
    for path in files.values():
        if path.is_symlink() or not path.is_file():
            raise ValueError("stage only regular files")
    if verifier.MANIFEST not in files:
        raise ValueError("stage rusty-smithy.json")
    with files[verifier.MANIFEST].open("rb") as stream:
        metadata, raw = verifier.measure(stream, verifier.MAX_METADATA, keep=True)
    return contracts.parse("release", raw), files, metadata


def check_stage(
    directory: Path, repository: str, packages: Packages, aliases: Aliases | None = None
) -> dict[str, Proof]:
    """Check flat uploads and return measured sizes and digests by filename."""
    return check_uploads(*read_stage(directory), repository, packages, aliases)


def check_uploads(
    manifest: Manifest,
    files: dict[str, Path],
    metadata: Proof,
    repository: str,
    packages: Packages,
    aliases: Aliases | None,
) -> dict[str, Proof]:
    """Check the exact v1 subset of a release, excluding distribution archives."""
    repository = contracts.validate_repository(repository)
    if aliases is not None and repository in aliases["aliases"]:
        raise ValueError("reserved alias; use the current repository name")
    prior = packages.get(repository)
    if prior and any(r["manifest"]["version"] == manifest["version"] for r in prior["releases"]):
        raise ValueError("package version already registered")
    assets = contracts.advertised_assets(manifest, repository)
    verifier.check_dependencies(manifest, packages)
    if set(files) != {verifier.MANIFEST, *assets}:
        raise ValueError("stage only the exact declared assets and manifest")
    proofs = {verifier.MANIFEST: metadata}
    remaining = verifier.MAX_TOTAL
    for name, digest in assets.items():
        with files[name].open("rb") as stream:
            proof, _ = verifier.measure(stream, min(verifier.MAX_ASSET, remaining))
        if digest != proof["sha256"]:
            raise ValueError("staged SHA-256 differs from the manifest")
        proofs[name] = proof
        remaining -= proof["size"]
    return proofs


def authorize(
    env: Mapping[str, str], event: _ReleaseEvent
) -> tuple[Request, verifier.PublishedRelease]:
    """Bind the published event to the enrolled workflow, protected tag and commit."""
    name = env["EXPECTED_REPOSITORY"]
    release = event["release"]
    data = request(name, release["tag_name"])
    ref = "refs/tags/" + data["tag"]
    if (
        env["GITHUB_SERVER_URL"] != "https://github.com"
        or env["GITHUB_EVENT_NAME"] != "release"
        or event["action"] != "published"
        or env["GITHUB_RUN_ATTEMPT"] != "1"
        or env["GITHUB_REPOSITORY"] != name
        or env["GITHUB_REPOSITORY_ID"] != env["EXPECTED_REPOSITORY_ID"]
        or env["GITHUB_REPOSITORY_OWNER_ID"] != env["EXPECTED_OWNER_ID"]
        or env["GITHUB_REF"] != ref
        or env["GITHUB_REF_PROTECTED"] != "true"
        or env["GITHUB_WORKFLOW_REF"] != f"{name}/{WORKFLOW}@{ref}"
        or env["GITHUB_WORKFLOW_SHA"] != env["GITHUB_SHA"]
    ):
        raise ValueError("unexpected release workflow")
    publisher = verifier.PublishedRelease(
        name,
        int(env["EXPECTED_REPOSITORY_ID"]),
        int(env["EXPECTED_OWNER_ID"]),
        release["id"],
        release["published_at"],
        env["GITHUB_SHA"],
    )
    publisher.check(event["repository"], release, env["GITHUB_SHA"])
    return data, publisher


def verify(
    data: Request,
    publisher: verifier.PublishedRelease,
    token: str,
    *,
    catalog: Path = ROOT,
    transport: verifier.Transport = verifier.https_get,
) -> Release:
    packages, aliases = load_snapshot(catalog)
    key, tag = contracts.coordinate(data)
    prior = packages.get(key)
    if prior and any(r["tag"] == tag for r in prior["releases"]):
        raise ValueError("tag already registered")
    candidate = verifier.verify_release(
        data, packages, publisher=publisher, token=token, transport=transport
    )
    if prior:
        candidate["releases"] = prior["releases"] + candidate["releases"]
    history.check_snapshot({**packages, key: candidate}, aliases)
    return candidate["releases"][-1]


def _list_issues(token: str, page: int) -> list[Issue]:
    rows = registry_api(
        REGISTRY, token, f"issues?state=all&sort=created&direction=asc&per_page=30&page={page}"
    )
    if isinstance(rows, list):
        return cast(list[Issue], rows)
    raise ValueError("unexpected issue listing")


def submit(data: Request, publisher: verifier.PublishedRelease, token: str) -> str:
    """Serialized by the publisher workflow. Never retry an ambiguous POST."""
    if not token:
        raise ValueError("registry issue credential required")
    marker = f" [{publisher.repository_id}/{publisher.release_id}]"
    title = f"[Register] {data['repository']}:{data['tag']}"[:180] + marker
    body = "### Registration request\n\n```json\n" + indexes.encode(data).decode() + "```"
    issue = {"title": title, "body": body}
    coordinate = contracts.coordinate(data)
    # Confirm the end with an empty page even when GitHub returns a short one.
    for page in range(1, 102):
        rows = _list_issues(token, page)
        if not rows:
            break
        if page > 100:
            raise ValueError("issue scan limit reached")
        for row in rows:
            if "pull_request" in row:
                continue
            if row["title"].endswith(marker):
                raise ValueError("release already requested")
            try:
                previous = parse_request_body(row["body"])
            except ValueError:
                continue
            if contracts.coordinate(previous) == coordinate:
                raise ValueError("tag already requested")
    created = cast(Issue, registry_api(REGISTRY, token, "issues", issue))
    number = created["number"]
    if type(number) is not int or number <= 0 or parse_issue(created) != data:
        raise ValueError("unexpected issue response")
    return f"https://github.com/{REGISTRY}/issues/{number}"


def main(args: list[str]) -> None:
    # Only static guidance crosses the log boundary on failure. Provider errors,
    # paths, validation errors and event fields can contain sensitive text.
    failure = "Use check DIRECTORY OWNER/REPO or request OWNER/REPO EXACT_TAG."
    try:
        if args[0] == "check":
            failure = (
                "Check repository, catalog conflicts, staged filenames, upload count, manifest, "
                "dependencies, sizes and SHA-256. "
                "For manifest details, run: uv run --locked python -I -m registry_tools.contracts release FILE"
            )
            _, directory, repository = args
            packages, aliases = load_snapshot(ROOT)
            check_stage(Path(directory), repository, packages, aliases)
        elif args[0] == "request":
            failure = "Supply a valid owner/repository and exact tag."
            _, name, tag = args
            print(indexes.encode(request(name, tag)).decode(), end="")
        elif args in (["verify"], ["submit"]):
            failure = (
                "Check the enrolled repository, release workflow, protected tag and first run."
            )
            event: _ReleaseEvent = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
            data, publisher = authorize(os.environ, event)
            receipt = sha256(
                indexes.encode([event, os.environ["GITHUB_RUN_ID"], publisher.commit])
            ).hexdigest()
            if args == ["verify"]:
                failure = "Check the public release, tag commit, assets, catalog conflicts and read access."
                verify(data, publisher, os.environ["SOURCE_TOKEN"])
                with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                    print("receipt=" + receipt, file=output)
            else:
                if receipt != os.environ["VERIFIED_EVENT"]:
                    raise ValueError("release event changed")
                failure = (
                    "Check open and closed registry issues before retrying. "
                    "Check Issues permission and quotas. If absent, use the manual form."
                )
                url = submit(data, publisher, os.environ["REGISTRY_ISSUE_TOKEN"])
                with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                    print("issue-url=" + url, file=output)
        else:
            raise ValueError("unknown command")
    except Exception:
        raise SystemExit(failure) from None


if __name__ == "__main__":
    main(sys.argv[1:])
