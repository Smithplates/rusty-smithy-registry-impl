"""Exercise the site writer against disposable Git objects and review records."""

import unittest
from base64 import b64decode, encodebytes
from collections.abc import Mapping
from copy import deepcopy
from hashlib import sha1, sha256
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs

from registry_tools import site_writer
from registry_tools.site_proposals import Proposal

PUBLISHER = "New/Tools"
PIN = "sources/registry/metadata.json"
PACKAGE = "sources/registry/plugin_db/packages/new/tools.json"
SITE = "Smithplates/smithplates.ai"
URL = f"https://github.com/{SITE}/pull/17"
FILES = {"images/logo.png": b"\x89PNG\r\n\x1a\n\xff\x00", "index.md": "# Café\r\n".encode()}
GUIDE = Proposal(
    metadata={
        "schemaVersion": 1,
        "registryCommit": "a" * 40,
        "repository": "Old/Tools",
        "repositoryId": 123,
        "releaseId": 456,
        "tag": "report-v1",
        "plugin": "report",
        "version": "1.2.3",
        "sourceCommit": "b" * 40,
        "docsDir": "guides/",
        "authors": ["Example"],
        "license": "MIT",
        "files": [
            {"path": path, "size": len(raw), "sha256": sha256(raw).hexdigest()}
            for path, raw in FILES.items()
        ],
    },
    files=FILES,
    repository=PUBLISHER,
)
INDEX = GUIDE.directory + "/docs/index.md"
WRITES = ["git/blobs"] * 3 + ["git/trees", "git/commits", "git/refs", "pulls"]
BRANCH = "git/matching-refs/heads/" + GUIDE.branch
MAIN = "git/ref/heads/main"

Tree = dict[str, tuple[str, bytes]]
Row = dict[str, Any]  # Mutable GitHub responses for testing malformed fields.
BASE: Tree = {
    PIN: ("100644", b"pin\n"),
    PACKAGE: ("100644", b"package\n"),
    "content/plugins/123/report/1.0.0/docs/index.md": ("100644", b"earlier guide"),
    "README.md": ("100644", b"old"),
}
ADDITIONS = {path: ("100644", raw) for path, raw in GUIDE.paths().items()}


