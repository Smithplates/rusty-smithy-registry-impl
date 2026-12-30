"""Exercise the release job without contacting GHCR or publishing anything."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from .test_image import DIGEST, IMAGE


class PublishTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / "output"
        self.log = self.root / "log"
        for name, body in {
            "curl": """
                case "$1" in
                    -fsS) echo '{"token":"test-only"}' ;;
                    -sS) echo "$STATUS" ;;
                    *) exit 2 ;;
                esac
            """,
            "docker": """
                echo "$1" >> "$LOG"
                case "$1" in
                    login) cat >/dev/null ;;
                    image)
                        case "$4" in
                            '{{.Id}}')
                                if test -f "$LOG.pulled"; then echo "$REMOTE"; else echo "$ID"; fi ;;
                            *) echo "$IMAGE@$ID" ;;
                        esac ;;
                    push) exit "$PUSH_STATUS" ;;
                    pull) touch "$LOG.pulled" ;;
                    *) exit 2 ;;
                esac
            """,
        }.items():
            command = self.root / name
            command.write_text("#!/bin/sh\nset -eu\n" + body)
            command.chmod(0o700)

    def publish(self, status: int, *, remote: str = DIGEST, push: int = 0) -> int:
        result = subprocess.run(
            ["bash", "scripts/publish.sh"],
            cwd=Path(__file__).resolve().parents[1],
            env={
                "PATH": f"{self.root}:{os.environ['PATH']}",
                "GITHUB_ACTOR": "tester",
                "GH_TOKEN": "test-only",
                "GITHUB_OUTPUT": str(self.output),
                "GITHUB_STEP_SUMMARY": str(self.root / "summary"),
                "LOG": str(self.log),
                "IMAGE": IMAGE,
                "VERSION": "0.1.0",
                "ID": DIGEST,
                "REMOTE": remote,
                "STATUS": str(status),
                "PUSH_STATUS": str(push),
            },
            capture_output=True,
        )
        return result.returncode

    def test_only_missing_version_is_pushed(self) -> None:
        self.assertEqual(self.publish(404), 0)
        self.assertEqual(self.log.read_text().splitlines().count("push"), 1)
        self.assertEqual(self.output.read_text(), f"digest={DIGEST}\n")

    def test_failed_push_stops_before_attestation(self) -> None:
        self.assertNotEqual(self.publish(404, push=1), 0)
        self.assertFalse(self.output.exists())

    def test_attestation_retry_preserves_identical_image(self) -> None:
        self.assertEqual(self.publish(200), 0)
        self.assertNotIn("push", self.log.read_text())
        self.assertIn("pull", self.log.read_text())
        self.assertEqual(self.output.read_text(), f"digest={DIGEST}\n")

    def test_failed_lookup_or_different_image_stops_publication(self) -> None:
        for status in (200, 401, 403, 429, 500):
            with self.subTest(status=status):
                self.assertNotEqual(self.publish(status, remote="sha256:" + "a" * 64), 0)
                self.assertNotIn("push", self.log.read_text())
                self.assertFalse(self.output.exists())
