import json
import os
import unittest
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from registry_tools.contracts import parse
from registry_tools.indexes import files, generate, load_packages, update
from registry_tools.models import Package

from .fixtures import EXAMPLE, next_release, package, rename


class IndexTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "registry"
        self.source.mkdir()
        self.db = self.root / "plugin_db"
        self.package = package()
        self.original = self.package["releases"][0]

    def write(self, package: Package) -> Path:
        path = self.source / (package["repository"].lower() + ".json")
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(package), encoding="utf-8")
        return path

    def snapshot(self, directory: Path | None = None) -> dict[Path, bytes]:
        directory = directory or self.db
        return {p.relative_to(directory): p.read_bytes() for p in files(directory)}

    def test_empty_catalog_and_missing_input(self) -> None:
        update(self.root, check=False)
        self.assertEqual((self.db / "plugin_list_index.txt").read_bytes(), b"")
        self.assertEqual(
            parse("search", (self.db / "search-index.json").read_bytes())["releases"], []
        )
        self.source.rmdir()
        with self.assertRaisesRegex(ValueError, "directory"):
            update(self.root, check=False)

    def test_rename_and_withdrawal_round_trip(self) -> None:
        path = self.write(self.package)
        update(self.root, check=False)
        first = self.db / "packages/example/tools.json"
        self.assertEqual(parse("package", first.read_bytes())["repositoryId"], 100)
        path.unlink()
        self.original.update({"status": "withdrawn", "advisory": "Publisher withdrew this build"})
        self.write(rename(self.package, "New-Org/Tools"))
        update(self.root, check=False)
        update(self.root, check=True)
        self.assertFalse(first.exists())
        self.assertEqual((self.db / "plugin_list_index.txt").read_bytes(), b"new-org/tools\n")
        record = parse("package", (self.db / "packages/new-org/tools.json").read_bytes())
        self.assertEqual(record["repositoryId"], 100)
        self.assertEqual(record["releases"][0]["advisory"], self.original["advisory"])
        search = parse("search", (self.db / "search-index.json").read_bytes())
        row = search["releases"][0]
        self.assertEqual(row["status"], "withdrawn")
        self.assertEqual(row["repository"], "New-Org/Tools")
        self.assertNotIn("assets", row)
        self.assertEqual(row["plugins"]["check-service"], ["x86_64-unknown-linux-gnu"])

    def test_deterministic_order_and_no_rewrite(self) -> None:
        second = next_release()
        second["publishedAt"] = "2026-02-01T00:00:00Z"
        self.package["releases"].append(second)
        self.write(self.package)
        self.write(package("A/Other", offset=20))
        update(self.root, check=False)
        snapshot = self.snapshot()
        rows = parse("search", snapshot[Path("search-index.json")])["releases"]
        self.assertEqual(
            [(r["repository"], r["tag"]) for r in rows],
            [
                ("A/Other", "tools-v1.2.3"),
                ("example/tools", "tools-v1.2.4"),
                ("example/tools", "tools-v1.2.3"),
            ],
        )
        self.package["releases"].reverse()
        self.original["assets"].reverse()
        reordered = dict(reversed(list(self.package.items())))
        self.write(cast(Package, reordered))
        packages = load_packages(self.source)
        self.assertEqual(generate(packages), generate(dict(reversed(list(packages.items())))))
        update(self.root, check=True)
        with patch(
            "registry_tools.indexes.os.rename", side_effect=AssertionError("rewrote identical DB")
        ):
            update(self.root, check=False)
        self.assertEqual(snapshot, self.snapshot())

    def test_check_detects_missing_extra_and_modified_without_repair(self) -> None:
        self.write(self.package)
        update(self.root, check=False)
        (self.db / "search-index.json").unlink()
        (self.db / "untracked").write_bytes(b"extra")
        (self.db / "plugin_list_index.txt").write_bytes(b"wrong")
        before = self.snapshot()
        with self.assertRaisesRegex(
            ValueError, "plugin_list_index.txt, search-index.json, untracked"
        ):
            update(self.root, check=True)
        self.assertEqual(before, self.snapshot())

    def test_serialized_package_must_fit_host_before_replacing_snapshot(self) -> None:
        self.original["releaseNotes"] = "é"
        self.write(self.package)
        update(self.root, check=False)
        before = self.snapshot()
        size = len(before[Path("packages/example/tools.json")])
        with patch("registry_tools.indexes.MAX_CATALOG_FILE", size):
            update(self.root, check=True)
            self.original["releaseNotes"] = "€"
            self.write(self.package)
            with self.assertRaisesRegex(ValueError, "packages/example/tools.json exceeds"):
                update(self.root, check=False)
        self.assertEqual(before, self.snapshot())

    def test_cross_repository_id_collisions_fail_before_writes(self) -> None:
        self.write(self.package)
        update(self.root, check=False)
        before = self.snapshot()
        for kind, message in (
            ("repository", "duplicate repository ID: 100"),
            ("release", "duplicate release ID: 200"),
            ("asset", "duplicate asset ID: 301"),
            ("metadata", "duplicate asset ID: 300"),
        ):
            other = package(offset=20)
            release = other["releases"][0]
            if kind == "repository":
                other["repositoryId"] = 100
            elif kind == "release":
                release["releaseId"] = 200
            elif kind == "asset":
                release["assets"][0]["assetId"] = 301
            else:
                metadata = release["metadata"]
                assert "commit" not in metadata
                metadata["assetId"] = 300
            self.write(rename(other, "A/Other"))
            for check in (True, False):
                with self.subTest(kind=kind, check=check):
                    with self.assertRaisesRegex(ValueError, message):
                        update(self.root, check=check)
                    self.assertEqual(before, self.snapshot())

    def test_noncanonical_paths_fail_before_writes(self) -> None:
        self.write(self.package)
        update(self.root, check=False)
        before = self.snapshot()
        path = self.write(package("a/another", offset=20))
        path.rename(path.with_name("Another.json"))
        with self.assertRaisesRegex(ValueError, "expected a/another"):
            update(self.root, check=True)
        self.assertEqual(before, self.snapshot())

    def test_windows_paths_require_exact_case(self) -> None:
        class RegistryPath(PureWindowsPath):
            def read_bytes(self) -> bytes:
                return EXAMPLE

            def stat(self) -> SimpleNamespace:
                return SimpleNamespace(st_size=0)

        root = RegistryPath("registry")
        for name, message in (
            ("Example/Tools.json", "expected example/tools"),
            (".GitKeep", "unexpected registry path"),
        ):
            with (
                self.subTest(name=name),
                patch("registry_tools.indexes.files", return_value=[root / name]),
                self.assertRaisesRegex(ValueError, message),
            ):
                load_packages(cast(Path, root))

    def test_symlinks_cannot_escape_source_or_output(self) -> None:
        update(self.root, check=False)
        for directory in (self.source, self.db):
            with self.subTest(directory=directory):
                link = directory / "escape"
                link.symlink_to(self.root, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, "symlink"):
                    update(self.root, check=False)
                link.unlink()

    def assert_restored(self, error: type[BaseException], *, after_backup: bool = False) -> None:
        update(self.root, check=False)
        self.write(self.package)
        before = self.snapshot()
        rename_path = os.rename

        def interrupt(source: Path, destination: Path) -> None:
            if not after_backup and source.name == "new":
                raise error("interrupted")
            rename_path(source, destination)
            if after_backup and source == self.db:
                raise error("interrupted")

        with (
            patch("registry_tools.indexes.os.rename", side_effect=interrupt),
            self.assertRaisesRegex(error, "interrupted"),
        ):
            update(self.root, check=False)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(set(self.root.iterdir()), {self.source, self.db})

    def test_failed_replacement_restores_previous_database(self) -> None:
        self.assert_restored(OSError)

    def test_interrupt_after_backup_restores_previous_database(self) -> None:
        self.assert_restored(KeyboardInterrupt, after_backup=True)

    def test_interrupt_during_install_restores_previous_database(self) -> None:
        self.assert_restored(KeyboardInterrupt)

    def test_failed_rollback_preserves_previous_database(self) -> None:
        update(self.root, check=False)
        self.write(self.package)
        before = self.snapshot()
        rename_path = os.rename

        def fail_install_and_restore(source: Path, destination: Path) -> None:
            if destination == self.db:
                raise OSError(f"cannot move {source.name}")
            rename_path(source, destination)

        with (
            patch("registry_tools.indexes.os.rename", side_effect=fail_install_and_restore),
            self.assertRaisesRegex(OSError, "cannot move previous"),
        ):
            update(self.root, check=False)
        (backup,) = self.root.glob("*/previous")
        self.assertEqual(before, self.snapshot(backup))