class Site:
    def __init__(self) -> None:
        self.repo: Row = {"id": 1520922802, "full_name": SITE}
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, Tree] = {}
        self.commits: dict[str, Row] = {}
        self.main = self.commit(BASE)
        self.head: str | None = None
        self.pulls: list[Row] = []
        self.calls: list[str] = []
        self.writes: list[str] = []
        self.truncated = False
        self.catalogs = 0

    def catalog(self, pin: bytes, package: bytes, proposal: Proposal) -> None:
        self.catalogs += 1
        if (pin, package, proposal) != (b"pin\n", b"package\n", GUIDE):
            raise ValueError("approval missing")

    def current(self) -> None:
        self.calls.append("current")

    def batch(self) -> site_writer.Batch:
        return site_writer.Batch(
            token="site",
            check_current=self.current,
            check_catalog=self.catalog,
            api=self,
        )

    def publish(self) -> str:
        return self.batch().preflight([GUIDE])[0].publish()

    def preflight(self) -> None:
        self.batch().preflight([GUIDE])

    def blob(self, raw: bytes) -> str:
        sha = sha1(b"blob %d\0" % len(raw) + raw, usedforsecurity=False).hexdigest()
        self.blobs[sha] = raw
        return sha

    def tree(self, files: Tree) -> str:
        sha = sha1(repr(sorted(files.items())).encode(), usedforsecurity=False).hexdigest()
        self.trees[sha] = files.copy()
        return sha

    def commit(self, files: Tree, *parents: str) -> str:
        sha = f"{len(self.commits) + 1:040x}"
        self.commits[sha] = {
            "sha": sha,
            "parents": [{"sha": parent} for parent in parents],
            "tree": {"sha": self.tree(files)},
        }
        return sha

    def listing(self, sha: str) -> Row:
        files = self.trees[sha]
        rows = []
        directories: set[str] = set()
        for path, (mode, raw) in files.items():
            rows.append({"path": path, "mode": mode, "type": "blob", "sha": self.blob(raw)})
            while "/" in path:
                path = path.rsplit("/", 1)[0]
                directories.add(path)
        for path in directories:
            subtree = {p: entry for p, entry in files.items() if p.startswith(path + "/")}
            rows.append({"path": path, "mode": "040000", "type": "tree", "sha": self.tree(subtree)})
        return {"sha": sha, "tree": rows, "truncated": self.truncated}

    def ref(self, branch: str, sha: str) -> Row:
        return {"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": sha}}

    def review(self) -> Row:
        assert self.head and all(p["state"] == "closed" for p in self.pulls)
        pull: Row = {
            "number": 17 + len(self.pulls),
            "state": "open",
            "merged_at": None,
            "head": {"sha": self.head, "ref": GUIDE.branch, "repo": self.repo.copy()},
            "base": {"sha": self.main, "ref": "main", "repo": self.repo.copy()},
        }
        self.pulls.append(pull)
        return pull

    def post(self, path: str, data: Row) -> Row:
        title, body = GUIDE.review()
        if path == "git/blobs":
            assert data["encoding"] == "base64"
            return {"sha": self.blob(b64decode(data["content"], validate=True))}
        if path == "git/trees":
            assert data["base_tree"] == self.commits[self.main]["tree"]["sha"]
            files = self.trees[data["base_tree"]].copy()
            for entry in data["tree"]:
                name = entry["path"]
                assert entry["type"] == "blob" and name not in files
                files[name] = (entry["mode"], self.blobs[entry["sha"]])
            return {"sha": self.tree(files)}
        if path == "git/commits":
            assert data["message"] == title and data["parents"] == [self.main]
            return {"sha": self.commit(self.trees[data["tree"]], self.main)}
        if path == "git/refs":
            assert self.head is None and data["ref"] == "refs/heads/" + GUIDE.branch
            self.head = data["sha"]
            return self.ref(GUIDE.branch, data["sha"])
        if path == "pulls":
            assert data == {"head": GUIDE.branch, "base": "main", "title": title, "body": body}
            return self.review()
        raise AssertionError(f"unexpected POST {path}")

    def __call__(
        self, repository: str, token: str, path: str, payload: Mapping[str, object] | None
    ) -> object:
        assert repository == SITE and token == "site"
        if payload is not None:
            expected = ["current", "", MAIN]
            if path == "pulls":
                assert self.calls[-1].startswith("pulls?")
                expected = ["current", BRANCH, "", MAIN, self.calls[-1]]
            assert self.calls[-len(expected) :] == expected
            self.calls.append(path)
            self.writes.append(path)
            return self.post(path, dict(payload))
        self.calls.append(path)
        if not path:
            return self.repo
        if path == MAIN:
            return self.ref("main", self.main)
        if path == BRANCH:
            return [self.ref(GUIDE.branch, self.head)] if self.head else []
        if path.startswith("pulls?"):
            query = parse_qs(path.split("?", 1)[1])
            assert query["head"] == ["Smithplates:" + GUIDE.branch] and query["state"] == ["all"]
            assert "base" not in query
            return deepcopy(self.pulls)
        if path.startswith("git/commits/"):
            return self.commits[path.split("/")[-1]]
        if path.startswith("git/trees/") and path.endswith("?recursive=1"):
            return self.listing(path.split("/")[-1].split("?")[0])
        if path.startswith("git/blobs/"):
            sha = path.split("/")[-1]
            raw = self.blobs[sha]
            return {
                "sha": sha,
                "size": len(raw),
                "encoding": "base64",
                "content": encodebytes(raw).decode(),
            }
        raise AssertionError(f"unexpected GET {path}")


