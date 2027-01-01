"""Create one review branch for a verified plugin guide. Never update a ref."""

import json
import re
import time
from base64 import b64decode, b64encode
from collections.abc import Callable, Mapping
from functools import partial
from hashlib import sha1
from http.client import HTTPException, HTTPSConnection
from typing import NamedTuple
from urllib.parse import quote, urlencode

from .coordinates import repository_key
from .documentation import MAX_FILES, validate_path
from .indexes import MAX_CATALOG_FILE
from .site_proposals import Proposal

SITE = "Smithplates/smithplates.ai"
SITE_ID = 1520922802
MAX_HISTORY = 128
MAX_RESPONSE = 16 * 1024**2  # Includes base64 and JSON framing.
MAX_WRITES = 200

_Object = Mapping[str, object]
_API = Callable[[str, str, str, _Object | None], object]
_Catalog = Callable[[bytes, bytes, Proposal], None]
_Tree = dict[str, tuple[str, str]]  # path -> (Git mode, object ID)
_TYPES = {
    "100644": "blob",
    "100755": "blob",
    "120000": "blob",
    "040000": "tree",
    "160000": "commit",
}


def _github(repository: str, token: str, path: str, payload: _Object | None) -> object:
    """One bounded request. Do not follow redirects, log responses or retry writes."""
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
            f"/repos/{repository}" + ("/" + path if path else ""),
            None if payload is None else json.dumps(payload).encode(),
            headers,
        )
        with client.getresponse() as response:
            if response.status not in (200, 201):
                raise ValueError(f"site {path}: HTTP {response.status}")
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise ValueError("excessive site API response")
            return json.loads(raw)
    finally:
        client.close()
        if payload is not None:
            # Space mutating requests even when the previous response was lost.
            time.sleep(1)


def _object(value: object) -> _Object:
    if not isinstance(value, dict):
        raise ValueError("expected a site API object")
    return value


def _rows(value: object) -> list[_Object]:
    if not isinstance(value, list):
        raise ValueError("expected a site API list")
    return [_object(row) for row in value]


def _sha(value: object) -> str:
    sha = _object(value).get("sha")
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("invalid site Git object ID")
    return sha


def _blob_id(raw: bytes) -> str:
    return sha1(f"blob {len(raw)}\0".encode() + raw, usedforsecurity=False).hexdigest()


def _repository(value: object) -> None:
    repo = _object(value)
    if type(repo.get("id")) is not int or repo["id"] != SITE_ID or repo.get("full_name") != SITE:
        raise ValueError("unexpected site repository")


def _ref(value: object, branch: str) -> str:
    ref = _object(value)
    target = _object(ref.get("object"))
    if ref.get("ref") != "refs/heads/" + branch or target.get("type") != "commit":
        raise ValueError("unexpected site ref")
    return _sha(target)


class _Commit(NamedTuple):
    tree: str
    parents: tuple[str, ...]


def _parents(path: str) -> set[str]:
    parts = path.split("/")
    return {"/".join(parts[:i]) for i in range(1, len(parts))}


def _split(tree: _Tree, directory: str) -> tuple[_Tree, _Tree]:
    """Only the IDs of directories leading to a new snapshot may change outside it."""
    parents = _parents(directory)
    reserved = {path.casefold() for path in parents | {directory}}
    outside: _Tree = {}
    snapshot: _Tree = {}
    for path, entry in tree.items():
        if path.casefold() in reserved:
            if entry[0] != "040000" or (path not in parents and path != directory):
                raise ValueError(f"conflicting site path: {path}")
            if path in parents:
                continue
        if path == directory or path.startswith(directory + "/"):
            snapshot[path] = entry
        else:
            outside[path] = entry
    return outside, snapshot


