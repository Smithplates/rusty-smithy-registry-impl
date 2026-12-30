"""Exercise the release job without contacting GHCR or publishing anything."""

import json
import os
import subprocess
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path

from .test_image import DIGEST, IMAGE

MANIFEST = json.dumps(
    {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"digest": DIGEST},
        "layers": [],
    }
)
EXPECTED = f"sha256:{sha256(MANIFEST.encode()).hexdigest()}"


class PublishTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / "output"
        self.log = self.root / "log"
        for name, body in {
            "curl": """
                case "$1" in
                    -fsS) echo '{"token":"test-only"}' ;;
                    -sS)
                        if test -f "$LOG.pushed"; then STATUS=200; fi
                        echo "fetch $STATUS" >> "$LOG"
                        printf '%s' "$MANIFEST" > "$3"
                        echo "$STATUS" ;;
                    *) exit 2 ;;
                esac
            """,
            "docker": """
                echo "$1" >> "$LOG"
                case "$1" in
                    login) cat >/dev/null ;;
                    image)
                        test "$4" = '{{.Id}}'
                        if test -f "$LOG.pulled"; then
                            test "$5" = "$IMAGE@$EXPECTED"
                            echo "$REMOTE"
                        else
                            echo "$ID"
                        fi ;;
                    push) touch "$LOG.pushed"; exit "$PUSH_STATUS" ;;
                    pull) test "$2" = "$IMAGE@$EXPECTED"; touch "$LOG.pulled" ;;
                    *) exit 2 ;;
                esac
            """,
        }.items():
            command = self.root / name
            command.write_text("#!/bin/sh\nset -eu\n" + body)
            command.chmod(0o700)

    def publish(
        self,
        status: int,
        *,
        tested: str = DIGEST,
        remote: str = DIGEST,
        push: int = 0,
        manifest: str = MANIFEST,
    ) -> int:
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
                "ID": tested,
                "MANIFEST": manifest,
                "EXPECTED": EXPECTED,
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
        self.assertEqual(self.output.read_text(), f"digest={EXPECTED}\n")

    def test_failed_push_stops_before_attestation(self) -> None:
        self.assertNotEqual(self.publish(404, push=1), 0)
        self.assertFalse(self.output.exists())

    def test_attestation_retry_preserves_identical_image(self) -> None:
        self.assertEqual(self.publish(200), 0)
        self.assertNotIn("push", self.log.read_text())
        self.assertIn("pull", self.log.read_text())
        self.assertEqual(self.output.read_text(), f"digest={EXPECTED}\n")

    def test_containerd_store_identifies_the_manifest(self) -> None:
        self.assertEqual(self.publish(200, tested=EXPECTED, remote=EXPECTED), 0)
        self.assertEqual(self.output.read_text(), f"digest={EXPECTED}\n")

    def test_rejects_an_index_even_when_the_local_platform_matches(self) -> None:
        index = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [{"digest": EXPECTED}, {"digest": "sha256:" + "c" * 64}],
            }
        )
        self.assertNotEqual(self.publish(200, manifest=index), 0)
        self.assertNotIn("push", self.log.read_text())
        self.assertNotIn("pull", self.log.read_text())
        self.assertFalse(self.output.exists())

    def test_different_pulled_image_stops_attestation(self) -> None:
        self.assertNotEqual(self.publish(200, remote="sha256:" + "a" * 64), 0)
        self.assertEqual(
            self.log.read_text().splitlines(), ["image", "login", "fetch 200", "pull", "image"]
        )
        self.assertFalse(self.output.exists())

    def test_failed_lookup_stops_before_pull_or_push(self) -> None:
        for status in (401, 403, 429, 500):
            with self.subTest(status=status):
                self.log.unlink(missing_ok=True)
                self.assertNotEqual(self.publish(status), 0)
                self.assertEqual(
                    self.log.read_text().splitlines(), ["image", "login", f"fetch {status}"]
                )
                self.assertFalse(self.output.exists())
