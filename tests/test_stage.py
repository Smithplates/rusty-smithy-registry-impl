"""Stage publisher inputs without credentials, network access or Cargo."""

import os
import subprocess
import sys
import unittest
from contextlib import chdir
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from registry_tools import indexes, publisher
from registry_tools.release_verifier import MANIFEST, MAX_ASSET
from scripts import stage

from .fixtures import package
from .test_contracts import TAGS

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "Smithplates/smithplates-cli-rust"
MODEL = "models/smithplates.cli.smithy"
BINARY = "target/release/smithplates-cli-rust"
TARGET = "x86_64-unknown-linux-gnu"
CARGO = """\
[package]
name = "smithplates-cli-rust"
version = "0.1.0"
description = "Example provider"
license = "MIT"
authors = ["Ignored"]
"""


class StageActionTests(unittest.TestCase):
    def setUp(self) -> None:
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(root))
        self.enterContext(
            patch.dict(
                os.environ,
                GITHUB_REPOSITORY=REPOSITORY,
                GITHUB_EVENT_NAME="pull_request",
                GITHUB_REF="refs/pull/1/merge",
                GITHUB_REF_TYPE="branch",
            )
        )
        self.cargo = Path("Cargo.toml")
        self.cargo.write_text(CARGO)
        self.model = Path(MODEL)
        self.model.parent.mkdir()
        self.model.write_bytes(b'$version: "2"\r\nnamespace example\r\n')
        self.binary = Path(BINARY)
        self.binary.parent.mkdir(parents=True)
        self.binary.write_bytes(b"\x7fELF\x00fixture\xff")
        self.binary.chmod(0o755)
        self.dist = Path("dist")

    def test_action_isolated_from_checkout_and_preserves_model_bytes(self) -> None:
        action = ROOT / "actions/stage/action.yml"
        spec = action.read_text()
        for name in ("model", "binary", "dependencies"):
            self.assertIn(f"{name.upper()}: ${{{{ inputs.{name} }}}}", spec)
        self.assertIn("DOCS_DIR: ${{ inputs.docs-dir }}", spec)
        self.assertIn('run: python3 -I "$GITHUB_ACTION_PATH/../../scripts/stage.py"', spec)
        self.assertNotIn("token", spec.lower())
        self.assertNotIn("uses:", spec)

        Path("tomllib.py").write_text("raise AssertionError('checkout import')\n")
        shadow = Path("src/registry_tools")
        shadow.mkdir(parents=True)
        (shadow / "__init__.py").write_text("raise AssertionError('publisher package')\n")
        self.cargo.write_text(CARGO.replace("smithplates-cli-rust", "smithplates-cli"))
        subprocess.run(
            [sys.executable, "-I", "-B", "-S", ROOT / "scripts/stage.py"],
            env={"MODEL": MODEL, "PYTHONPATH": str(Path.cwd())},
            check=True,
        )
        manifest, files, _ = publisher.read_stage(self.dist)
        self.assertEqual(set(files), {MANIFEST, self.model.name})
        self.assertEqual(files[self.model.name].read_bytes(), self.model.read_bytes())
        self.assertEqual(files[self.model.name].stat().st_mode & 0o111, 0)
        digest = sha256(self.model.read_bytes()).hexdigest()
        self.assertEqual(
            manifest,
            {
                "schemaVersion": 1,
                "authors": ["Smithplates contributors"],
                "name": "smithplates-cli",
                "description": "Example provider",
                "version": "0.1.0",
                "license": "MIT",
                "models": [{"asset": self.model.name, "sha256": digest}],
            },
        )
        self.assertEqual(files[MANIFEST].read_bytes(), indexes.encode(manifest))
        publisher.check_stage(self.dist, "Smithplates/smithplates-cli", {})

    def test_docs_are_checked_in_the_checkout_and_never_staged(self) -> None:
        docs = Path("docs/guide")
        (docs / "pages").mkdir(parents=True)
        (docs / "index.md").write_bytes(b"[Setup](pages/setup.md)\n")
        (docs / "pages/setup.md").write_bytes(b"# Setup\n")
        subprocess.run(
            [sys.executable, "-I", "-B", "-S", ROOT / "scripts/stage.py"],
            env={"BINARY": BINARY, "DOCS_DIR": "docs/guide/"},
            check=True,
        )
        manifest, files, _ = publisher.read_stage(self.dist)
        self.assertEqual(manifest["plugins"][0]["docsDir"], "docs/guide/")
        self.assertEqual(set(files), {MANIFEST, f"smithplates-cli-rust-{TARGET}"})
        self.assertEqual(files[MANIFEST].read_bytes(), indexes.encode(manifest))
        publisher.check_stage(self.dist, REPOSITORY, {})

    def test_bad_docs_never_create_dist(self) -> None:
        with self.assertRaisesRegex(ValueError, "plugin binary"):
            stage.stage(MODEL, "", "", "docs")
        for directory in ("", "../docs", "docs//", "missing"):
            with self.subTest(directory=directory), self.assertRaisesRegex(ValueError, "docsDir"):
                stage.stage("", BINARY, "", directory)
        Path("docs").mkdir()
        with self.assertRaisesRegex(ValueError, "index.md"):
            stage.stage("", BINARY, "", "docs")
        Path("docs/index.md").write_bytes(b"# Setup\n")
        self.cargo.write_text(CARGO.replace('license = "MIT"', ""))
        with self.assertRaisesRegex(ValueError, "license"):
            stage.stage("", BINARY, "", "docs")
        self.assertFalse(self.dist.exists())

    def test_missing_action_sources_cannot_fall_back_to_installed_package(self) -> None:
        script = Path("incomplete/scripts/stage.py")
        script.parent.mkdir(parents=True)
        script.write_bytes((ROOT / "scripts/stage.py").read_bytes())
        result = subprocess.run(
            [sys.executable, "-I", "-B", script], env={"MODEL": MODEL}, capture_output=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.dist.exists())

    def test_binary_with_mixed_prerequisites_and_matching_tag(self) -> None:
        central = "Smithplates/Smithplates"
        cli = "Smithplates/smithplates-cli"
        with patch.dict(os.environ, GITHUB_EVENT_NAME="push", GITHUB_REF="refs/tags/v0.1.0"):
            stage.stage("", BINARY, f"{central}:rust-v0.1.0\n{cli}:v0.1.0\n")

        manifest, files, _ = publisher.read_stage(self.dist)
        filename = f"smithplates-cli-rust-{TARGET}"
        self.assertEqual(set(files), {MANIFEST, filename})
        self.assertEqual(files[filename].read_bytes(), self.binary.read_bytes())
        self.assertEqual(files[filename].stat().st_mode & 0o111, 0o111)
        self.assertNotIn("models", manifest)
        digest = sha256(self.binary.read_bytes()).hexdigest()
        self.assertEqual(
            manifest["plugins"],
            [
                {
                    "name": "smithplates-cli-rust",
                    "protocol": "smithy-run-v1",
                    "args": ["--settings", "{settings}", "--output", "{output}"],
                    "targets": {TARGET: {"asset": filename, "sha256": digest}},
                }
            ],
        )
        self.assertEqual(
            manifest["dependencies"],
            [{"repository": central, "tag": "rust-v0.1.0"}, {"repository": cli, "tag": "v0.1.0"}],
        )
        approved = {central.lower(): package(central), cli.lower(): package(cli, offset=10)}
        approved[cli.lower()]["releases"][0]["tag"] = "v0.1.0"
        with self.assertRaisesRegex(ValueError, "unavailable dependency"):
            publisher.check_stage(self.dist, REPOSITORY, approved)
        approved[central.lower()]["releases"][0]["tag"] = "rust-v0.1.0"
        publisher.check_stage(self.dist, REPOSITORY, approved)

    def reject(self, model: str = MODEL, binary: str = "", dependencies: str = "") -> None:
        with self.assertRaises(ValueError):
            stage.stage(model, binary, dependencies)
        self.assertFalse(os.path.lexists(self.dist))

    def test_one_safe_model_or_matching_release_binary(self) -> None:
        self.reject("")
        self.reject(MODEL, BINARY)
        for path in (
            str(self.model.absolute()),
            f"./{MODEL}",
            f"models/../{MODEL}",
            f"models//{self.model.name}",
            "models/a.json",
            "models/CON.smithy",
            "models/a b.smithy",
            "models/a.smithy\n",
        ):
            with self.subTest(model=path):
                self.reject(path)
        for path in ("target/release/other", "target/debug/smithplates-cli-rust", f"./{BINARY}"):
            with self.subTest(binary=path):
                self.reject("", path)
        self.binary.chmod(0o644)
        self.reject("", BINARY)
        with self.assertRaises(FileNotFoundError):
            stage.stage("models/missing.smithy", "", "")
        self.assertFalse(self.dist.exists())

    def test_no_symlinks_special_files_or_empty_or_oversize_uploads(self) -> None:
        for path, model, binary in (
            (self.cargo, MODEL, ""),
            (self.model, MODEL, ""),
            (self.model.parent, MODEL, ""),
            (self.binary, "", BINARY),
            (self.binary.parent, "", BINARY),
            (self.binary.parent.parent, "", BINARY),
        ):
            with self.subTest(link=path):
                original = path.rename(path.with_suffix(".original"))
                path.symlink_to(original.absolute())
                self.reject(model, binary)
                path.unlink()
                original.rename(path)
        self.model.write_bytes(b"")
        self.reject()
        with self.model.open("wb") as stream:
            stream.truncate(MAX_ASSET + 1)
        self.reject()
        self.model.unlink()
        os.mkfifo(self.model)
        self.reject()

    def test_existing_dist_is_never_reused(self) -> None:
        self.dist.mkdir()
        with self.assertRaises(FileExistsError):
            stage.stage(MODEL, "", "")
        self.dist.rmdir()
        self.dist.symlink_to("models")
        with self.assertRaises(FileExistsError):
            stage.stage(MODEL, "", "")
        self.assertEqual(list(self.model.parent.iterdir()), [self.model])

    def test_cargo_metadata_and_normal_versions(self) -> None:
        for version in ("01.2.3", "1.0", "v1.2.3", "1.2.3-rc", "1.2.3+build"):
            with self.subTest(version=version):
                self.cargo.write_text(CARGO.replace("0.1.0", version))
                self.reject()
        for data in (
            "[workspace]\n",
            CARGO.replace('"0.1.0"', "{workspace = true}"),
            CARGO.replace("smithplates-cli-rust", "../invalid"),
            CARGO.replace("Example provider", " "),
            CARGO.replace("Example provider", "a\\nb"),
        ):
            with self.subTest(data=data):
                self.cargo.write_text(data)
                self.reject()

    def test_tag_push_uses_the_full_ref_but_dispatch_can_rehearse(self) -> None:
        for tag in ("v0.1.1", "0.1.0", "rust-v0.1.0", "v0.1.0\n"):
            with (
                self.subTest(tag=tag),
                patch.dict(os.environ, GITHUB_EVENT_NAME="push", GITHUB_REF=f"refs/tags/{tag}"),
            ):
                self.reject()
        with patch.dict(os.environ, GITHUB_EVENT_NAME="push", GITHUB_REF_TYPE="tag"):
            self.reject()
        with patch.dict(
            os.environ, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/tags/v0.0.1"
        ):
            stage.stage(MODEL, "", "")

    def test_version_tag_limit_counts_the_prefix_even_before_a_push(self) -> None:
        version = "1.2." + "3" * 250
        tag = f"v{version}"
        self.assertEqual(len(tag), 255)
        self.cargo.write_text(CARGO.replace("0.1.0", version + "3"))
        self.reject()
        with patch.dict(os.environ, GITHUB_EVENT_NAME="push", GITHUB_REF=f"refs/tags/{tag}3"):
            self.reject()

        self.cargo.write_text(CARGO.replace("0.1.0", version))
        with patch.dict(os.environ, GITHUB_EVENT_NAME="push", GITHUB_REF=f"refs/tags/{tag}"):
            stage.stage(MODEL, "", "")
        manifest, _, _ = publisher.read_stage(self.dist)
        self.assertEqual(manifest["version"], version)

    def test_dependency_limits_match_catalog_requests(self) -> None:
        repository = "A" * 39 + "/" + "R" * 100
        tag = "v" * 255
        (dependency,) = stage.parse_dependencies(f"{repository}:{tag}")
        self.assertEqual(dependency, {"repository": repository, "tag": tag})
        publisher.request(repository, tag)
        for repo, value in (
            (repository, tag + "x"),
            ("a" + repository, tag),
            (repository + "r", tag),
        ):
            with self.subTest(repo=repo, tag=value):
                self.reject(dependencies=f"{repo}:{value}")
                with self.assertRaises(ValueError):
                    publisher.request(repo, value)

    def test_exact_dependency_tags_match_v1_examples(self) -> None:
        for tag in TAGS["valid"]:
            with self.subTest(valid=tag):
                self.assertEqual(stage.parse_dependencies(f"Demo/Lib:{tag}")[0]["tag"], tag)
        for tag in TAGS["invalid"]:
            with self.subTest(invalid=tag):
                self.reject(dependencies=f"Demo/Lib:{tag}")

    def test_invalid_duplicate_and_self_dependencies(self) -> None:
        for raw in (
            "a/b",
            "a/b:v1\n\na/c:v2",
            "owner-/-:tag",
            "owner--name/lib:v1",
            "a/..:v1",
            "a/con.lib:v1",
            "a/invalid.git:v1",
            "a/b:v1\nA/B:v2",
            "a/b:v1\nA/B:v1",
            "smithplates/Smithplates-CLI-Rust:v2",
        ):
            with self.subTest(raw=raw):
                self.reject(dependencies=raw)
