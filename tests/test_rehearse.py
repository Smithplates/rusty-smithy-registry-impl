"""Rehearse a staged set without network access or executable payloads."""

import json
import shutil
import subprocess
import sys
import unittest
from collections.abc import Iterable
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from registry_tools import contracts, indexes, publisher, rehearse, validation
from registry_tools.history import immutable_evidence
from registry_tools.models import Aliases, Asset, Manifest, Packages, Proof
from registry_tools.release_verifier import MANIFEST

from .fixtures import rename
from .test_validation import catalog, withdraw

TARGET = "x86_64-unknown-linux-gnu"


class StagedCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.owner = self.root / "releases/Smithplates"
        self.owner.mkdir(parents=True)
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network")))

    def stage(
        self,
        name: str,
        *,
        models: int = 0,
        plugin: str | None = None,
        requires: Iterable[str] = (),
        tag: str = "v0.1.0",
    ) -> Path:
        directory = self.owner / name
        directory.mkdir()

        def upload(filename: str, data: bytes) -> Asset:
            (directory / filename).write_bytes(data)
            return {"asset": filename, "sha256": sha256(data).hexdigest()}

        manifest: Manifest = {
            "schemaVersion": 1,
            "version": "0.1.0",
            "name": name,
            "description": "Staged fixture",
            "authors": ["Example"],
            "dependencies": [{"repository": f"smithplates/{dep}", "tag": tag} for dep in requires],
        }
        if models:
            manifest["models"] = [
                upload(f"model-{i}.smithy", f"// {name} model {i}\n".encode())
                for i in range(models)
            ]
        if plugin:
            executable = upload("tool", b"\0fixture bytes\xff")
            (directory / "tool").chmod(0o755)
            manifest["plugins"] = [
                {
                    "name": plugin,
                    "protocol": "smithy-run-v1",
                    "args": ["--settings", "{settings}", "--output", "{output}"],
                    "targets": {TARGET: executable},
                }
            ]
        # Preserve the publisher's exact bytes, including its own whitespace.
        (directory / MANIFEST).write_bytes((json.dumps(manifest) + "\r\n").encode())
        return directory

    def test_provider_set_exact_lookup_and_reproducible_rebuild(self) -> None:
        self.stage("A-Provider", plugin="cli", requires=["traits", "Smithplates"])
        self.stage("B-Provider", plugin="codec", requires=["Wire"])
        self.stage("Extra.Tool", plugin="inventory")
        self.stage("Smithplates", models=5, plugin="smithplates")
        self.stage("Traits", models=1)
        self.stage("Wire", models=1)
        rehearse.rehearse(self.root)

        expected = {
            "Smithplates/A-Provider": ["cli"],
            "Smithplates/B-Provider": ["codec"],
            "Smithplates/Extra.Tool": ["inventory"],
            "Smithplates/Smithplates": ["smithplates"],
            "Smithplates/Traits": [],
            "Smithplates/Wire": [],
        }
        keys = [name.lower() for name in expected]
        db = self.root / "plugin_db"
        self.assertEqual((db / "plugin_list_index.txt").read_text().splitlines(), keys)
        rows = contracts.parse("search", (db / "search-index.json").read_bytes())["releases"]
        self.assertEqual(
            [(r["repository"], list(r["plugins"])) for r in rows], list(expected.items())
        )
        packages, aliases = validation.load_snapshot(self.root)
        self.assertIsNone(aliases)
        self.assertEqual(set(packages), set(keys))
        for name in expected:
            key = name.lower()
            request = self.root / f"requests/{key}.json"
            self.assertEqual(
                contracts.parse("request", request.read_bytes()), publisher.request(name, "v0.1.0")
            )
            package = contracts.parse("package", (db / f"packages/{key}.json").read_bytes())
            self.assertEqual(package["repository"], name)
            (release,) = package["releases"]
            self.assertEqual((release["tag"], release["status"]), ("v0.1.0", "active"))
            directory = self.root / "releases" / name
            contracts.verify_metadata(
                release, uploaded=(directory / MANIFEST).read_bytes(), tagged=None
            )
            for asset in contracts.uploads(release):
                raw = (directory / asset["asset"]).read_bytes()
                self.assertEqual(asset["size"], len(raw))
                self.assertEqual(asset["sha256"], sha256(raw).hexdigest())

        retry = Path(self.enterContext(TemporaryDirectory()))
        shutil.copytree(self.root / "releases", retry / "releases")
        rehearse.rehearse(retry)
        rehearse.rehearse(self.root)
        for name in rehearse.OUTPUTS:
            self.assertEqual(rehearse.contents(self.root / name), rehearse.contents(retry / name))

    def test_full_inventory_page_including_metadata(self) -> None:
        self.stage("Models", models=99)
        rehearse.rehearse(self.root)
        packages, _ = validation.load_snapshot(self.root)
        self.assertEqual(len(packages["smithplates/models"]["releases"][0]["assets"]), 99)

    def test_mixed_tag_cli_preserves_exact_prerequisites_and_default(self) -> None:
        self.stage("Smithplates", models=5, plugin="smithplates")
        self.stage("smithplates-cli", models=1)
        directory = self.stage(
            "smithplates-cli-rust",
            plugin="smithplates-cli-rust",
            requires=["Smithplates"],
            tag="rust-v0.1.0",
        )
        path = directory / MANIFEST
        manifest = contracts.parse("release", path.read_bytes())
        manifest["dependencies"].append(
            {"repository": "Smithplates/smithplates-cli", "tag": "v0.1.0"}
        )
        path.write_bytes(indexes.encode(manifest))
        self.reject("unavailable dependency: smithplates/smithplates:rust-v0.1.0")

        override = "Smithplates/Smithplates:rust-v0.1.0"
        cli = [sys.executable, "-I", "-B", "-m", "registry_tools.rehearse"]
        subprocess.run([*cli, "--tag", override, self.root], cwd=publisher.ROOT, check=True)
        rehearse.rehearse(self.root, [override.lower()])
        packages, _ = validation.load_snapshot(self.root)
        expected = {
            "Smithplates/Smithplates": "rust-v0.1.0",
            "Smithplates/smithplates-cli": "v0.1.0",
            "Smithplates/smithplates-cli-rust": "v0.1.0",
        }
        for name, tag in expected.items():
            request = self.root / f"requests/{name.lower()}.json"
            self.assertEqual(
                contracts.parse("request", request.read_bytes()), publisher.request(name, tag)
            )
            self.assertEqual(packages[name.lower()]["releases"][0]["tag"], tag)

    def test_multiple_overrides_preserve_tag_case_and_url_encoding(self) -> None:
        self.stage("Provider", plugin="tool", requires=["Models"], tag="V0.1.0+Build")
        self.stage("Models", models=1)
        rehearse.rehearse(
            self.root, ["Smithplates/Models:V0.1.0+Build", "smithplates/provider:tool-v1"]
        )
        packages, _ = validation.load_snapshot(self.root)
        self.assertEqual(packages["smithplates/models"]["releases"][0]["tag"], "V0.1.0+Build")
        self.assertEqual(packages["smithplates/provider"]["releases"][0]["tag"], "tool-v1")

    def test_rejects_invalid_unused_and_duplicate_tag_overrides(self) -> None:
        self.stage("Models", models=1)
        for tags in (
            ["Smithplates/Models"],
            ["Smithplates/Models:latest"],
            ["Smithplates/Models:rust-v0.1.x"],
            ["Smithplates/Models:v1:extra"],
            ["Smithplates/Missing:v1"],
            ["Smithplates/Models:v1", "smithplates/models:v2"],
        ):
            with self.subTest(tags=tags), self.assertRaises(ValueError):
                rehearse.rehearse(self.root, tags)
            self.assertEqual(list(self.root.iterdir()), [self.root / "releases"])

    def reject(self, message: str) -> None:
        with self.assertRaisesRegex(ValueError, message):
            rehearse.rehearse(self.root)
        self.assertEqual(list(self.root.iterdir()), [self.root / "releases"])

    def test_missing_wrong_tag_and_cyclic_prerequisites(self) -> None:
        self.stage("Tool", plugin="generate", requires=["Model"])
        self.reject("unavailable dependency: smithplates/model:v0.1.0")
        directory = self.stage("Model", models=1, requires=["Tool"])
        self.reject("cycle")
        shutil.rmtree(directory)
        self.stage("Model", models=1, requires=["Tool"], tag="V0.1.0")
        self.reject("unavailable dependency: smithplates/tool:V0.1.0")

    def test_no_partial_catalog_on_substitution_before_or_after_preflight(self) -> None:
        self.stage("Model", models=1)
        directory = self.stage("Tool", plugin="generate", requires=["Model"])
        asset = directory / "tool"
        original = asset.read_bytes()
        asset.write_bytes(b"x" * len(original))
        self.reject("staged SHA-256")
        asset.write_bytes(original)
        check = publisher.check_stage

        def substitute(
            stage: Path, repository: str, packages: Packages, aliases: Aliases | None = None
        ) -> dict[str, Proof]:
            proofs = check(stage, repository, packages, aliases)
            if stage == directory:
                asset.write_bytes(b"x" * len(original))
            return proofs

        with patch.object(publisher, "check_stage", side_effect=substitute):
            self.reject("GitHub digest mismatch")

    def test_empty_ineligible_and_duplicate_repositories(self) -> None:
        self.reject("at least one package")
        directory = self.stage("Library")
        self.reject("not valid under any")
        shutil.rmtree(directory)
        self.stage("Models", models=1)
        self.stage("MODELS", models=1)
        self.reject("duplicate repository")

    def test_no_links_or_checkout_writes(self) -> None:
        directory = self.stage("Models", models=1)
        with patch.object(publisher, "ROOT", self.root):
            self.reject("outside the registry checkout")
        (directory / "extra").symlink_to(directory / MANIFEST)
        self.reject("regular files")
        (directory / "extra").unlink()
        (self.root / "requests").symlink_to(self.owner, target_is_directory=True)
        with self.assertRaises(ValueError):
            rehearse.rehearse(self.root)
        self.assertTrue((self.root / "requests").is_symlink())
        self.assertEqual(list(self.owner.iterdir()), [directory])
        self.assertFalse((self.root / "registry").exists())
        self.assertFalse((self.root / "plugin_db").exists())

    def test_interrupted_install_rolls_back_the_set(self) -> None:
        self.stage("Models", models=1)
        rename_path = Path.rename

        def interrupt(source: Path, target: Path) -> Path:
            result = rename_path(source, target)
            if target == self.root / "registry":
                raise KeyboardInterrupt
            return result

        with patch.object(Path, "rename", interrupt), self.assertRaises(KeyboardInterrupt):
            rehearse.rehearse(self.root)
        self.assertEqual(list(self.root.iterdir()), [self.root / "releases"])

    def test_retry_rejects_a_replacement_even_with_a_matching_manifest(self) -> None:
        directory = self.stage("Models", models=1)
        rehearse.rehearse(self.root)
        before = rehearse.contents(self.root / "plugin_db")
        data = b"// replacement\n"
        (directory / "model-0.smithy").write_bytes(data)
        manifest = contracts.parse("release", (directory / MANIFEST).read_bytes())
        manifest["models"][0]["sha256"] = sha256(data).hexdigest()
        (directory / MANIFEST).write_bytes(indexes.encode(manifest))
        with self.assertRaisesRegex(ValueError, "changed release evidence"):
            rehearse.rehearse(self.root)
        self.assertEqual(rehearse.contents(self.root / "plugin_db"), before)

    def test_retry_preserves_previous_identity_and_withdrawal(self) -> None:
        self.stage("Tools", plugin="generate")
        rehearse.rehearse(self.root)
        source = self.root / "registry/smithplates/tools.json"
        original = contracts.parse("package", source.read_bytes())
        for record, reason in (
            (original | {"repositoryId": 999}, "repository identity changed"),
            (withdraw(deepcopy(original)), "removed advisory"),
        ):
            source.write_bytes(indexes.encode(record))
            indexes.update(self.root, check=False)
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                rehearse.rehearse(self.root)
            self.assertEqual(source.read_bytes(), indexes.encode(record))
            indexes.update(self.root, check=True)

    def test_move_retains_evidence_and_old_dependency_but_withdrawal_blocks_it(self) -> None:
        self.stage("Tools", plugin="generate", requires=["Traits"])
        self.stage("Traits", models=1)
        rehearse.rehearse(self.root)
        packages, _ = validation.load_snapshot(self.root)
        old = packages["smithplates/traits"]
        tools = packages["smithplates/tools"]
        moved = rename(deepcopy(old), "Smithplates/Shared")
        proposed = catalog(
            self.root / "moved", tools, moved, aliases={"smithplates/traits": old["repositoryId"]}
        )
        self.assertEqual(validation.validate_transition(self.root, proposed), {old["repositoryId"]})
        self.assertEqual(
            immutable_evidence(moved["releases"][0]), immutable_evidence(old["releases"][0])
        )
        with self.assertRaisesRegex(ValueError, "aliases"):
            validation.validate_transition(self.root, catalog(self.root / "lost", tools, moved))
        with self.assertRaisesRegex(ValueError, "unavailable dependency"):
            validation.validate_transition(
                self.root, catalog(self.root / "yank", tools, withdraw(old))
            )