class WriterTests(unittest.TestCase):
    def test_default_transport_rejects_redirects_and_oversized_replies(self) -> None:
        site = Site()
        for status, message in ((307, "HTTP 307"), (200, "excessive")):
            with (
                self.subTest(status=status),
                patch.object(site_writer, "HTTPSConnection") as connect,
                patch.object(site_writer, "MAX_RESPONSE", 4),
            ):
                client = connect.return_value
                reply = client.getresponse.return_value.__enter__.return_value
                reply.status = status
                reply.read.return_value = b"12345"
                with self.assertRaisesRegex(ValueError, message):
                    site_writer.Batch(
                        token="site",
                        check_current=site.current,
                        check_catalog=site.catalog,
                    )
                connect.assert_called_once_with("api.github.com", timeout=30)
                client.request.assert_called_once()
                args = client.request.call_args.args
                self.assertEqual(args[:3], ("GET", "/repos/" + SITE, None))
                self.assertEqual(args[3]["Authorization"], "Bearer site")
                if status == 200:
                    reply.read.assert_called_once_with(5)

    def test_preflight_then_publish_once_from_current_publisher(self) -> None:
        site = Site()
        site.preflight()
        self.assertEqual(site.catalogs, 1)
        self.assertFalse(site.writes)
        self.assertEqual(site.publish(), URL)
        assert site.head
        commit = site.commits[site.head]
        self.assertEqual(site.trees[commit["tree"]["sha"]], BASE | ADDITIONS)
        self.assertEqual(site.publish(), URL)
        self.assertEqual(site.catalogs, 3)
        self.assertEqual(site.writes, WRITES)

    def test_single_site_revision_and_catalog_reads_for_the_batch(self) -> None:
        site = Site()
        batch = site.batch()
        writers = batch.preflight([GUIDE] * 128)
        self.assertEqual(site.catalogs, 128)
        self.assertEqual(sum(p.startswith("git/blobs/") for p in site.calls), 2)
        self.assertEqual(site.calls.count(MAIN), 1)
        site.main = site.commit(BASE | {PIN: ("100644", b"new pin")}, site.main)
        with self.assertRaisesRegex(ValueError, "main changed"):
            writers[0].publish()
        self.assertFalse(site.writes)

    def test_budget_stops_before_partial_branch_and_preserves_retries(self) -> None:
        site = Site()
        with patch.object(site_writer, "MAX_WRITES", len(WRITES) - 1):
            with self.assertRaisesRegex(ValueError, "write budget"):
                site.publish()
        self.assertFalse(site.writes)
        self.assertEqual(site.publish(), URL)
        with patch.object(site_writer, "MAX_WRITES", 0):
            self.assertEqual(site.publish(), URL)
        self.assertEqual(site.writes, WRITES)

    def test_retry_shares_one_first_parent_walk_and_historical_tree(self) -> None:
        site = Site()
        original = site.main
        old_tree = site.commits[original]["tree"]["sha"]
        for i in range(40):
            site.main = site.commit(BASE | {"news": ("100644", str(i).encode())}, site.main)
        batch = site.batch()
        for _ in range(128):
            self.assertIn(PIN, batch.parent_tree(original))
        self.assertEqual(sum(path.startswith("git/commits/") for path in site.calls), 41)
        self.assertEqual(site.calls.count(f"git/trees/{old_tree}?recursive=1"), 1)

    def test_site_identity_and_committed_catalog_required_for_both_calls(self) -> None:
        for key, value in (("id", 1), ("full_name", "Elsewhere/site")):
            site = Site()
            site.repo[key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "repository"):
                site.publish()
            self.assertFalse(site.writes)
        for path in (PACKAGE, PIN):
            for entry in (None, ("120000", b"link"), ("100755", b"x"), ("100644", b"stale")):
                site = Site()
                files = BASE.copy()
                if entry:
                    files[path] = entry
                else:
                    del files[path]
                site.main = site.commit(files)
                for run in (site.preflight, site.publish):
                    with (
                        self.subTest(path=path, entry=entry),
                        self.assertRaisesRegex(ValueError, "Refresh the site catalog.*New/Tools"),
                    ):
                        run()
                self.assertFalse(site.writes)
        site = Site()
        site.truncated = True
        with self.assertRaisesRegex(ValueError, "incomplete"):
            site.publish()
        self.assertFalse(site.writes)

    def test_reject_unapproved_paths_and_unexpected_staged_changes(self) -> None:
        site = Site()
        extra = GUIDE.paths() | {"README.md": b"changed"}
        with patch.object(Proposal, "paths", return_value=extra), self.assertRaises(ValueError):
            site.publish()
        self.assertFalse(site.writes)
        post = site.post

        def modified(path: str, data: Row) -> Row:
            result = post(path, data)
            if path == "git/trees":
                files = site.trees[result["sha"]] | {"README.md": ("100755", b"old")}
                return {"sha": site.tree(files)}
            return result

        with patch.object(site, "post", modified), self.assertRaisesRegex(ValueError, "branch"):
            site.publish()
        self.assertNotIn("git/refs", site.writes)

    def test_changed_registry_or_site_stops_before_each_write(self) -> None:
        for step in range(len(WRITES)):
            for registry in (True, False):
                site = Site()
                original = site.current

                def changed() -> None:
                    original()
                    if len(site.writes) == step:
                        if registry:
                            raise ValueError("registry changed")
                        site.main = site.commit(BASE, site.main)

                with (
                    self.subTest(step=step, registry=registry),
                    patch.object(site, "current", changed),
                    self.assertRaisesRegex(ValueError, "changed"),
                ):
                    site.publish()
                self.assertEqual(site.writes, WRITES[:step])

    def test_branch_changes_before_review_or_final_confirmation(self) -> None:
        for existing in (False, True):
            site = Site()
            site.head = site.commit(BASE | ADDITIONS, site.main)
            if existing:
                site.review()
            current = site.current

            def moved() -> None:
                current()
                if BRANCH in site.calls:
                    site.head = site.commit(BASE, site.main)

            with patch.object(site, "current", moved), self.assertRaisesRegex(ValueError, "branch"):
                site.publish()
            self.assertFalse(site.writes)

    def test_resume_interruption_after_unrelated_first_parent_advance(self) -> None:
        site = Site()
        post = site.post

        def interrupt(path: str, data: Row) -> Row:
            if path == "pulls":
                raise TimeoutError
            return post(path, data)

        with patch.object(site, "post", interrupt), self.assertRaises(TimeoutError):
            site.publish()
        head = site.head
        self.assertIsNotNone(head)
        new = BASE | {"README.md": ("100644", b"new")}
        site.main = site.commit(new, site.commit(BASE, site.main), site.commit(new))
        self.assertEqual(site.publish(), URL)
        self.assertEqual(site.head, head)
        self.assertEqual(site.writes, WRITES + ["pulls"])
        site.main = site.commit(new, site.main)
        site.pulls[0]["base"]["sha"] = site.main
        self.assertEqual(site.publish(), URL)
        self.assertEqual(site.writes, WRITES + ["pulls"])

    def test_verify_whole_delta_against_original_parent(self) -> None:
        new = BASE | {"README.md": ("100644", b"new")}
        removed = BASE.copy()
        del removed["README.md"]
        for original, branch in (
            (BASE, new),
            (BASE, removed),
            (BASE, BASE | {"other": ("100644", b"x")}),
            (BASE, BASE | {"README.md": ("100755", b"old")}),
            (BASE | {INDEX: ("100644", b"wrong")}, BASE),
        ):
            site = Site()
            parent = site.commit(original)
            site.head = site.commit(branch | ADDITIONS, parent)
            site.main = site.commit(new, parent)
            with self.subTest(branch=branch), self.assertRaisesRegex(ValueError, "branch"):
                site.publish()
            self.assertFalse(site.writes)

    def test_recheck_old_branch_catalog_before_opening_or_reusing_review(self) -> None:
        for orphan in (True, False):
            site = Site()
            old = BASE | {PACKAGE: ("100644", b"outdated advisory")}
            parent = site.commit(old)
            site.head = site.commit(old | ADDITIONS, parent)
            site.main = site.commit(BASE, parent)
            if not orphan:
                site.review()
            with self.subTest(orphan=orphan), self.assertRaisesRegex(ValueError, "stale guide"):
                site.publish()
            self.assertFalse(site.writes)
            site.main = site.commit(BASE | ADDITIONS, site.main)
            if site.pulls:
                site.pulls[0].update(state="closed", merged_at="2026-03-01T12:00:00Z")
            self.assertIn("Already merged", site.publish())

    def test_reject_untrusted_branch_bases_and_bound_history(self) -> None:
        for kind in ("second parent", "merge", "too old"):
            site = Site()
            old = site.main
            parents: tuple[str, ...] = (old,)
            if kind == "merge":
                parents = (old, site.commit(BASE))
            elif kind == "second parent":
                site.main = site.commit(BASE, site.commit(BASE), old)
            else:
                for _ in range(4):
                    site.main = site.commit(BASE, site.main)
            site.head = site.commit(BASE | ADDITIONS, *parents)
            with (
                self.subTest(kind=kind),
                patch.object(site_writer, "MAX_HISTORY", 2),
                self.assertRaisesRegex(ValueError, "parent"),
            ):
                site.publish()
            self.assertFalse(site.writes)

    def test_conflicting_current_or_branch_snapshot(self) -> None:
        partial = ADDITIONS.copy()
        del partial[INDEX]
        for changes in (
            partial,
            ADDITIONS | {INDEX: ("100644", FILES["index.md"].replace(b"\r", b""))},
            ADDITIONS | {INDEX: ("100755", FILES["index.md"])},
            ADDITIONS | {INDEX: ("120000", FILES["index.md"])},
            ADDITIONS | {GUIDE.directory + "/other": ("100644", b"x")},
            {GUIDE.directory: ("100644", b"file")},
            {INDEX.replace("report", "Report"): ("100644", b"case")},
        ):
            for main in (True, False):
                site = Site()
                if main:
                    site.head = site.commit(BASE | ADDITIONS, site.main)
                    site.main = site.commit(BASE | changes, site.main)
                else:
                    site.head = site.commit(BASE | changes, site.main)
                with self.subTest(main=main, changes=changes), self.assertRaises(ValueError):
                    site.publish()
                self.assertFalse(site.writes)

    def test_already_merged_requires_exact_snapshot_even_after_branch_deletion(self) -> None:
        site = Site()
        site.head = site.commit(BASE | ADDITIONS, site.main)
        site.review().update(state="closed", merged_at="2026-03-01T12:00:00Z")
        site.head = None
        with self.assertRaisesRegex(ValueError, "closed"):
            site.publish()
        site.main = site.commit(BASE | ADDITIONS, site.main)
        self.assertIn("Already merged", site.publish())
        site.pulls.clear()
        self.assertIn("Already merged", site.publish())
        site.head = site.commit(BASE | {"other": ("100644", b"extra")}, site.main)
        with self.assertRaisesRegex(ValueError, "branch"):
            site.publish()
        self.assertFalse(site.writes)

    def test_rejection_during_final_guard_stops_creation(self) -> None:
        site = Site()
        site.head = site.commit(BASE | ADDITIONS, site.main)
        current = site.current

        def reject() -> None:
            current()
            if BRANCH in site.calls:
                site.review().update(state="closed")

        with patch.object(site, "current", reject), self.assertRaisesRegex(ValueError, "closed"):
            site.publish()
        self.assertFalse(site.writes)
        self.assertEqual(len(site.pulls), 1)

    def test_rejection_during_creation_reports_conflict(self) -> None:
        site = Site()
        post = site.post

        def reject(path: str, data: Row) -> Row:
            if path == "pulls":
                site.review().update(state="closed")
            return post(path, data)

        with patch.object(site, "post", reject), self.assertRaisesRegex(ValueError, "multiple"):
            site.publish()
        self.assertEqual(len(site.pulls), 2)

    def test_closed_during_confirmation_never_reports_an_open_pr(self) -> None:
        for state in ("new", "orphan", "open"):
            site = Site()
            if state != "new":
                site.head = site.commit(BASE | ADDITIONS, site.main)
            if state == "open":
                site.review()
            current = site.current

            def reject() -> None:
                current()
                if site.pulls and any(p.startswith("pulls?") for p in site.calls):
                    site.pulls[0].update(state="closed")

            with (
                self.subTest(state=state),
                patch.object(site, "current", reject),
                self.assertRaisesRegex(ValueError, "closed"),
            ):
                site.publish()

    def test_closed_deleted_ambiguous_or_divergent_reviews(self) -> None:
        for change in ("closed", "deleted", "duplicate", "sha", "ref", "id", "full_name"):
            for side in ("base", "head"):
                site = Site()
                site.head = site.commit(BASE | ADDITIONS, site.main)
                pull = site.review()
                if change == "closed":
                    pull.update(state="closed")
                elif change == "deleted":
                    site.head = None
                    pull.update(state="closed")
                elif change == "duplicate":
                    site.pulls.append(pull)
                elif change in ("id", "full_name"):
                    pull[side]["repo"][change] = 99 if change == "id" else "Elsewhere/site"
                else:
                    pull[side][change] = "e" * 40
                with self.subTest(change=change, side=side), self.assertRaises(ValueError):
                    site.publish()
                self.assertFalse(site.writes)

    def test_concurrent_creation_and_lost_responses(self) -> None:
        for race in ("git/refs", "pulls", "both", "conflict"):
            site = Site()
            post = site.post

            def competing(path: str, data: Row) -> Row:
                if path == "git/refs" and race != "pulls":
                    files = BASE if race == "conflict" else BASE | ADDITIONS
                    site.head = site.commit(files, site.main)
                    if race == "both":
                        site.review()
                    raise ValueError("already exists")
                response = post(path, data)
                if path == "pulls" and race == "pulls":
                    raise TimeoutError
                return response

            with self.subTest(race=race), patch.object(site, "post", competing):
                if race == "conflict":
                    with self.assertRaises(ValueError):
                        site.publish()
                    self.assertFalse(site.pulls)
                else:
                    self.assertEqual(site.publish(), URL)
                    self.assertEqual(len(site.pulls), 1)
                self.assertEqual(
                    site.writes, WRITES[:-1] if race in ("both", "conflict") else WRITES
                )
