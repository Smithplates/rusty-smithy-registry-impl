"""Entry points for the inactive GitHub Actions templates."""

import json
import os
import re
import sys
from collections.abc import Mapping
from hashlib import sha256
from http.client import HTTPSConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, TypedDict, overload
from urllib.parse import urlencode

from . import contracts
from .models import Package, Request
from .registration import Issue, git, parse_issue, prepare, proposal_paths, snapshot, validate_pr


class _GitObject(TypedDict):
    sha: str


class _Ref(TypedDict):
    ref: str
    object: _GitObject


class _Commit(TypedDict):
    tree: _GitObject
    parents: list[_GitObject]


class _Repository(TypedDict):
    full_name: str


class _Head(_GitObject):
    repo: _Repository


class _Base(_GitObject):
    ref: str


class _Numbered(TypedDict):
    number: int


class _Pull(_Numbered):
    state: str
    head: _Head
    base: _Base


class _Event(TypedDict, total=False):
    issue: _Numbered
    pull_request: _Pull


@overload
def api(path: Literal["git/trees", "git/commits"], payload: Mapping[str, object]) -> _GitObject: ...


@overload
def api(path: Literal["pulls"], payload: Mapping[str, object]) -> _Pull: ...


@overload
def api(path: str, payload: Mapping[str, object] | None = None) -> object: ...


