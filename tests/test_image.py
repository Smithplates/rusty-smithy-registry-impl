"""Exercise the runner's release selection with local command substitutes."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

IMAGE = "ghcr.io/smithplates/rusty-smithy-registry-impl"
SOURCE = "a" * 40
DIGEST = "sha256:" + "b" * 64


class ImageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.root / "calls"
        self.output = self.root / "output"
        for name, command in {
            "git": 'exit "$TAG_STATUS"',
            "docker": (
                'case "$1" in build) echo "$LOCAL_ID" ;; '
                'pull) exit "$PULL_STATUS" ;; image) echo "$PUBLISHED" ;; esac'
            ),
            "gh": 'exit "$VERIFY_STATUS"',
        }.items():
            file = self.root / name
            file.write_text(f'#!/bin/sh\necho "{name} $*" >> "$LOG"\n{command}\n')
            file.chmod(0o700)

    def select(self, **options: str) -> int:
        env = {
            "PATH": f"{self.root}:{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_ACTION_PATH": f"/runner/_actions/Smithplates/rusty-smithy-registry-impl/{SOURCE}",
            "GITHUB_ACTION_REF": "c" * 40,
            "LOG": str(self.log),
            "LOCAL_ID": DIGEST,
            "PUBLISHED": f"{IMAGE}@{DIGEST}",
            "TAG_STATUS": "0",
            "PULL_STATUS": "0",
            "VERIFY_STATUS": "0",
        }
        return subprocess.run(
            ["bash", "scripts/image.sh"],
            cwd=Path(__file__).resolve().parents[1],
            env=env | options,
            capture_output=True,
        ).returncode

    def test_untagged_build_uses_action_directory(self) -> None:
        self.assertEqual(self.select(TAG_STATUS="2"), 0)
        self.assertIn(
            "docker build --platform linux/amd64 --provenance=false -q .", self.log.read_text()
        )
        self.assertEqual(self.output.read_text(), f"image={DIGEST}\n")

    def test_nested_action_verifies_its_own_pin_and_image_digest(self) -> None:
        from importlib.metadata import version

        value = version("rusty-smithy-registry-impl")
        self.assertEqual(self.select(), 0)
        log = self.log.read_text()
        self.assertIn(f"docker pull {IMAGE}:{value}", log)
        self.assertIn(f"gh attestation verify oci://{IMAGE}@{DIGEST}", log)
        self.assertIn(f"--source-digest {SOURCE} --source-ref refs/tags/v{value}", log)
        self.assertEqual(self.output.read_text(), f"image={IMAGE}@{DIGEST}\n")

    def test_errors_never_build_or_run_an_unverified_release(self) -> None:
        for options in (
            {"TAG_STATUS": "128"},
            {"PULL_STATUS": "1"},
            {"VERIFY_STATUS": "1"},
            {"GITHUB_ACTION_PATH": "/runner/_actions/Smithplates/rusty-smithy-registry-impl/main"},
            {"PUBLISHED": f"other/image@{DIGEST}"},
            {"PUBLISHED": f"{IMAGE}@sha256:invalid"},
            {"TAG_STATUS": "2", "LOCAL_ID": "unversioned"},
        ):
            with self.subTest(options=options):
                self.assertNotEqual(self.select(**options), 0)
                self.assertFalse(self.output.exists())
                if options.get("TAG_STATUS") != "2":
                    self.assertNotIn("docker build", self.log.read_text())