class Batch:
    """Preflight every catalog entry against one website commit before any writes."""

    def __init__(
        self,
        *,
        token: str,
        check_current: Callable[[], None],
        check_catalog: _Catalog,
        api: _API = _github,
    ) -> None:
        if not token:
            raise ValueError("missing website authorization")
        self.api = partial(api, SITE, token)
        self.check_current = check_current
        self.check_catalog = check_catalog
        self.remaining = MAX_WRITES
        self.catalog: dict[tuple[str, str], bytes] = {}
        check_current()
        self.base = self.main()
        self.commit = self.read_commit(self.base)
        self.tree = self.read_tree(self.commit.tree)
        self.mainline = {self.base: self.commit}
        self.oldest = self.commit
        self.previous_tree: tuple[str, _Tree] | None = None

    def catalog_blob(self, tree: _Tree, path: str) -> bytes:
        if path not in tree:
            raise ValueError(f"missing site file: {path}")
        entry = tree[path]
        if entry not in self.catalog:
            self.catalog[entry] = self.blob(tree, path)
        return self.catalog[entry]

    def preflight(self, proposals: list[Proposal]) -> list["_Writer"]:
        return [_Writer(self, p) for p in proposals]

    def reserve(self, count: int) -> None:
        if count > self.remaining:
            raise ValueError("site write budget reached; reconcile this approval in a fresh run")
        self.remaining -= count

    def main(self) -> str:
        _repository(self.api("", None))
        return _ref(self.api("git/ref/heads/main", None), "main")

    def read_commit(self, sha: str) -> _Commit:
        commit = _object(self.api("git/commits/" + sha, None))
        if _sha(commit) != sha:
            raise ValueError("unexpected site commit")
        return _Commit(_sha(commit.get("tree")), tuple(map(_sha, _rows(commit.get("parents")))))

    def parent_tree(self, parent: str) -> _Tree:
        # Share the first-parent walk across retries. Keep only one historical tree in memory.
        if parent == self.base:
            return self.tree
        while parent not in self.mainline:
            if len(self.mainline) > MAX_HISTORY or not self.oldest.parents:
                raise ValueError("branch base outside checked site main first-parent history")
            sha = self.oldest.parents[0]
            self.oldest = self.mainline[sha] = self.read_commit(sha)
        oid = self.mainline[parent].tree
        if self.previous_tree is None or self.previous_tree[0] != oid:
            self.previous_tree = oid, self.read_tree(oid)
        return self.previous_tree[1]

    def read_tree(self, sha: str) -> _Tree:
        data = _object(self.api(f"git/trees/{sha}?recursive=1", None))
        if _sha(data) != sha or data.get("truncated") is not False:
            raise ValueError("incomplete or unexpected site tree")
        tree: _Tree = {}
        for row in _rows(data.get("tree")):
            path, mode = row.get("path"), row.get("mode")
            if not isinstance(path, str) or not path or path in tree:
                raise ValueError("invalid or duplicate site tree path")
            if not isinstance(mode, str) or mode not in _TYPES or _TYPES[mode] != row.get("type"):
                raise ValueError("unexpected site tree mode")
            tree[path] = mode, _sha(row)
        for path in tree:
            parent, sep, _ = path.rpartition("/")
            if sep and (parent not in tree or tree[parent][0] != "040000"):
                raise ValueError("incomplete site tree")
        return tree

    def blob(self, tree: _Tree, path: str) -> bytes:
        if path not in tree or tree[path][0] != "100644":
            raise ValueError(f"expected a regular site file: {path}")
        sha = tree[path][1]
        blob = _object(self.api("git/blobs/" + sha, None))
        content, size = blob.get("content"), blob.get("size")
        if (
            _sha(blob) != sha
            or blob.get("encoding") != "base64"
            or not isinstance(content, str)
            or type(size) is not int
            or not 0 < size <= MAX_CATALOG_FILE
        ):
            raise ValueError(f"invalid site blob: {path}")
        raw = b64decode(content.replace("\n", ""), validate=True)
        if len(raw) != size or _blob_id(raw) != sha:
            raise ValueError(f"site blob mismatch: {path}")
        return raw


