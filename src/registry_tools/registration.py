"""Prepare one review proposal or validate a direct PR. Never check out PR code."""

import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NotRequired, TypedDict

from . import contracts, indexes
from .models import Request
from .release_verifier import Transport, https_get, verify_release
from .validation import (
    check_evidence,
    former_names,
    is_catalog_root,
    load_snapshot,
    validate_candidate,
)


class Issue(TypedDict):
    state: str
    title: str
    body: str | None
    number: NotRequired[int]
    pull_request: NotRequired[object]


def parse_issue(issue: Issue) -> Request:
    if (
        "pull_request" in issue
        or issue["state"] != "open"
        or not issue["title"].startswith("[Register] ")
    ):
        raise ValueError("expected an open [Register] issue")
    return parse_request_body(issue["body"])


def parse_request_body(body: str | None) -> Request:
    body = (body or "").replace("\r\n", "\n").strip()
    match = re.fullmatch(r"### Registration request\n+```json\n(.*)\n```", body, re.DOTALL)
    if not match:
        raise ValueError("use the registration form with one fenced JSON request")
    return contracts.parse("request", match[1].encode())


def git(*args: str | bytes) -> bytes:
    return subprocess.run(["git", *args], capture_output=True, check=True, timeout=120).stdout


def catalog_paths(paths: Iterable[bytes]) -> list[bytes]:
    return [
        path
        for path in paths
        if is_catalog_root(path.partition(b"/")[0].decode("utf-8", "surrogateescape"))
    ]


def snapshot(revision: str, root: Path) -> None:
    """Copy raw Git blobs without filters, attributes, links or submodules."""
    roots = catalog_paths(git("ls-tree", "-z", "--name-only", revision).split(b"\0")[:-1])
    if not roots:
        return
    records = git("ls-tree", "-rz", revision, "--", *roots)
    for record in records.split(b"\0")[:-1]:
        info, name = record.split(b"\t", 1)
        mode, kind, oid = info.split()
        path = Path(name.decode("ascii"))
        if (
            (mode, kind) != (b"100644", b"blob")
            or path.is_absolute()
            or ".." in path.parts
            or ".git" in path.parts
            or path.as_posix().encode() != name
        ):
            raise ValueError(f"unsafe Git entry: {name!r}")
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(git("cat-file", "blob", oid.decode("ascii")))


def validate_pr(
    base: str, head: str, *, token: str | None = None, transport: Transport = https_get
) -> bool:
    """Classify the PR's own edits and validate one transition between pinned SHAs."""
    try:
        (fork,) = git("merge-base", "--all", base, head).decode().splitlines()
    except (subprocess.CalledProcessError, ValueError) as error:
        raise ValueError("expected a unique merge base with main; update the PR branch") from error
    paths = git("diff", "--no-renames", "--name-only", "-z", fork, head, "--").split(b"\0")[:-1]
    catalog = catalog_paths(paths)
    if not catalog:
        return False
    if fork != base:
        raise ValueError("update the PR branch with current main and regenerate indexes")
    if paths != catalog or b"registry/.gitkeep" in paths:
        raise ValueError("separate catalog changes from tooling, .gitkeep or other edits")
    with TemporaryDirectory() as directory:
        before, after = Path(directory) / "base", Path(directory) / "head"
        snapshot(base, before)
        snapshot(head, after)
        validate_candidate(before, after, token=token, transport=transport)
    return True


def proposal_paths(key: str) -> tuple[str, str, str, str]:
    return (
        f"registry/{key}.json",
        f"plugin_db/packages/{key}.json",
        "plugin_db/plugin_list_index.txt",
        "plugin_db/search-index.json",
    )


def prepare(
    before: Path,
    after: Path,
    request: Request,
    *,
    token: str | None = None,
    transport: Transport = https_get,
) -> dict[str, str]:
    """Append in a fresh scratch directory. Return only changed UTF-8 files."""
    packages, aliases = load_snapshot(before)
    key, tag = contracts.coordinate(request)
    if aliases is not None and key in aliases.get("aliases", {}):
        raise ValueError(f"reserved alias: {key}; use the current name")
    package = packages.get(key)
    existing = next((r for r in package["releases"] if r["tag"] == tag), None) if package else None
    verified = verify_release(
        request,
        packages,
        token=token,
        transport=transport,
        former_names=former_names(packages, aliases) if existing else None,
    )
    if package:
        if existing:
            check_evidence(package, existing, verified)
            return {}
        package["releases"].extend(verified["releases"])
        contracts.validate("package", package)
    else:
        package = verified

    paths = proposal_paths(key)
    after.mkdir(parents=True)
    shutil.copytree(before / "registry", after / "registry")
    if aliases is not None:
        shutil.copytree(before / "history", after / "history")
    source = after / paths[0]
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(indexes.encode(package))
    indexes.update(after, check=False)
    validate_candidate(before, after, token=token, transport=transport)
    changes = {}
    for name in paths:
        data = (after / name).read_bytes()
        if not (before / name).exists() or (before / name).read_bytes() != data:
            changes[name] = data.decode()
    return changes