def api(path: str, payload: Mapping[str, object] | None = None) -> object:
    return registry_api(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"], path, payload)


def registry_api(
    repository: str, token: str, path: str, payload: Mapping[str, object] | None = None
) -> object:
    """Single registry request. Never retry writes, follow redirects or log responses."""
    headers = {
        "Authorization": "Bearer " + token,
        "User-Agent": "rusty-smithy-registry",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2026-03-10",
    }
    client = HTTPSConnection("api.github.com", timeout=30)
    try:
        client.request(
            "GET" if payload is None else "POST",
            f"/repos/{repository}/{path}",
            None if payload is None else json.dumps(payload).encode(),
            headers,
        )
        with client.getresponse() as response:
            if response.status not in (200, 201):
                raise ValueError(
                    f"registry {path}: HTTP {response.status}; check permissions or retry"
                )
            return json.load(response)
    finally:
        client.close()


@overload
def _get(prefix: Literal["git/ref/heads/"], suffix: str) -> _Ref: ...


@overload
def _get(prefix: Literal["git/matching-refs/heads/"], suffix: str) -> list[_Ref]: ...


@overload
def _get(prefix: Literal["git/commits/"], suffix: str) -> _Commit: ...


@overload
def _get(prefix: Literal["issues/"], suffix: str) -> Issue: ...


@overload
def _get(prefix: Literal["pulls/"], suffix: str) -> _Pull: ...


@overload
def _get(prefix: Literal["pulls?"], suffix: str) -> list[_Pull]: ...


def _get(prefix: str, suffix: str) -> object:
    return api(prefix + suffix)


def current_base(base: str) -> None:
    if _get("git/ref/heads/", "main")["object"]["sha"] != base:
        raise ValueError("main changed; start a fresh validation")


def current_issue(number: int, body: str | None = None) -> tuple[Request, str | None]:
    issue = _get("issues/", str(number))
    request = parse_issue(issue)
    if body is not None and body != issue["body"]:
        raise ValueError("issue changed; reply retry to verify its current contents")
    return request, issue["body"]


def read_proposal(base: str, number: int, token: str) -> bytes | None:
    request, body = current_issue(number)
    with TemporaryDirectory() as directory:
        before = Path(directory) / "base"
        snapshot(base, before)
        changes = prepare(before, Path(directory) / "new", request, token=token)
    current_issue(number, body)
    current_base(base)
    if not changes:
        return None
    return json.dumps([base, number, body, changes]).encode()


def review_text(number: int, package: Package, base: str) -> str:
    release = package["releases"][-1]
    manifest = release["manifest"]
    version = manifest["version"]
    preview = version[:128]
    suffix = ", truncated; see package for full version" if preview != version else ""
    return (
        f"Closes #{number}\n\n"
        f"Verified `{package['repository']}:{release['tag']}` "
        f"(version `{preview}`{suffix}) against `{base}`.\n\n"
        f"- Repository ID `{package['repositoryId']}`, release ID `{release['releaseId']}`\n"
        f"- Manifest SHA-256 `{release['metadata']['sha256']}`\n"
        f"- Plugins: {len(manifest.get('plugins', []))}, models: {len(manifest.get('models', []))}, "
        f"payloads: {len(release['assets'])}\n\n"
        "Review publisher authority, dependencies, arguments, targets, evidence and generated diff. "
        "Require a current trusted PR validation before approval. If absent, close and reopen "
        "as a maintainer to trigger it."
    )


def open_review(raw: bytes, digest: str, base: str, number: int, repository: str) -> int:
    if sha256(raw).hexdigest() != digest:
        raise ValueError("proposal digest mismatch")
    source: str
    issue: int
    body: str | None
    changes: dict[str, str]
    source, issue, body, changes = json.loads(raw)
    if (source, issue) != (base, number):
        raise ValueError("wrong proposal base or issue")
    request, _ = current_issue(number, body)
    key, tag = contracts.coordinate(request)
    paths = proposal_paths(key)
    if changes.keys() - set(paths):
        raise ValueError("unexpected proposal path")
    package = contracts.parse("package", changes[paths[0]].encode())
    release = package["releases"][-1]
    if package["repository"].lower() != key or release["tag"] != tag:
        raise ValueError("proposal differs from request")

    # One create-only branch per repository ID, version and approved base.
    version = release["manifest"]["version"]
    identity = sha256(f"{package['repositoryId']}:{version}".encode()).hexdigest()
    branch = f"registration/{identity}-{base}"
    current_base(base)
    tree = api(
        "git/trees",
        {
            "base_tree": git("rev-parse", "HEAD^{tree}").decode().strip(),
            "tree": [
                {"path": name, "mode": "100644", "type": "blob", "content": content}
                for name, content in changes.items()
            ],
        },
    )["sha"]
    ref = "refs/heads/" + branch
    existing = [r for r in _get("git/matching-refs/heads/", branch) if r["ref"] == ref]
    title = f"Register {key}:{tag}"[:200]
    if existing:
        head = existing[0]["object"]["sha"]
        commit = _get("git/commits/", head)
        if commit["tree"]["sha"] != tree or [p["sha"] for p in commit["parents"]] != [base]:
            raise ValueError("conflicting registration branch; inspect before retrying")
    else:
        head = api("git/commits", {"message": title, "tree": tree, "parents": [base]})["sha"]
        current_issue(number, body)
        current_base(base)
        api("git/refs", {"ref": ref, "sha": head})

    query = urlencode({"head": repository.split("/")[0] + ":" + branch, "state": "all"})
    pulls = _get("pulls?", query)
    current_issue(number, body)
    current_base(base)
    if _get("git/ref/heads/", branch)["object"]["sha"] != head:
        raise ValueError("registration branch changed; inspect before retrying")
    if pulls:
        pull = pulls[0]
    else:
        pull = api(
            "pulls",
            {
                "head": branch,
                "base": "main",
                "title": title,
                "body": review_text(number, package, base),
            },
        )
    if (
        pull["state"] != "open"
        or pull["head"]["sha"] != head
        or pull["head"]["repo"]["full_name"] != repository
        or pull["base"]["ref"] != "main"
        or pull["base"]["sha"] != base
    ):
        raise ValueError("closed or changed review PR; inspect before retrying")
    return int(pull["number"])


def check_pull(number: int, base: str, head: str, token: str) -> str:
    def current() -> None:
        pull = _get("pulls/", str(number))
        if (
            pull["state"] != "open"
            or pull["head"]["sha"] != head
            or pull["base"]["ref"] != "main"
            or pull["base"]["sha"] != base
        ):
            raise ValueError("PR changed; validate the latest revision")
        current_base(base)

    current()
    # Fetch objects only from this public registry, including for fork PRs.
    git(
        "fetch",
        "--no-tags",
        "--no-recurse-submodules",
        f"https://github.com/{os.environ['GITHUB_REPOSITORY']}.git",
        f"refs/pull/{number}/head",
    )
    if git("rev-parse", "FETCH_HEAD").decode().strip() != head:
        raise ValueError("unexpected PR head")
    changed = validate_pr(base, head, token=token)
    current()
    return f"PR #{number}: {'Validated' if changed else 'No catalog changes'} `{base}` → `{head}`"


def main(mode: str) -> None:
    base = os.environ["TOOL_SHA"]
    if not re.fullmatch("[0-9a-f]{40}", base) or git("rev-parse", "HEAD").decode().strip() != base:
        raise ValueError("expected trusted checkout at the workflow commit")
    current_base(base)
    event: _Event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    artifact = Path(os.environ["RUNNER_TEMP"]) / "registration/proposal.json"
    if mode == "validate":
        pull = event["pull_request"]
        head = pull["head"]["sha"]
        if not re.fullmatch("[0-9a-f]{40}", head):
            raise ValueError("invalid PR head")
        result = check_pull(int(pull["number"]), base, head, os.environ["GH_TOKEN"])
    elif mode == "verify":
        raw = read_proposal(base, int(event["issue"]["number"]), os.environ["GH_TOKEN"])
        result = "Already registered; no changes."
        if raw:
            artifact.parent.mkdir()
            artifact.write_bytes(raw)
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                print("digest=" + sha256(raw).hexdigest(), file=output)
            result = f"Verified proposal against `{base}`."
    elif mode == "open":
        number = open_review(
            artifact.read_bytes(),
            os.environ["DIGEST"],
            base,
            int(event["issue"]["number"]),
            os.environ["GITHUB_REPOSITORY"],
        )
        result = f"Review PR: https://github.com/{os.environ['GITHUB_REPOSITORY']}/pull/{number}"
    else:
        raise ValueError("unknown mode")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
        print(result, file=output)


def diagnostic(error: BaseException) -> str:
    # Escape newlines, terminal controls and both Actions command syntaxes.
    return ascii(str(error))[:1000].replace(":", r"\x3a").replace("#", r"\x23")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as error:
        sys.exit(f"Registration failed: {diagnostic(error)}")