class _Writer:
    def __init__(self, batch: Batch, proposal: Proposal) -> None:
        self.batch = batch
        self.api = batch.api
        self.base = batch.base
        self.proposal = proposal
        self.branch = proposal.branch
        self.directory = validate_path(proposal.directory, directory=True)
        if (
            not self.directory.startswith("content/plugins/")
            or self.directory.count("/") != 4
            or not 0 < len(proposal.files) <= MAX_FILES
        ):
            raise ValueError("invalid site proposal scope")
        self.files = proposal.paths()
        allowed = {
            f"{self.directory}/docs/{validate_path(row['path'])}"
            for row in proposal.metadata["files"]
        }
        allowed.add(f"{self.directory}/metadata.json")
        if self.files.keys() != allowed:
            raise ValueError("unexpected site proposal path")
        try:
            self.verify_catalog(batch.tree)
        except ValueError as error:
            approval = proposal.metadata["registryCommit"]
            raise ValueError(
                f"Refresh the site catalog for {proposal.repository} (approval {approval}): {error}"
            ) from error

    def verify_catalog(self, tree: _Tree) -> None:
        key = repository_key(self.proposal.repository)
        pin = self.batch.catalog_blob(tree, "sources/registry/metadata.json")
        package = self.batch.catalog_blob(tree, f"sources/registry/plugin_db/packages/{key}.json")
        self.batch.check_catalog(pin, package, self.proposal)

    def head(self) -> str | None:
        refs = _rows(self.api("git/matching-refs/heads/" + quote(self.branch), None))
        matches = [r for r in refs if r.get("ref") == "refs/heads/" + self.branch]
        if len(matches) > 1:
            raise ValueError("ambiguous site branch")
        return _ref(matches[0], self.branch) if matches else None

    def guard(self, head: str | None = None) -> None:
        self.batch.check_current()
        if head is not None and self.head() != head:
            raise ValueError("site branch changed; inspect before retrying")
        if self.batch.main() != self.base:
            raise ValueError("site main changed; retry from current main")

    def check_snapshot(self, snapshot: _Tree) -> None:
        directories = {p for path in self.files for p in _parents(path)} - _parents(self.directory)
        if (
            snapshot.keys() != self.files.keys() | directories
            or any(snapshot[p][0] != "040000" for p in directories)
            or any(self.batch.blob(snapshot, p) != raw for p, raw in self.files.items())
        ):
            raise ValueError("conflicting site snapshot")

    def check_branch(
        self, head: str, staged: _Commit | None = None, *, merged: bool = False
    ) -> None:
        commit = self.batch.read_commit(head)
        if staged is not None and commit != staged:
            raise ValueError("unexpected staged site commit")
        if len(commit.parents) != 1:
            raise ValueError("expected one site branch parent")
        original = self.batch.parent_tree(commit.parents[0])
        before, prior = _split(original, self.directory)
        after, snapshot = _split(self.batch.read_tree(commit.tree), self.directory)
        if prior or before != after:
            raise ValueError("conflicting site branch; expected only a new snapshot")
        self.check_snapshot(snapshot)
        catalog = "sources/registry"
        if not merged and original.get(catalog) != self.batch.tree.get(catalog):
            try:
                self.verify_catalog(original)
            except ValueError as error:
                raise ValueError(
                    f"stale guide branch {self.branch}; update and review manually"
                ) from error

    def write_object(self, path: str, payload: _Object) -> str:
        self.guard()
        return _sha(self.api(path, payload))

    def create_branch(self, title: str) -> str:
        # Reserve room for a tree, commit, ref and PR before creating any objects.
        self.batch.reserve(len(self.files) + 4)
        entries = []
        for path, raw in self.files.items():
            payload = {"content": b64encode(raw).decode("ascii"), "encoding": "base64"}
            sha = self.write_object("git/blobs", payload)
            if sha != _blob_id(raw):
                raise ValueError("unexpected uploaded site blob")
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": sha})
        tree = self.write_object(
            "git/trees", {"base_tree": self.batch.commit.tree, "tree": entries}
        )
        staged = self.write_object(
            "git/commits", {"message": title, "tree": tree, "parents": [self.base]}
        )
        self.check_branch(staged, _Commit(tree, (self.base,)))
        self.guard()
        try:
            result = self.api("git/refs", {"ref": "refs/heads/" + self.branch, "sha": staged})
        except (ValueError, OSError, HTTPException):
            # A concurrent writer may have won, or the response may have been lost.
            head = self.head()
            if head is None:
                raise
            if head != staged:
                self.check_branch(head)
            return head
        if _ref(result, self.branch) != staged:
            raise ValueError("unexpected created site branch")
        return staged

    def review(self) -> _Object | None:
        query = urlencode(
            {"state": "all", "head": f"{SITE.split('/')[0]}:{self.branch}", "per_page": 2}
        )
        pulls = _rows(self.api("pulls?" + query, None))
        if len(pulls) > 1:
            raise ValueError("multiple reviews for the site branch")
        return pulls[0] if pulls else None

    def check_review(self, pull: _Object, head: str | None, *, merged: bool) -> str:
        source, base = _object(pull.get("head")), _object(pull.get("base"))
        _repository(source.get("repo"))
        _repository(base.get("repo"))
        number = pull.get("number")
        if (
            type(number) is not int
            or number <= 0
            or source.get("ref") != self.branch
            or base.get("ref") != "main"
            or (head is not None and _sha(source) != head)
        ):
            raise ValueError("divergent site review")
        merged_at = pull.get("merged_at")
        if merged:
            if pull.get("state") != "closed" or not isinstance(merged_at, str) or not merged_at:
                raise ValueError("expected a merged site review")
        elif (
            pull.get("state") != "open"
            or merged_at is not None
            or head is None
            or _sha(base) != self.base
        ):
            raise ValueError("closed or changed site review; inspect before retrying")
        return f"https://github.com/{SITE}/pull/{number}"

    def publish(self) -> str:
        _, snapshot = _split(self.batch.tree, self.directory)
        head = self.head()
        if snapshot:
            self.check_snapshot(snapshot)
            if head is not None:
                self.check_branch(head, merged=True)
            self.guard(head)
            pull = self.review()
            if pull is not None:
                self.check_review(pull, head, merged=True)
            return f"Already merged: {self.directory}"

        title, body = self.proposal.review()
        if head is None and self.review() is not None:
            head = self.head()
            if head is None:
                raise ValueError("closed or missing site review branch; inspect before retrying")
        existing = head is not None
        if head is None:
            head = self.create_branch(title)
        else:
            self.check_branch(head)

        self.guard(head)
        pull = self.review()
        if pull is None:
            if existing:
                self.batch.reserve(1)
            try:
                created = self.api(
                    "pulls", {"head": self.branch, "base": "main", "title": title, "body": body}
                )
            except (ValueError, OSError, HTTPException):
                pull = self.review()
                if pull is None:
                    raise
            else:
                pull = _object(created)
        url = self.check_review(pull, head, merged=False)
        self.guard(head)
        final = self.review()
        if final is None or self.check_review(final, head, merged=False) != url:
            raise ValueError("site review changed; inspect before retrying")
        return url
