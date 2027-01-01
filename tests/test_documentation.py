"""Offline checks for the publisher guide tree and reviewed inventories."""

import json
import os
import subprocess
import sys
import unittest
from base64 import b64decode
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from registry_tools import ROOT, contracts, history, indexes
from registry_tools.documentation import (
    MAX_IMAGE,
    MAX_MARKDOWN,
    check_docs,
    preflight,
    validate_file,
    validate_path,
)
from registry_tools.models import DocsFile, Release

from .fixtures import next_release, package
from .test_contracts import MANIFEST, JsonObject

PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAMAAAADCAIAAADZSiLoAAAAE0lEQVR4nGOc7qTCAAZMEAqFBQAclwEDKOXMLAAAAABJRU5ErkJggg=="
)
COMMIT = "a" * 40

# Valid package evidence that cannot be rendered alongside the root index.md.
INVALID_OUTPUTS = (
    {"chart.png": PNG, "chart.png.md": b"Chart"},
    {"Foo.md": b"Start", "foo/next.md": b"Next"},
    {"index.html/next.md": b"Next"},
    {"guide/index.md": b"Guide", "guide/INDEX.HTML/chart.png": PNG},
    {"guide/page..md": b"Page"},
)


def record(path: str, data: bytes = b"# Guide\n") -> DocsFile:
    return {"path": path, "size": len(data), "sha256": sha256(data).hexdigest()}


class DeclarationTests(unittest.TestCase):
    def test_directory_and_file_boundaries(self) -> None:
        directory = "A" * 100 + "/" + "_" * 100 + "/" + "b" * 38
        self.assertEqual(len(directory), 240)
        for path in (directory, "x/" * 11 + "y", "Foo_1/guide-v1.0"):
            for spelling in (path, path + "/"):
                data: JsonObject = json.loads(MANIFEST)
                data["plugins"][0]["docsDir"] = spelling
                parsed = contracts.parse("release", indexes.encode(data))
                self.assertEqual(parsed, data)
                self.assertEqual(validate_path(spelling, directory=True), path)
        self.assertEqual(validate_path(directory[:-3] + ".md"), directory[:-3] + ".md")
        invalid_paths: tuple[object, ...] = (
            None,
            False,
            1,
            {},
            [],
            "",
            ".",
            "..",
            "/docs",
            "./docs",
            "docs/.",
            "docs//",
            "docs//help",
            "docs/../help",
            "x/./y",
            "docs\\help",
            "https://example.org/docs",
            "C:/docs",
            ".git",
            "docs/.hidden",
            "a./b",
            "a.",
            "a b",
            "a%2Fb",
            "café",
            "a\nb",
            "-a",
            "a/b:c",
            "a/con",
            "COM1.txt",
            "lPt9.foo/bar",
            "a" * 101,
            directory + "x",
            directory + "x/",
            "x/" * 12 + "y",
        )
        for invalid in invalid_paths:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                data = json.loads(MANIFEST)
                data["plugins"][0]["docsDir"] = invalid
                contracts.validate("release", data)

    def test_attribution_and_opted_in_names(self) -> None:
        data: JsonObject = json.loads(MANIFEST)
        first, second = data["plugins"]
        first["docsDir"] = "docs/report"
        second["docsDir"] = "docs/check"
        for target, field, bad in (
            (first, "name", "x" * 101),
            (second, "name", "REPORT"),
            (second, "docsDir", "Docs/check"),
            (second, "docs", "other"),
            (data, "version", "1.0." + "1" * 97),
            (data, "authors", ["  "]),
            (data, "license", " "),
            (data, "documentation", "http://example.org"),
            (data, "docsDir", "root"),
        ):
            with (
                self.subTest(field=field, value=bad),
                patch.dict(target, {field: bad}),
                self.assertRaises(ValueError),
            ):
                contracts.validate("release", data)
        first["name"] = "x" * 100
        data["version"] = "1.0." + "1" * 96
        contracts.validate("release", data)
        del data["license"]
        with self.assertRaisesRegex(ValueError, "license"):
            contracts.validate("release", data)
        del first["docsDir"], second["docsDir"]
        first["name"] += "x"
        data["version"] += "1"
        contracts.validate("release", data)

    def test_no_opt_in_needs_no_source_or_evidence(self) -> None:
        doc = package()
        release = doc["releases"][0]
        for model_only in (False, True):
            if model_only:
                del release["manifest"]["plugins"]
                release["assets"] = release["assets"][:1]
            contracts.validate("package", doc)
            self.assertEqual(preflight(release["manifest"], Path("missing")), {})
            extra = {"sourceCommit": COMMIT, "plugins": {"report": {"files": [record("index.md")]}}}
            with patch.dict(release, docs=extra):
                with self.assertRaises(ValueError):
                    contracts.validate("package", doc)

    def test_original_bytes_and_declared_formats(self) -> None:
        validate_file("index.md", b"x" * MAX_MARKDOWN)
        validate_file("images/a.png", PNG.ljust(MAX_IMAGE, b"\0"))
        for extension, header in (
            ("gif", b"GIF87a"),
            ("gif", b"GIF89a"),
            ("jpg", b"\xff\xd8\xff"),
            ("jpeg", b"\xff\xd8\xff"),
            ("webp", b"RIFF\x00\x00\x00\x00WEBP"),
        ):
            validate_file(f"a.{extension}", header + b"payload")
        for path, data in (
            ("a.md", b""),
            ("a.md", b"\0"),
            ("a.md", b"\xff"),
            ("a.md", b"x" * (MAX_MARKDOWN + 1)),
            ("a.png", PNG.ljust(MAX_IMAGE + 1, b"\0")),
            ("a.jpg", PNG),
            ("a.webp", b"RIFF1234WAVE"),
            ("a.gif", b"GIF"),
            ("a.png", b"not a png"),
            ("a.svg", b"<svg/>"),
            ("a.MD", b"x"),
            ("a.png/", PNG),
            ("a.md/../x.md", b"x"),
            ("NUL.md", b"x"),
        ):
            with self.subTest(path=path, size=len(data)), self.assertRaises(ValueError):
                validate_file(path, data)


class GuideTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.doc = package()
        self.release = self.doc["releases"][0]
        self.manifest = self.release["manifest"]
        self.report, self.check = self.manifest["plugins"]
        self.report["docsDir"] = "docs/report/"
        self.guide = self.root / "docs/report"
        self.guide.mkdir(parents=True)
        (self.guide / "index.md").write_bytes(b"# Guide\n")
        self.files = [record("index.md")]
        self.release["docs"] = {
            "sourceCommit": COMMIT,
            "plugins": {"report": {"files": self.files}},
        }

    def test_two_versions_preserve_assets_search_and_exact_per_release_evidence(self) -> None:
        setup = "# Café\r\n".encode()
        (self.guide / "guides").mkdir()
        (self.guide / "guides/setup.md").write_bytes(setup)
        (self.guide / "sample.png").write_bytes(PNG)
        self.check["docsDir"] = "docs/check"
        (self.root / "docs/check").mkdir()
        (self.root / "docs/check/index.md").write_bytes(b"# Check\n")
        inventory = preflight(self.manifest, self.root)
        self.assertEqual(
            inventory,
            {
                "report": {
                    "files": [
                        record("guides/setup.md", setup),
                        record("index.md"),
                        record("sample.png", PNG),
                    ]
                },
                "check-service": {"files": [record("index.md", b"# Check\n")]},
            },
        )
        self.release["docs"]["plugins"] = inventory
        raw = indexes.encode(self.manifest)
        self.release["metadata"].update({"size": len(raw), "sha256": sha256(raw).hexdigest()})
        contracts.verify_metadata(self.release, uploaded=raw, tagged=None)
        later = next_release()
        later["manifest"]["plugins"][0]["docsDir"] = "docs/report"
        (self.guide / "index.md").write_bytes(b"# New guide\n")
        raw = indexes.encode(later["manifest"])
        later["metadata"] = {
            "commit": "b" * 40,
            "size": len(raw),
            "sha256": sha256(raw).hexdigest(),
        }
        later["docs"] = {
            "sourceCommit": "b" * 40,
            "plugins": preflight(later["manifest"], self.root),
        }
        contracts.verify_metadata(later, uploaded=None, tagged=raw)
        self.doc["releases"].append(later)
        reviewed = contracts.parse("package", indexes.encode(self.doc))
        self.assertEqual(reviewed, self.doc)
        key = reviewed["repository"]
        generated = indexes.generate({key: reviewed})
        snapshot = contracts.parse("package", generated[f"packages/{key}.json"])
        selected = {r["manifest"]["version"]: r["docs"] for r in snapshot["releases"]}
        self.assertEqual(selected["1.2.3"], self.release["docs"])
        self.assertEqual(selected["1.2.4"], later["docs"])
        baseline = package()
        baseline["releases"].append(next_release())
        self.assertEqual(
            generated["search-index.json"], indexes.generate({key: baseline})["search-index.json"]
        )
        self.assertEqual(
            contracts.advertised_assets(self.manifest),
            contracts.advertised_assets(baseline["releases"][0]["manifest"]),
        )
        later["docs"]["plugins"]["report"]["files"][0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "changed release evidence"):
            history.check_history({key: reviewed}, {key: self.doc})

    def test_exact_closed_evidence(self) -> None:
        contracts.validate("package", self.doc)
        data: JsonObject = json.loads(indexes.encode(self.doc))
        release = data["releases"][0]
        docs = release["docs"]
        plugins = docs["plugins"]
        report = plugins["report"]
        file = report["files"][0]
        for target, field, bad in (
            (release, "docs", None),
            (release, "docs", {}),
            (docs, "extra", True),
            (docs, "sourceCommit", "A" * 40),
            (docs, "sourceCommit", "1" * 39),
            (docs, "plugins", {}),
            (docs, "plugins", {"REPORT": report}),
            (plugins, "report", None),
            (plugins, "check-service", report),
            (report, "unknown", 1),
            (report, "files", None),
            (report, "files", []),
            (file, "unknown", None),
            (file, "path", "Index.md"),
            (file, "path", "a/index.md"),
            (file, "size", 0),
            (file, "size", True),
            (file, "size", 1.0),
            (file, "size", MAX_MARKDOWN + 1),
            (file, "sha256", "A" * 64),
            (file, "sha256", "1" * 63),
            (file, "sha256", None),
        ):
            with self.subTest(field=field, value=bad), patch.dict(target, {field: bad}):
                with self.assertRaises(ValueError):
                    contracts.validate("package", data)
                with self.assertRaises(ValueError):
                    check_docs(cast(Release, release))
        del release["docs"]
        with self.assertRaisesRegex(ValueError, "docs"):
            contracts.validate("package", data)
        self.release["metadata"] = {"commit": "b" * 40, "size": 1, "sha256": "a" * 64}
        with self.assertRaisesRegex(ValueError, "sourceCommit"):
            contracts.validate("package", self.doc)

    def test_sorted_paths_prefixes_and_page_routes(self) -> None:
        for paths in (
            ["index.md", "a.md"],
            ["index.md", "index.md"],
            ["Index.md", "index.md"],
            ["Foo/a.md", "foo/b.md", "index.md"],
            ["a.md", "a.md/b.md", "index.md"],
            ["index.md", "intro.md", "intro/index.md"],
            ["A/B/index.md", "A/b.md", "index.md"],
            ["bad.MD", "index.md"],
            ["bad.md/", "index.md"],
            ["con.png", "index.md"],
        ):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                self.files[:] = [record(path) for path in paths]
                contracts.validate("package", self.doc)

    def test_shared_directory_requires_identical_files_and_proofs(self) -> None:
        self.check["docsDir"] = "docs/report"
        self.files.append(record("setup.md"))
        plugins = self.release["docs"]["plugins"]
        plugins["check-service"] = {"files": [record("index.md"), record("setup.md")]}
        contracts.validate("package", self.doc)
        for change in ({"size": 9}, {"sha256": "0" * 64}, {"path": "start.md"}):
            with (
                self.subTest(change=change),
                patch.dict(self.files[1], change),
                self.assertRaisesRegex(ValueError, "conflicting docs"),
            ):
                check_docs(self.release)
        self.files.pop()
        with self.assertRaisesRegex(ValueError, "conflicting docs"):
            contracts.validate("package", self.doc)

    def test_nested_directory_requires_exact_parent_subtree(self) -> None:
        self.check["docsDir"] = "docs/report/more"
        self.files.extend([record("more/index.md"), record("more2.md")])
        self.release["docs"]["plugins"]["check-service"] = {"files": [record("index.md")]}
        contracts.validate("package", self.doc)
        for case, subtree in (
            ("absent from parent", []),
            ("absent from child", [record("more/index.md"), record("more/setup.md")]),
            ("different bytes", [record("more/index.md", b"# Other\n")]),
            ("prefix case", [record("More/index.md")]),
            ("sibling directory", [record("more2/index.md")]),
        ):
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, "conflicting docs"):
                self.files[:] = sorted([record("index.md"), *subtree], key=lambda f: f["path"])
                check_docs(self.release)
        self.check["docsDir"] = "docs/report/more.md"
        self.files[:] = [record("index.md"), record("more.md")]
        with self.assertRaisesRegex(ValueError, "conflicting docs"):
            check_docs(self.release)

    def test_shared_directory_counts_towards_both_release_limits_twice(self) -> None:
        self.check["docsDir"] = "docs/report"
        for number in range(63):
            (self.guide / f"page{number}.md").write_bytes(b"x")
        inventories = preflight(self.manifest, self.root)
        self.release["docs"]["plugins"] = inventories
        contracts.validate("package", self.doc)
        inventories["report"]["files"].append(record("z.md"))
        with self.assertRaisesRegex(ValueError, "128 files"):
            check_docs(self.release)
        (self.guide / "z.md").write_bytes(b"x")
        with self.assertRaisesRegex(ValueError, "128 files"):
            preflight(self.manifest, self.root)
        for file in self.guide.iterdir():
            file.unlink()
        for path in ["index.md", *(f"a{i}.md" for i in range(7))]:
            (self.guide / path).write_bytes(b"x" * MAX_MARKDOWN)
        inventories = preflight(self.manifest, self.root)
        self.release["docs"]["plugins"] = inventories
        contracts.validate("package", self.doc)
        inventories["report"]["files"].append(record("z.md", b"x"))
        with self.assertRaisesRegex(ValueError, "8 MiB"):
            contracts.validate("package", self.doc)
        (self.guide / "z.md").write_bytes(b"x")
        with self.assertRaisesRegex(ValueError, "8 MiB"):
            preflight(self.manifest, self.root)

    def test_symlinks_nested_repositories_and_special_files(self) -> None:
        link = self.root / "alias"
        link.symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "symlinks"):
            preflight(self.manifest, link)
        for path in (self.guide.parent, self.guide, self.guide / "index.md"):
            original = path.rename(path.with_suffix(".original"))
            path.symlink_to(original)
            with self.subTest(link=path.name), self.assertRaises(ValueError):
                preflight(self.manifest, self.root)
            path.unlink()
            original.rename(path)
        marker = self.guide.parent / ".git"
        marker.write_text("gitdir: elsewhere\n")
        with self.assertRaisesRegex(ValueError, "nested repository"):
            preflight(self.manifest, self.root)
        marker.unlink()
        os.mkfifo(self.guide / "special.md")
        with self.assertRaisesRegex(ValueError, "regular"):
            preflight(self.manifest, self.root)

    def test_local_preflight_checks_every_file_and_page_route(self) -> None:
        for filename, raw, error in (
            ("x.png", b"not an image", "signature"),
            ("x.md", b"\xff", "UTF-8"),
            ("file.svg", b"<svg/>", "expected .md"),
        ):
            path = self.guide / filename
            path.write_bytes(raw)
            with self.subTest(filename=filename), self.assertRaisesRegex(ValueError, error):
                preflight(self.manifest, self.root)
            path.unlink()
        (self.guide / "setup").mkdir()
        (self.guide / "setup/index.md").write_bytes(b"# Setup\n")
        (self.guide / "setup.md").write_bytes(b"# Other setup\n")
        with self.assertRaisesRegex(ValueError, "duplicate documentation route"):
            preflight(self.manifest, self.root)

    def test_only_source_preflight_requires_portable_site_outputs(self) -> None:
        for extra in INVALID_OUTPUTS:
            with self.subTest(paths=list(extra)), TemporaryDirectory() as tmp:
                files = {"index.md": b"# Guide\n", **extra}
                self.files[:] = [record(path, data) for path, data in sorted(files.items())]
                contracts.validate("package", self.doc)
                for path, data in files.items():
                    source = Path(tmp) / self.report["docsDir"] / path
                    source.parent.mkdir(parents=True, exist_ok=True)
                    source.write_bytes(data)
                with self.assertRaisesRegex(ValueError, "output path"):
                    preflight(self.manifest, Path(tmp))

    def test_site_pages_can_share_directories_and_expand_past_source_limits(self) -> None:
        longest = ("a" * 19 + "/") * 11 + "b" * 17 + ".md"
        pages = [
            "Foo.md",
            "Foo/next.md",
            "guide/index.md",
            "guide/index/index.md",
            "Com0/LPT0.md",
            longest,
        ]
        for page in pages:
            source = self.guide / page
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(b"# Guide\n")
        files = preflight(self.manifest, self.root)["report"]["files"]
        self.assertEqual(files, [record(path) for path in sorted(["index.md", *pages])])

    def test_publisher_command_and_missing_directory_diagnostic(self) -> None:
        manifest = self.root / "dist/rusty-smithy.json"
        manifest.parent.mkdir()
        manifest.write_bytes(indexes.encode(self.manifest))
        args: list[str | Path] = [
            sys.executable,
            "-I",
            "-m",
            "registry_tools.contracts",
            "release",
            manifest,
            "--source-root",
            self.root,
        ]
        run = subprocess.run(args, cwd=ROOT, capture_output=True, check=True)
        self.assertIn(b"report: 1 documentation file, 8 bytes", run.stdout)
        self.guide.rename(self.root / "other")
        failed = subprocess.run(args, cwd=ROOT, capture_output=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn(b"report: missing or unsafe docsDir: docs/report", failed.stderr)
