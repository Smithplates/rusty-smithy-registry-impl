"""Collect and independently recheck plugin guides using simulated GitHub reads."""

import json
import unittest
from copy import deepcopy
from hashlib import sha1
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from registry_tools import documentation, registration
from registry_tools import release_verifier as verifier
from registry_tools.models import Release

from .fixtures import rename
from .test_documentation import INVALID_OUTPUTS, PNG, record
from .test_release_verifier import (
    COMMIT,
    META,
    PACKAGE,
    RAW,
    REF,
    RELEASE,
    REQUEST,
    GitHub,
    JsonObject,
    Response,
)
from .test_validation import catalog

GUIDE = "docs/report"
INDEX = "# Café\r\n\r\n[Setup](guides/setup.md)\r\n".encode()
SETUP = b"# Setup\n\n![Logo](../logo.png)\n"
REVISION = "/git/commits/" + COMMIT


def blob(data: bytes) -> str:
    return "/git/blobs/" + sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


class Guides(GitHub):
    def __init__(
        self,
        *,
        uploaded: bool = True,
        second: str | None = None,
        name: str = "example/tools",
    ) -> None:
        super().__init__(name)
        self.name = name
        self.trees: dict[str, JsonObject] = {}
        self.entries: dict[str, JsonObject] = {}
        root = self.tree("")
        self.routes[REVISION] = {"sha": COMMIT, "tree": {"sha": root["sha"]}}
        self.document(RELEASE)["target_commitish"] = "main"
        manifest: JsonObject = json.loads(RAW)
        manifest["plugins"][0]["docsDir"] = GUIDE + "/"
        if second:
            manifest["plugins"][1]["docsDir"] = second
        if uploaded:
            self.manifest(manifest)
            self.file(verifier.MANIFEST, b"ignored tagged metadata")
        else:
            self.assets.pop(0)
            self.file(verifier.MANIFEST, json.dumps(manifest).encode())
        self.file(GUIDE + "/index.md", INDEX)
        # No routes for unrelated trees or blobs, including siblings of the guide.
        self.add("vendor", mode="040000", type="tree", sha="f" * 40)
        self.add("docs/other", mode="120000", type="blob", sha="e" * 40)

    def tree(self, path: str) -> JsonObject:
        if path not in self.trees:
            oid = f"{len(self.trees) + 1:040x}"
            tree: JsonObject = {"sha": oid, "truncated": False, "tree": []}
            self.trees[path] = tree
            self.routes["/git/trees/" + oid] = tree
            if path:
                self.add(path, mode="040000", type="tree", sha=oid)
        return self.trees[path]

    def add(self, path: str, **fields: object) -> None:
        if path not in self.entries:
            parent, _, name = path.rpartition("/")
            self.entries[path] = {"path": name}
            self.tree(parent)["tree"].append(self.entries[path])
        self.entries[path].update(fields)

    def file(self, path: str, data: bytes) -> None:
        route = blob(data)
        self.add(path, mode="100644", type="blob", sha=route.rsplit("/", 1)[1], size=len(data))
        self.routes[route] = data

    def annotate(self, oid: str) -> None:
        ref = self.document(REF)
        self.routes["/git/tags/" + oid] = {"sha": oid, "object": ref["object"]}
        ref["object"] = {"type": "tag", "sha": oid}

    def reviewed(self) -> Release:
        release = self.verify()["releases"][0]
        self.calls.clear()
        return release

    def fetch(self, release: Release) -> dict[str, dict[str, bytes]]:
        return verifier.fetch_docs(self.name, 100, release, transport=self)


