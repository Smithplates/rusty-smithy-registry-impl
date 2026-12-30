import json
import os
import unittest
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from registry_tools import indexes
from registry_tools.models import Manifest, Package
from registry_tools.registration import prepare
from registry_tools.validation import load_snapshot, validate_candidate, validate_transition

from .fixtures import package, rename
from .test_release_verifier import MODEL, PACKAGE, RAW, REQUEST, ROOT, TAG, GitHub, Reply, Response


def catalog(root: Path, *packages: Package, aliases: dict[str, int] | None = None) -> Path:
    registry = root / "registry"
    registry.mkdir(parents=True)
    (registry / ".gitkeep").touch()
    for doc in packages:
        path = registry / (doc["repository"].lower() + ".json")
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(indexes.encode(doc))
    if aliases is not None:
        (root / "history").mkdir()
        (root / "history/aliases.json").write_bytes(
            indexes.encode({"schemaVersion": 1, "aliases": aliases})
        )
    indexes.update(root, check=False)
    return root


def withdraw(doc: Package) -> Package:
    doc["releases"][0].update({"status": "withdrawn", "advisory": "Payload unavailable"})
    return doc


class ValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.before, self.after = self.root / "base", self.root / "head"
        self.github = GitHub()

    def check(self) -> None:
        validate_candidate(self.before, self.after, transport=self.github, token="read-only")

    def test_prepare_new_then_repeat_with_reviewed_advisory(self) -> None:
        catalog(self.before)
        diff = prepare(self.before, self.after, REQUEST, transport=self.github)
        self.assertEqual(
            set(diff),
            {
                "registry/example/tools.json",
                "plugin_db/packages/example/tools.json",
                "plugin_db/plugin_list_index.txt",
                "plugin_db/search-index.json",
            },
        )
        self.assertEqual(json.loads(diff["registry/example/tools.json"]), PACKAGE)
        self.assertEqual(diff["plugin_db/plugin_list_index.txt"], "example/tools\n")
        self.assertEqual(self.github.paths().count(MODEL), 2)
        doc = package()
        release = doc["releases"][0]
        release.update({"status": "deprecated", "advisory": "Migrate soon"})
        release["assets"].reverse()
        reviewed = catalog(self.root / "reviewed", doc)
        validate_candidate(self.after, reviewed, transport=self.github)
        self.assertEqual(
            prepare(reviewed, self.root / "unused", REQUEST, transport=self.github), {}
        )
        self.github.routes[MODEL] = b"tampered"
        with self.assertRaises(ValueError):
            validate_candidate(reviewed, reviewed, transport=self.github)

    def test_prepare_identifies_failing_existing_release(self) -> None:
        old = package("old/publisher", offset=10)
        old["releases"][0]["tag"] = "publisher-v1"
        catalog(self.before, old)
        old_root = ROOT.replace(REQUEST["repository"], old["repository"])
        self.github.routes[old_root] = lambda: Response(status=404)
        with self.assertRaises(ValueError) as failure:
            prepare(self.before, self.after, REQUEST, transport=self.github)
        self.assertEqual(self.github.paths().count(MODEL), 2)
        self.assertEqual(
            str(failure.exception), "old/publisher:publisher-v1: repository: GitHub HTTP 404"
        )

    def test_preserve_old_and_reject_reused_version(self) -> None:
        old = withdraw(package(offset=10))
        old["repositoryId"] = 100
        old["releases"][0]["tag"] = "v1"
        catalog(self.before, old)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            prepare(self.before, self.after, REQUEST, transport=self.github)
        old["releases"][0]["manifest"]["version"] = "1.0.0"
        base = catalog(self.root / "approved", old, aliases={"example/old": 100})
        diff = prepare(base, self.after, REQUEST, transport=self.github)
        self.assertNotIn("plugin_db/plugin_list_index.txt", diff)
        self.assertEqual(
            json.loads(diff["registry/example/tools.json"])["releases"],
            old["releases"] + PACKAGE["releases"],
        )

    def test_withdrawal_retains_history_without_downloads(self) -> None:
        catalog(self.before, package())
        catalog(self.after, withdraw(package()))
        self.check()
        restored = package()
        restored["releases"][0]["advisory"] = "Fixed"
        with self.assertRaisesRegex(ValueError, "cannot restore"):
            validate_candidate(
                self.after, catalog(self.root / "restore", restored), transport=self.github
            )
        with self.assertRaisesRegex(ValueError, "cannot add a withdrawn"):
            validate_candidate(catalog(self.root / "empty"), self.after, transport=self.github)
        self.assertFalse(self.github.calls)

    def test_offline_replay_rejects_first_seen_withdrawn_even_after_move(self) -> None:
        initial = catalog(self.root / "empty")
        catalog(self.before, package("example/old"))
        catalog(self.after, withdraw(package()), aliases={"example/old": 100})
        validate_transition(initial, self.before)
        validate_transition(self.before, self.after)
        with self.assertRaisesRegex(ValueError, "cannot add a withdrawn"):
            validate_transition(initial, catalog(self.root / "skipped", withdraw(package())))
        with self.assertRaisesRegex(ValueError, "aliases"):
            validate_transition(self.after, catalog(self.root / "lost", withdraw(package())))
        (self.before / "plugin_db/search-index.json").write_bytes(b"corrupt")
        for pair in ((initial, self.before), (self.before, self.after)):
            with self.assertRaisesRegex(ValueError, "stale plugin_db"):
                validate_transition(*pair)

    def test_reject_forged_evidence_new_and_existing(self) -> None:
        fake = package()
        fake["releases"][0]["metadata"]["size"] += 1
        catalog(self.before, package())
        catalog(self.after, fake)
        with self.assertRaisesRegex(ValueError, "changed release evidence"):
            self.check()
        self.assertFalse(self.github.calls)
        with self.assertRaisesRegex(ValueError, "GitHub evidence differs"):
            validate_candidate(catalog(self.root / "empty"), self.after, transport=self.github)

    def test_move_and_permanent_reservations(self) -> None:
        catalog(self.before, package("example/old"), aliases={"example/first": 100})
        catalog(self.after, package(), aliases={"example/old": 100, "example/first": 100})
        by_id = "https://api.github.com/repositories/100"
        self.github.routes[by_id] = self.github.document("")
        self.check()
        self.assertIn(by_id, self.github.paths())
        self.github.routes[by_id] = dict(self.github.document(""), id=101)
        with self.assertRaisesRegex(ValueError, r"^example/tools \(ID 100\): repository move"):
            self.check()
        lost = catalog(self.root / "lost", package(), aliases={"example/old": 100})
        with self.assertRaisesRegex(ValueError, "aliases"):
            validate_candidate(self.before, lost, transport=self.github)
        with self.assertRaisesRegex(ValueError, "aliases"):
            validate_candidate(
                self.after, catalog(self.root / "gone", package()), transport=self.github
            )

    def test_dependency_must_be_previously_registered_and_still_selectable(self) -> None:
        dep = package("z/lib", offset=10)
        manifest: Manifest = json.loads(RAW)
        manifest["dependencies"] = [{"repository": "z/lib", "tag": TAG}]
        self.github.manifest(manifest)
        doc = self.github.verify({"z/lib": dep})
        catalog(self.before)
        catalog(self.after, doc, dep)
        with self.assertRaisesRegex(ValueError, "already be approved"):
            validate_transition(self.before, self.after)
        with self.assertRaisesRegex(ValueError, "already be approved"):
            self.check()
        initial = catalog(self.root / "prerequisite", dep)
        validate_transition(initial, self.after)
        withdrawn = catalog(self.root / "withdraw", doc, withdraw(dep))
        with self.assertRaisesRegex(ValueError, "unavailable dependency"):
            validate_transition(self.after, withdrawn)
        with self.assertRaisesRegex(ValueError, "unavailable dependency"):
            validate_candidate(self.after, withdrawn, transport=self.github)

    def test_only_old_manifests_can_use_former_dependency_names(self) -> None:
        dep = package("z/lib", offset=10)
        manifest: Manifest = json.loads(RAW)
        manifest["dependencies"] = [{"repository": "z/lib", "tag": TAG}]
        self.github.manifest(manifest)
        doc = self.github.verify({"z/lib": dep})
        catalog(self.before, doc, dep)
        moved = rename(deepcopy(dep), "z/new")
        catalog(self.after, doc, moved, aliases={"z/lib": 110})
        other = GitHub("z/new", offset=10)

        def transport(url: str, *, headers: dict[str, str], timeout: int) -> Reply:
            if url.endswith("/repositories/110"):
                return Response(json.dumps(other.document("")).encode())
            github = other if url.startswith(other.root) else self.github
            return github(url, headers=headers, timeout=timeout)

        validate_candidate(self.before, self.after, transport=transport)
        with self.assertRaisesRegex(ValueError, "already be approved"):
            validate_candidate(catalog(self.root / "one", dep), self.after, transport=transport)

        scratch = self.root / "retry"
        self.github.calls.clear()
        self.assertEqual(prepare(self.after, scratch, REQUEST, transport=transport), {})
        self.assertIn(MODEL, self.github.paths())
        self.assertFalse(scratch.exists())

        doc["releases"][0]["tag"] = "older"
        other_root = catalog(self.root / "other", doc, moved, aliases={"z/lib": 110})
        with self.assertRaisesRegex(ValueError, "unavailable dependency: z/lib"):
            prepare(other_root, scratch, REQUEST, transport=transport)

    def test_retry_rejects_unknown_alias_id_before_download(self) -> None:
        catalog(self.before, package(), aliases={"example/old": 999})
        with self.assertRaisesRegex(ValueError, "unknown repository ID for alias"):
            prepare(self.before, self.after, REQUEST, transport=self.github)
        self.assertFalse(self.github.calls)

    def test_windows_catalog_paths_require_exact_case(self) -> None:
        class SnapshotPath(PureWindowsPath):
            def is_dir(self) -> bool:
                return True

            def is_symlink(self) -> bool:
                return False

            def iterdir(self) -> Iterator[PureWindowsPath]:
                return (self / name for name in (registry, db, history))

            def read_bytes(self) -> bytes:
                return indexes.encode({"schemaVersion": 1, "aliases": {}})

        root = SnapshotPath("snapshot")
        for registry, db, history, filename in (
            ("registry", "plugin_db", "history", "Aliases.json"),
            ("registry", "plugin_db", "History", "aliases.json"),
            ("Registry", "plugin_db", "history", "aliases.json"),
            ("registry", "Plugin_db", "history", "aliases.json"),
        ):
            with (
                self.subTest(paths=(registry, db, history, filename)),
                patch.object(indexes, "update", return_value={}),
                patch.object(indexes, "files", return_value=[root / history / filename]),
                self.assertRaisesRegex(ValueError, "expected"),
            ):
                load_snapshot(cast(Path, root))

    def test_file_safety_and_indexes_on_both_sides(self) -> None:
        good = catalog(self.before)
        paths = [
            "registry/evil",
            "plugin_db/extra",
            "history",
            "history/aliases.json",
            "plugin_db/search-index.json",
        ]
        if os.name == "posix":
            paths.append("registry/.gitkeep")
        for index, path in enumerate(paths):
            bad = catalog(self.root / str(index))
            target = bad / path
            target.parent.mkdir(exist_ok=True)
            if path.endswith(".gitkeep"):
                target.chmod(0o755)
            elif target.exists():
                target.write_bytes(b"stale")
            else:
                target.symlink_to(good)
            for pair in ((good, bad), (bad, good)):
                with self.subTest(path=path, pair=pair), self.assertRaises(ValueError):
                    validate_candidate(*pair, transport=self.github)
        self.assertFalse(self.github.calls)
