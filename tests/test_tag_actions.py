"""Run the tag actions' real runner scripts against disposable Git history."""

import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
TAG_ACTIONS = ("publish-release", "request-registration")


class Runner(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.temp / ("b" * 40)
        self.source.mkdir()
        shutil.copyfile(ROOT / "pyproject.toml", self.source / "pyproject.toml")
        shutil.copytree(ROOT / "scripts", self.source / "scripts")
        for name in TAG_ACTIONS:
            (self.source / "actions" / name).mkdir(parents=True)
        self.log = self.temp / "log"
        for name, script in {
            "gh": """
                case "$2" in
                    repos/Smithplates/rusty-smithy-plugin-registry)
                        echo '{"id":1514154573,"full_name":"Smithplates/rusty-smithy-plugin-registry",
                               "private":false,"default_branch":"main","has_issues":true}' ;;
                    */actions/workflows/*.yml)
                        printf '{"path":".github/workflows/%s","state":"active"}' "${2##*/}" ;;
                    *) exit 1 ;;
                esac
            """,
            "docker": 'if [ "$1" = build ]; then echo "sha256:$IMAGE_ID"; fi',
        }.items():
            executable = self.temp / name
            executable.write_text(f'#!/bin/sh\necho "{name} $*" >> "$LOG"\n{script}\n')
            executable.chmod(0o700)
        self.repo = self.temp / "remote"
        self.repo.mkdir()
        self.env = {
            "PATH": f"{self.temp}:{os.environ['PATH']}",
            "LOG": str(self.log),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.repo.as_uri()}/.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/",
            "GITHUB_REPOSITORY": "example/tools",
            "EXPECTED_REPOSITORY": "example/tools",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/tags/v1.0.0",
            "GITHUB_REF_PROTECTED": "true",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_OUTPUT": str(self.temp / "output"),
            "GITHUB_EVENT_PATH": str(self.temp / "event"),
            "IMAGE_ID": "d" * 64,
            "IMAGE": "verified-image",
        }
        self.publisher = self.repo / "example/tools.git"
        self.catalog = self.repo / "Smithplates/rusty-smithy-plugin-registry.git"
        implementation = self.repo / "Smithplates/rusty-smithy-registry-impl.git"
        for path in (self.publisher, self.catalog, implementation):
            path.mkdir(parents=True)
            self.git(path, "init", "-q", "-b", "main")
            self.git(path, "commit", "--allow-empty", "-m", "base")
        self.sha = self.git(self.publisher, "rev-parse", "HEAD")

    def git(self, path: Path, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=Example", "-c", "user.email=example@example.org", *args],
            text=True,
            cwd=path,
            env=self.env,
        ).strip()

    def call(self, script: str, *args: str, sha: str = "", action: str = TAG_ACTIONS[0]) -> int:
        runner = self.temp / "runner"
        if runner.exists():
            shutil.rmtree(runner)
        runner.mkdir()
        if script == "tag-publish.sh":
            (runner / "uploads").mkdir()
            (runner / "uploads/model.smithy").write_text("model")
        result = subprocess.run(
            ["bash", self.source / "scripts" / script, *args],
            env=self.env
            | {
                "RUNNER_TEMP": str(runner),
                "GITHUB_SHA": sha or self.sha,
                "GITHUB_WORKFLOW_SHA": sha or self.sha,
                "GITHUB_ACTION_PATH": str(self.source / "actions" / action),
            },
            cwd=runner,
            capture_output=True,
        )
        return result.returncode

    def activate(self) -> None:
        workflows = self.catalog / ".github/workflows"
        workflows.mkdir(parents=True)
        for name in ("register.yml", "validate.yml"):
            (workflows / name).write_text("name: Fixture\n")
        self.git(self.catalog, "add", ".github")
        self.git(self.catalog, "commit", "-m", "activate fixture")