class CollectionTests(unittest.TestCase):
    def test_lightweight_and_annotated_tags_with_both_manifest_sources(self) -> None:
        for uploaded in (True, False):
            for annotated in (True, False):
                with self.subTest(uploaded=uploaded, annotated=annotated):
                    api = Guides(uploaded=uploaded, second="docs/check")
                    if annotated:
                        api.annotate("c" * 40)
                        api.annotate("d" * 40)
                    api.file(GUIDE + "/logo.png", PNG)
                    api.file(GUIDE + "/guides/setup.md", SETUP)
                    api.file("docs/check/index.md", SETUP)
                    release = api.verify()["releases"][0]
                    self.assertEqual(release["assets"], PACKAGE["releases"][0]["assets"])
                    self.assertEqual(release["manifest"]["plugins"][0]["docsDir"], GUIDE + "/")
                    self.assertEqual(
                        release["metadata"].get("commit"), None if uploaded else COMMIT
                    )
                    self.assertEqual(META in api.paths(), uploaded)
                    self.assertNotIn(blob(b"ignored tagged metadata"), api.paths())
                    self.assertEqual(api.paths().count(REVISION), 1)
                    self.assertEqual(api.paths().count("/git/trees/" + api.tree("")["sha"]), 1)
                    report = {"guides/setup.md": SETUP, "index.md": INDEX, "logo.png": PNG}
                    expected = {"report": report, "check-service": {"index.md": SETUP}}
                    self.assertEqual(
                        release["docs"],
                        {
                            "sourceCommit": COMMIT,
                            "plugins": {
                                name: {"files": [record(p, raw) for p, raw in files.items()]}
                                for name, files in expected.items()
                            },
                        },
                    )
                    api.calls.clear()
                    original = deepcopy(release)
                    self.assertEqual(api.fetch(release), expected)
                    self.assertEqual(release, original)
                    for path in [REVISION, blob(PNG), blob(SETUP), blob(INDEX)]:
                        self.assertEqual(api.paths().count(path), 1)
                    self.assertEqual(api.paths().count(REF), 2)
                    self.assertEqual(api.paths().count(RELEASE), 2)
                    for path, headers, _ in api.calls:
                        if path.startswith("/git/blobs/"):
                            self.assertEqual(headers["Accept"], "application/vnd.github.raw+json")
                        if path.startswith("/releases/assets/"):
                            self.assertEqual(path, META)

    def test_shared_and_nested_roots_read_each_tree_and_blob_once(self) -> None:
        report = {"index.md": INDEX, "more/index.md": SETUP}
        for second, files in ((GUIDE, report), (GUIDE + "/more/", {"index.md": SETUP})):
            with self.subTest(second=second):
                api = Guides(second=second)
                api.file(GUIDE + "/more/index.md", SETUP)
                release = api.reviewed()
                self.assertEqual(api.fetch(release), {"report": report, "check-service": files})
                for tree in api.trees.values():
                    self.assertEqual(api.paths().count("/git/trees/" + tree["sha"]), 1)
                for raw in (INDEX, SETUP):
                    self.assertEqual(api.paths().count(blob(raw)), 1)

    def test_registration_keeps_the_same_paths_and_detects_later_retag(self) -> None:
        api = Guides()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            base, after = catalog(root / "base"), root / "after"
            diff = registration.prepare(base, after, REQUEST, transport=api)
            # The new release and then the entire candidate are independently verified.
            self.assertEqual(api.paths().count(blob(INDEX)), 2)
            self.assertEqual(set(diff), set(registration.proposal_paths("example/tools")))
            reviewed = json.loads(diff["registry/example/tools.json"])["releases"][0]
            self.assertEqual(reviewed["docs"]["sourceCommit"], COMMIT)
            self.assertNotIn("docs", diff["plugin_db/search-index.json"])
            self.assertEqual(
                registration.prepare(after, root / "retry", REQUEST, transport=api), {}
            )
            other = "9" * 40
            api.document(REF)["object"]["sha"] = other
            api.routes["/git/commits/" + other] = api.document(REVISION) | {"sha": other}
            with self.assertRaisesRegex(ValueError, "evidence differs"):
                registration.prepare(after, root / "retry", REQUEST, transport=api)

    def test_no_opt_in_skips_source_reads(self) -> None:
        api = GitHub()
        release = api.verify()["releases"][0]
        self.assertNotIn("docs", release)
        self.assertNotIn(REVISION, api.paths())
        api.calls.clear()
        self.assertEqual(verifier.fetch_docs("example/tools", 100, release, transport=api), {})
        self.assertEqual(api.calls, [])

    def test_missing_or_ambiguous_directories_and_index(self) -> None:
        for path in ("docs", GUIDE, GUIDE + "/index.md"):
            for case in ("absent", "wrong case", "collision", "duplicate"):
                with self.subTest(path=path, case=case):
                    api = Guides()
                    entry = api.entries[path]
                    rows = api.tree(path.rpartition("/")[0])["tree"]
                    if case == "absent":
                        rows.remove(entry)
                    elif case == "wrong case":
                        entry["path"] = entry["path"].title()
                    elif case == "collision":
                        rows.append(entry | {"path": entry["path"].capitalize()})
                    else:
                        rows.append(entry)
                    with self.assertRaises(ValueError):
                        api.verify()

    def test_links_submodules_and_inconsistent_types(self) -> None:
        for path in ("docs", GUIDE, GUIDE + "/more", GUIDE + "/index.md"):
            for mode, kind in (("120000", "blob"), ("160000", "commit"), ("040000", "blob")):
                with self.subTest(path=path, mode=mode), self.assertRaises(ValueError):
                    api = Guides()
                    api.file(GUIDE + "/more/setup.md", SETUP)
                    api.entries[path].update(mode=mode, type=kind)
                    api.verify()

    def test_invalid_git_responses_never_supply_partial_docs(self) -> None:
        api = Guides()
        release = api.reviewed()
        for target, field, value in (
            (api.document(REVISION), "sha", "d" * 40),
            (api.tree(""), "truncated", True),
            (api.tree("docs"), "sha", "d" * 40),
            (api.tree(GUIDE), "truncated", 0),
            (api.tree(GUIDE), "tree", {}),
            (api.entries[GUIDE], "sha", "../other"),
            (api.entries[GUIDE + "/index.md"], "sha", "B" * 40),
        ):
            with self.subTest(field=field), patch.dict(target, {field: value}):
                with self.assertRaises(ValueError):
                    api.fetch(release)

    def test_missing_tree_or_blob_stops_collection(self) -> None:
        api = Guides()
        api.file(GUIDE + "/more/setup.md", SETUP)
        for path in ("/git/trees/" + api.tree(GUIDE + "/more")["sha"], blob(SETUP)):
            with (
                self.subTest(path=path),
                patch.dict(api.routes, {path: lambda: Response(status=404)}),
            ):
                with self.assertRaisesRegex(ValueError, "HTTP 404"):
                    api.verify()
        api.tree(GUIDE + "/more")["tree"].clear()
        with self.assertRaisesRegex(ValueError, "empty documentation tree"):
            api.verify()

    def test_invalid_paths_formats_and_duplicate_routes(self) -> None:
        for name, data in (
            ("../index.md", INDEX),
            ("unsafe/child.md", INDEX),
            ("CON.md", INDEX),
            ("file.MD", INDEX),
            ("file.html", INDEX),
            ("file.md", b"\xff"),
            ("file.md", b"text\0"),
            ("logo.jpg", PNG),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                api = Guides()
                api.file(GUIDE + "/file.md", data)
                api.entries[GUIDE + "/file.md"]["path"] = name
                api.verify()
        for paths in (
            ("Intro/a.md", "intro/b.md"),
            ("A.md/intro.md", "a.md"),
            ("setup.md", "setup/index.md"),
            ("guide/setup.md", "guide/setup/index.md"),
        ):
            with self.subTest(paths=paths):
                api = Guides()
                for path in paths:
                    api.file(GUIDE + "/" + path, SETUP)
                with self.assertRaises(ValueError):
                    api.verify()
                self.assertFalse(any(path.startswith("/git/blobs/") for path in api.paths()))

    def test_invalid_site_outputs_stop_registration_and_refetch_before_any_guide_blob(self) -> None:
        for extra in INVALID_OUTPUTS:
            with self.subTest(paths=list(extra)):
                api = Guides(second="docs/check")
                api.file("docs/check/index.md", SETUP)
                release = api.reviewed()
                files = release["docs"]["plugins"]["check-service"]["files"]
                for path, data in extra.items():
                    api.file("docs/check/" + path, data)
                    files.append(record(path, data))
                files.sort(key=lambda file: file["path"])
                with self.assertRaisesRegex(ValueError, "output path"):
                    api.verify()
                with self.assertRaisesRegex(ValueError, "output path"):
                    api.fetch(release)
                tree = "/git/trees/" + api.tree("docs/check")["sha"]
                self.assertEqual(api.paths().count(tree), 2)
                self.assertFalse(any(path.startswith("/git/blobs/") for path in api.paths()))

    def test_invalid_sizes_stop_before_guide_downloads(self) -> None:
        for name, size in (
            ("index.md", 0),
            ("index.md", True),
            ("index.md", documentation.MAX_MARKDOWN + 1),
            ("logo.png", documentation.MAX_IMAGE + 1),
        ):
            with self.subTest(name=name, size=size):
                api = Guides()
                api.file(GUIDE + "/logo.png", PNG)
                api.entries[GUIDE + "/" + name]["size"] = size
                with self.assertRaises(ValueError):
                    api.verify()
                self.assertFalse(any(path.startswith("/git/blobs/") for path in api.paths()))

    def test_declared_size_is_enforced_on_streams_and_cached_blobs(self) -> None:
        api = Guides()
        api.routes[blob(INDEX)] = INDEX + b"!"
        with self.assertRaisesRegex(ValueError, "size limit"):
            api.verify()
        api = Guides()
        api.file(GUIDE + "/other.md", INDEX)
        api.entries[GUIDE + "/other.md"]["size"] += 1
        with self.assertRaisesRegex(ValueError, "inconsistent Git blob size"):
            api.verify()
        self.assertEqual(api.paths().count(blob(INDEX)), 1)

    def test_shared_files_count_twice_against_both_release_limits(self) -> None:
        for count, raw in ((64, b"x"), (8, b"x" * documentation.MAX_MARKDOWN)):
            with self.subTest(count=count):
                api = Guides(second=GUIDE)
                api.file(GUIDE + "/index.md", raw)
                for i in range(1, count):
                    api.file(f"{GUIDE}/page{i}.md", raw)
                api.verify()
                self.assertEqual(api.paths().count(blob(raw)), 1)
                api.calls.clear()
                api.file(GUIDE + "/extra.md", b"x")
                with self.assertRaisesRegex(ValueError, "128 files or 8 MiB"):
                    api.verify()
                self.assertNotIn(blob(raw), api.paths())

    def test_full_file_budget_with_distinct_nested_directories(self) -> None:
        api = Guides()
        for i in range(1, documentation.MAX_FILES):
            api.file(f"{GUIDE}/part{i}/guide/index.md", f"# Part {i}".encode())
        release = api.reviewed()
        self.assertEqual(len(api.fetch(release)["report"]), 128)
        self.assertEqual(sum(p.startswith("/git/trees/") for p in api.paths()), 257)

    def test_tree_limits_apply_across_plugins_before_reading_blobs(self) -> None:
        api = Guides(second="docs/check")
        api.file("docs/check/index.md", SETUP)
        root_size = len(json.dumps(api.tree("")).encode())
        for limit, value, reads in (("MAX_TREES", 3, 3), ("MAX_TREE_BYTES", root_size, 1)):
            with self.subTest(limit=limit), patch.object(verifier, limit, value):
                api.calls.clear()
                with self.assertRaisesRegex(ValueError, "tree read limits"):
                    api.verify()
                self.assertEqual(sum(p.startswith("/git/trees/") for p in api.paths()), reads)
                self.assertNotIn(blob(INDEX), api.paths())


class RecheckTests(unittest.TestCase):
    def test_current_canonical_repository_after_a_move(self) -> None:
        package = rename(Guides().verify(), "New-Owner/Tools")
        release = package["releases"][0]
        release.update({"status": "deprecated", "advisory": "Use the new version"})
        moved = Guides(name=package["repository"])
        self.assertEqual(moved.fetch(release), {"report": {"index.md": INDEX}})
        for change in ({"id": 101}, {"full_name": "new-owner/tools"}, {"private": True}):
            with self.subTest(change=change), patch.dict(moved.document(""), change):
                moved.calls.clear()
                with self.assertRaises(ValueError):
                    moved.fetch(release)
                self.assertEqual(moved.paths(), [""])

    def test_changed_release_tag_or_upload_before_fetch(self) -> None:
        api = Guides()
        release = api.reviewed()
        for row, change in (
            (api.document(REF)["object"], {"sha": "e" * 40}),
            (api.document(RELEASE), {"id": 201, "url": api.root + "/releases/201"}),
            (api.document(RELEASE), {"published_at": "2026-01-03T00:00:00Z"}),
            (api.document(RELEASE), {"draft": True}),
            (api.assets[-1], {"id": 305, "url": api.root + "/releases/assets/305"}),
            (api.assets[0], {"digest": "sha256:" + "0" * 64}),
        ):
            with self.subTest(change=change), patch.dict(row, change):
                with self.assertRaises(ValueError):
                    api.fetch(release)
                self.assertNotIn(REVISION, api.paths())
        api.assets[-1]["digest"] = None
        api.routes[META] = api.payload(META).replace(b"1.2.3", b"1.2.4")
        with self.assertRaisesRegex(ValueError, "manifest changed"):
            api.fetch(release)

    def test_switching_manifest_source_fails_before_any_file_read(self) -> None:
        for uploaded in (False, True):
            with self.subTest(uploaded=uploaded):
                release = Guides(uploaded=uploaded).reviewed()
                api = Guides(uploaded=not uploaded)
                with self.assertRaisesRegex(ValueError, "provenance changed"):
                    api.fetch(release)
                self.assertNotIn(META, api.paths())
                self.assertNotIn(REVISION, api.paths())

    def test_recheck_after_last_guide_blob_in_both_readers(self) -> None:
        for registration_read in (True, False):
            for change in ("repository", "release", "inventory", "tag object"):
                with self.subTest(registration=registration_read, change=change):
                    api = Guides()
                    release = api.reviewed()

                    def replace() -> Response:
                        if change == "repository":
                            api.document("")["id"] += 1
                        elif change == "release":
                            api.document(RELEASE)["published_at"] = "2026-01-03T00:00:00Z"
                        elif change == "inventory":
                            api.assets[0]["size"] += 1
                        else:
                            api.annotate("d" * 40)  # Same peeled commit, different tag object.
                        return Response(INDEX)

                    api.routes[blob(INDEX)] = replace
                    with self.assertRaisesRegex(ValueError, "changed"):
                        if registration_read:
                            api.verify()
                        else:
                            api.fetch(release)

    def test_changed_inventory_and_same_size_substitutions(self) -> None:
        for change in ("missing", "extra", "size", "blob", "digest"):
            with self.subTest(change=change):
                api = Guides()
                api.file(GUIDE + "/logo.png", PNG)
                release = api.reviewed()
                if change == "missing":
                    api.tree(GUIDE)["tree"].remove(api.entries[GUIDE + "/logo.png"])
                elif change == "extra":
                    api.file(GUIDE + "/new.md", SETUP)
                elif change == "size":
                    api.entries[GUIDE + "/index.md"]["size"] += 1
                elif change == "blob":
                    api.routes[blob(INDEX)] = b"x" * len(INDEX)
                else:
                    api.file(GUIDE + "/index.md", b"x" * len(INDEX))
                with self.assertRaises(ValueError):
                    api.fetch(release)
                if change in ("missing", "extra", "size"):
                    self.assertNotIn(blob(INDEX), api.paths())
                    self.assertNotIn(blob(SETUP), api.paths())

    def test_reviewed_evidence_is_validated_and_compared(self) -> None:
        api = Guides(uploaded=False)
        release = api.reviewed()
        docs = release["docs"]
        with patch.dict(docs, sourceCommit="e" * 40), self.assertRaises(ValueError):
            api.fetch(release)
        self.assertEqual(api.calls, [])
        docs["plugins"]["report"]["files"][0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "approved evidence"):
            api.fetch(release)
        self.assertIn(blob(INDEX), api.paths())
        del release["docs"]
        api.calls.clear()
        with self.assertRaises(ValueError):
            api.fetch(release)
        self.assertEqual(api.calls, [])

    @patch("registry_tools.release_verifier.time.sleep")
    def test_interrupted_blob_restarts_and_exhaustion_returns_no_partial_result(
        self, sleep: Mock
    ) -> None:
        api = Guides()
        release = api.reviewed()
        path = blob(INDEX)

        def interrupted() -> Response:
            return Response(INDEX[:5], status=200, **{"Content-Length": str(len(INDEX))})

        api.routes[path] = interrupted
        with self.assertRaisesRegex(ValueError, "IncompleteRead after three attempts"):
            api.fetch(release)
        self.assertEqual(api.paths().count(path), 3)
        self.assertEqual(sleep.call_count, 2)
        replies = [Response(INDEX), interrupted()]
        api.routes[path] = replies.pop
        self.assertEqual(api.fetch(release), {"report": {"index.md": INDEX}})
        self.assertEqual(api.paths().count(path), 5)