class ActionTests(Runner):
    def test_inactive_catalog_and_side_branch_stop_before_image_setup(self) -> None:
        self.assertNotEqual(self.call("tag-setup.sh"), 0)
        self.activate()
        self.git(self.publisher, "switch", "-qc", "side")
        self.git(self.publisher, "commit", "--allow-empty", "-m", "side")
        side = self.git(self.publisher, "rev-parse", "HEAD")
        self.git(self.publisher, "switch", "-q", "main")
        self.git(self.publisher, "merge", "--no-ff", "side", "-m", "merge")
        self.assertNotEqual(self.call("tag-setup.sh", sha=side), 0)
        self.assertNotIn("docker build", self.log.read_text())
        for action in TAG_ACTIONS:
            with self.subTest(action=action):
                self.assertEqual(self.call("tag-setup.sh", action=action), 0)
        self.assertEqual(self.log.read_text().count("docker build"), 2)

    def test_runner_cache_symlink_preserves_the_implementation_pin(self) -> None:
        self.activate()
        cached = self.temp / "action-cache"
        self.source.rename(cached)
        self.source.symlink_to(cached, target_is_directory=True)
        for action in TAG_ACTIONS:
            self.assertEqual(self.call("tag-setup.sh", action=action), 0)
        self.assertEqual(self.log.read_text().count("docker build"), 2)

    def test_verification_and_request_only_forward_their_own_credential(self) -> None:
        for step in ("preflight", "draft", "confirm", "verify", "submit"):
            self.assertEqual(self.call("tag-run.sh", step), 0)
            line = self.log.read_text().splitlines()[-1]
            self.assertIn("--read-only", line)
            self.assertIn(":/catalog:ro", line)
            self.assertIn(":/event:ro", line)
            self.assertNotIn("-e GH_TOKEN", line)
            self.assertEqual("-e SOURCE_TOKEN" in line, step != "submit")
            self.assertEqual("-e REGISTRY_ISSUE_TOKEN" in line, step == "submit")
            self.assertEqual(":/uploads:ro" in line, step in ("preflight", "draft", "confirm"))
            self.assertTrue(line.endswith(f"registry_tools.tag_release {step}"))

    def test_only_the_verified_draft_can_be_published_once(self) -> None:
        summary = self.temp / "summary"
        self.env.update(
            GITHUB_REF_NAME="v1.0.0",
            GITHUB_STEP_SUMMARY=str(summary),
            CHECKED="a" * 64,
            SOURCE_TOKEN="write",
        )
        (self.temp / "gh").write_text(
            """#!/bin/bash
set -euo pipefail
echo "$*" >> "$LOG"
[[ $GH_TOKEN == write ]]
case "$1 $2" in
    'release create')
        [[ $3 == v1.0.0 && " $* " == *' --draft --verify-tag '* ]]
        [[ $FAIL != create ]]
        echo draft-url ;;
    'release view')
        url=draft-url
        if [[ $FAIL == url ]]; then url=other; fi
        printf '{"url":"%s","databaseId":42,"tagName":"v1.0.0","isDraft":true}' "$url" ;;
    'api --method')
        [[ $3 == PATCH && $4 == repos/example/tools/releases/42 && $6 == draft=false ]]
        [[ $FAIL != patch ]] ;;
    *) exit 1 ;;
esac
"""
        )
        (self.temp / "docker").write_text(
            """#!/bin/bash
set -euo pipefail
echo "${!#}" >> "$LOG"
[[ $DRAFT_ID == 42 && ${!#} != "$FAIL" ]]
if [[ ${!#} == confirm ]]; then echo release-id=42 >> "$GITHUB_OUTPUT"; fi
"""
        )
        for failure in ("create", "url", "draft", "patch", "confirm", ""):
            with self.subTest(failure=failure):
                self.log.write_text("")
                self.env["FAIL"] = failure
                self.assertEqual(self.call("tag-publish.sh") == 0, not failure)
                operations = self.log.read_text()
                self.assertEqual(operations.count("release create"), 1)
                self.assertEqual(
                    operations.count("PATCH"), int(failure in ("patch", "confirm", ""))
                )
                self.assertEqual(operations.count("confirm"), int(failure in ("confirm", "")))
                self.assertEqual(summary.exists(), not failure)
        self.assertIn("release-id=42", summary.read_text())
        self.assertIn("model.smithy", summary.read_text())

    def test_single_artifact_and_separate_request(self) -> None:
        publish, request = [
            (ROOT / "actions" / name / "action.yml").read_text() for name in TAG_ACTIONS
        ]
        self.assertNotIn("checkout@", publish + request)
        self.assertNotIn("registry-issue-token", publish)
        self.assertRegex(publish, r"uses: actions/download-artifact@[0-9a-f]{40}\n")
        self.assertLess(publish.index("[[ $ARTIFACT_ID =~"), publish.index("download-artifact@"))
        self.assertIn("artifact-ids: ${{ inputs.artifact-id }}", publish)
        self.assertIn("digest-mismatch: error", publish)
        self.assertLess(publish.index(" preflight"), publish.index("scripts/tag-publish.sh"))
        self.assertIn("CHECKED: ${{ steps.check.outputs.checked }}", publish)
        self.assertNotIn("download-artifact", request)
        read, write = request.split("    - id: submit")
        self.assertNotIn("inputs.registry-issue-token", read)
        self.assertNotIn("github.token", write)
        self.assertIn("steps.verify.outputs.receipt", write)
        for field in ("release-id", "published-at", "manifest-sha256"):
            self.assertIn("steps.confirm.outputs." + field, publish)
            self.assertIn("inputs." + field, read)
            self.assertIn("inputs." + field, write)
