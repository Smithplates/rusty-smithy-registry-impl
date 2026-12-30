import json
import os
import shutil
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from http.client import HTTPResponse
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from registry_tools import ROOT, contracts, publisher
from registry_tools.models import Asset, Manifest, Package, Status
from registry_tools.registration import Issue, parse_issue, prepare
from registry_tools.validation import load_snapshot

from .fixtures import package
from .test_release_verifier import (
    COMMIT,
    MODEL,
    REF,
    RELEASE,
    REQUEST,
    TAG,
    GitHub,
    JsonObject,
    http_response,
)
from .test_validation import catalog

EXAMPLE = ROOT / "examples/publisher"
NAME = REQUEST["repository"]
READ = "source-secret"
WRITE = "issue-secret"


class StageTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.stage = root / "dist"
        shutil.copytree(EXAMPLE / "dist", self.stage)
        self.manifest = self.stage / "rusty-smithy.json"
        self.model = self.stage / "greeting.smithy"

    def test_example_and_broken_manifest_before_tagging(self) -> None:
        publisher.main(["check", str(self.stage), NAME])
        shutil.copyfile(EXAMPLE / "broken" / "rusty-smithy.json", self.manifest)
        with self.assertRaisesRegex(ValueError, "version"):
            publisher.check_stage(self.stage, NAME, {})
        with self.assertRaisesRegex(
            SystemExit, r"python -I -m registry_tools\.contracts release FILE"
        ):
            publisher.main(["check", str(self.stage), NAME])

    def test_stage_requires_a_valid_repository_even_without_dependencies(self) -> None:
        publisher.check_stage(self.stage, "Example/Tools", {})
        for name in (
            "example/tools.git",
            "example/con",
            "example/tools/",
            "example/tool+",
            "example/tools\n",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                publisher.check_stage(self.stage, name, {})

    def test_stage_rejects_reused_versions_for_every_release_status(self) -> None:
        existing = package(offset=10)
        existing["repositoryId"] = 100
        release = existing["releases"][0]
        release["tag"] = "original-tag"
        release["manifest"]["version"] = "1.0.0"
        existing["releases"].append(package(offset=20)["releases"][0])
        statuses: tuple[Status, ...] = ("active", "deprecated", "withdrawn")
        for status in statuses:
            release.update({"status": status, "advisory": "Use a newer version"})
            root = catalog(self.stage.parent / status, existing)
            with self.subTest(status=status), patch.object(publisher, "ROOT", root):
                publisher.main(["check", str(self.stage), "other/tools"])
                with self.assertRaisesRegex(ValueError, "version already registered"):
                    publisher.check_stage(self.stage, NAME, *load_snapshot(root))
                with self.assertRaises(SystemExit):
                    publisher.main(["check", str(self.stage), "Example/Tools"])

    def test_stage_rejects_reserved_alias_but_allows_current_name_and_new_version(self) -> None:
        current = package("other/tools", offset=10)
        root = catalog(
            self.stage.parent / "moved", current, aliases={NAME: current["repositoryId"]}
        )
        with patch.object(publisher, "ROOT", root):
            publisher.main(["check", str(self.stage), current["repository"]])
            with self.assertRaisesRegex(ValueError, "reserved alias"):
                publisher.check_stage(self.stage, NAME, *load_snapshot(root))
            with self.assertRaises(SystemExit):
                publisher.main(["check", str(self.stage), "Example/Tools"])

    def test_stage_upload_limit_includes_manifest(self) -> None:
        manifest: Manifest = json.loads(self.manifest.read_bytes())
        targets: dict[str, Asset] = {}
        manifest["plugins"] = [
            {"name": "test", "protocol": "smithy-run-v1", "args": [], "targets": targets}
        ]
        payload = self.model.read_bytes()
        for i in range(999):
            name = f"tool-{i}"
            (self.stage / name).write_bytes(payload)
            targets[f"test-platform-{i}"] = {**manifest["models"][0], "asset": name}
        self.manifest.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "too many"):
            publisher.check_stage(self.stage, NAME, {})
        self.model.unlink()
        del manifest["models"]
        self.manifest.write_text(json.dumps(manifest))
        publisher.check_stage(self.stage, NAME, {})

    def test_stage_checks_the_upload_set_and_bytes(self) -> None:
        original = self.model.read_bytes()
        for data in (b"", b"different payload", original + b"\n"):
            self.model.write_bytes(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                publisher.check_stage(self.stage, NAME, {})
        self.model.unlink()
        with self.assertRaisesRegex(ValueError, "exact"):
            publisher.check_stage(self.stage, NAME, {})
        self.model.symlink_to(EXAMPLE / "dist/greeting.smithy")
        with self.assertRaisesRegex(ValueError, "regular"):
            publisher.check_stage(self.stage, NAME, {})
        self.model.unlink()
        self.model.write_bytes(original)
        (self.stage / "extra").touch()
        with self.assertRaisesRegex(ValueError, "exact"):
            publisher.check_stage(self.stage, NAME, {})

    def test_stage_dependencies_use_exact_selectable_releases(self) -> None:
        manifest: Manifest = json.loads(self.manifest.read_bytes())
        manifest["dependencies"] = [{"repository": NAME, "tag": TAG}]
        self.manifest.write_text(json.dumps(manifest))
        packages = {NAME: package()}
        publisher.check_stage(self.stage, "other/models", packages)
        with self.assertRaisesRegex(ValueError, "self-dependency"):
            publisher.check_stage(self.stage, NAME, packages)
        packages[NAME]["releases"][0]["status"] = "withdrawn"
        with self.assertRaisesRegex(ValueError, "unavailable"):
            publisher.check_stage(self.stage, "other/models", packages)


class PublisherTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.event_path = root / "event.json"
        self.output = root / "output"
        self.github = GitHub()
        self.github.document("").update(fork=False, owner={"id": 20})
        self.event: JsonObject = {
            "action": "published",
            "repository": deepcopy(self.github.document("")),
            "release": deepcopy(self.github.document(RELEASE)),
        }
        self.event_path.write_text(json.dumps(self.event))
        self.env = self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GITHUB_EVENT_PATH": str(self.event_path),
                    "GITHUB_OUTPUT": str(self.output),
                    "GITHUB_EVENT_NAME": "release",
                    "GITHUB_RUN_ID": "900",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_SERVER_URL": "https://github.com",
                    "GITHUB_REPOSITORY": NAME,
                    "GITHUB_REPOSITORY_ID": "100",
                    "GITHUB_REPOSITORY_OWNER_ID": "20",
                    "GITHUB_REF_PROTECTED": "true",
                    "GITHUB_SHA": COMMIT,
                    "GITHUB_WORKFLOW_SHA": COMMIT,
                    "GITHUB_REF": "refs/tags/" + TAG,
                    "GITHUB_WORKFLOW_REF": f"{NAME}/.github/workflows/request-registration.yml@refs/tags/{TAG}",
                    "EXPECTED_REPOSITORY": NAME,
                    "EXPECTED_REPOSITORY_ID": "100",
                    "EXPECTED_OWNER_ID": "20",
                    "SOURCE_TOKEN": READ,
                },
                clear=True,
            )
        )
        source = self.enterContext(
            patch("registry_tools.release_verifier.HTTPSConnection")
        ).return_value
        source.getresponse.side_effect = lambda: self.github(
            "https://api.github.com" + source.request.call_args.args[1],
            headers=source.request.call_args.kwargs["headers"],
            timeout=15,
        )
        self.issues: list[dict[str, object]] = []
        self.registry = self.enterContext(
            patch("registry_tools.registration_workflow.HTTPSConnection")
        )
        self.registry.return_value.getresponse.side_effect = self.registry_response

    def registry_response(self) -> HTTPResponse:
        method, path, raw, headers = self.registry.return_value.request.call_args.args
        self.assertEqual(self.registry.call_args.args, ("api.github.com",))
        self.assertEqual(headers["Authorization"], "Bearer " + WRITE)
        prefix = "/repos/Smithplates/rusty-smithy-plugin-registry/issues"
        if method == "GET":
            self.assertTrue(path.startswith(prefix + "?state=all&sort=created&direction=asc&"))
            page = int(path.split("page=")[-1])
            data = self.issues[(page - 1) * 30 : page * 30]
            return http_response(json.dumps(data).encode())
        self.assertEqual((method, path), ("POST", prefix))
        issue: dict[str, object] = {"state": "open", "number": 19, **json.loads(raw)}
        self.issues.append(issue)
        return http_response(json.dumps(issue).encode(), status=201)

    def verify(self) -> None:
        publisher.main(["verify"])
        self.registry.assert_not_called()
        receipt = self.output.read_text().strip().removeprefix("receipt=")
        self.assertRegex(receipt, r"^[a-f0-9]{64}$")
        self.output.unlink()
        self.env.pop("SOURCE_TOKEN")
        self.env.update(VERIFIED_EVENT=receipt, REGISTRY_ISSUE_TOKEN=WRITE)

    def test_published_release_posts_one_manual_equivalent_without_replay(self) -> None:
        manual = StringIO()
        with redirect_stdout(manual):
            publisher.main(["request", NAME, TAG])
        self.assertEqual(contracts.parse("request", manual.getvalue().encode()), REQUEST)
        self.verify()
        self.assertTrue(self.github.calls)
        self.assertTrue(
            all(h["Authorization"] == "Bearer " + READ for _, h, _ in self.github.calls)
        )
        publisher.main(["submit"])
        (issue,) = self.issues
        self.assertEqual(parse_issue(cast(Issue, issue)), REQUEST)
        self.assertEqual(
            self.output.read_text(),
            f"issue-url=https://github.com/{publisher.REGISTRY}/issues/19\n",
        )
        self.issues[:0] = [{"pull_request": {}}] * 30
        for change in (
            {"state": "closed", "title": "[Register] manually renamed"},
            {"state": "closed", "title": "Processed release request"},
            {"title": issue["title"], "body": "edited"},
        ):
            issue.update(change)
            with self.assertRaisesRegex(SystemExit, "open and closed"):
                publisher.main(["submit"])
        self.assertEqual(len(self.issues), 31)

    def test_issue_scan_requires_confirmed_end_after_the_last_allowed_page(self) -> None:
        self.verify()
        self.issues.extend([{"pull_request": {}}] * 3001)
        with self.assertRaisesRegex(SystemExit, "open and closed"):
            publisher.main(["submit"])
        self.assertEqual(len(self.issues), 3001)
        self.issues.pop()
        publisher.main(["submit"])
        self.assertEqual(parse_issue(cast(Issue, self.issues[-1])), REQUEST)

    def test_sample_publisher_through_review_preparation(self) -> None:
        root = self.output.parent
        stage = EXAMPLE / "dist"
        publisher.check_stage(stage, NAME, {})
        self.github.assets.clear()
        for number, file in enumerate(sorted(stage.iterdir()), 400):
            self.github.upload(number, file.name, file.read_bytes())
        self.verify()
        publisher.main(["submit"])
        data = parse_issue(cast(Issue, self.issues[0]))
        diff = prepare(catalog(root / "before"), root / "after", data, transport=self.github)
        package: Package = json.loads(diff["registry/example/tools.json"])
        (release,) = package["releases"]
        self.assertEqual(
            release["manifest"], json.loads((stage / "rusty-smithy.json").read_bytes())
        )
        self.assertEqual(release["tag"], TAG)

    def test_wrong_enrollment_workflow_ref_or_rerun_never_reads_release(self) -> None:
        for key, value in {
            "GITHUB_EVENT_NAME": "pull_request_target",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_WORKFLOW_SHA": "b" * 40,
            "GITHUB_WORKFLOW_REF": f"{NAME}/other.yml@refs/tags/{TAG}",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_REF_PROTECTED": "false",
            "GITHUB_REPOSITORY": "fork/tools",
            "EXPECTED_REPOSITORY": "other/tools",
            "EXPECTED_REPOSITORY_ID": "101",
            "EXPECTED_OWNER_ID": "21",
            "GITHUB_SERVER_URL": "https://example.com",
        }.items():
            with (
                self.subTest(key=key),
                patch.dict(self.env, {key: value}),
                self.assertRaises(SystemExit),
            ):
                publisher.main(["verify"])
        self.assertFalse(self.github.calls)
        self.registry.assert_not_called()

    def test_event_and_api_must_agree_on_identity(self) -> None:
        changes: tuple[tuple[str, dict[str, object]], ...] = (
            ("repository", {"fork": True}),
            ("repository", {"private": True}),
            ("repository", {"id": 101}),
            ("repository", {"owner": {"id": 21}}),
            ("repository", {"full_name": "fork/tools"}),
            ("release", {"draft": True}),
            ("release", {"id": 201}),
            ("release", {"tag_name": "v1"}),
            ("release", {"published_at": None}),
        )
        for section, change in changes:
            for remote in (False, True):
                key = RELEASE if section == "release" else ""
                target: JsonObject = self.github.document(key) if remote else self.event[section]
                with self.subTest(change=change, remote=remote), patch.dict(target, change):
                    self.event_path.write_text(json.dumps(self.event))
                    with self.assertRaises(SystemExit):
                        publisher.main(["verify"])
        self.assertFalse(self.output.exists())
        self.registry.assert_not_called()

    def test_retag_or_bad_release_bytes_fail_before_submission(self) -> None:
        self.github.document(REF)["object"]["sha"] = "c" * 40
        with self.assertRaises(SystemExit):
            publisher.main(["verify"])
        self.assertNotIn(MODEL, self.github.paths())
        self.github.document(REF)["object"]["sha"] = COMMIT
        self.github.routes[MODEL] = b"changed"
        with self.assertRaises(SystemExit):
            publisher.main(["verify"])
        self.assertIn(MODEL, self.github.paths())
        self.registry.assert_not_called()

    def test_registered_release_and_changed_event_fail_closed(self) -> None:
        data, publisher_id = publisher.authorize(
            self.env, cast(publisher._ReleaseEvent, self.event)
        )
        existing = catalog(self.output.parent / "registered", package())
        with self.assertRaisesRegex(ValueError, "already registered"):
            publisher.verify(data, publisher_id, READ, catalog=existing, transport=self.github)
        self.verify()
        self.event["release"]["id"] += 1
        self.event_path.write_text(json.dumps(self.event))
        with self.assertRaisesRegex(SystemExit, "first run"):
            publisher.main(["submit"])
        self.registry.assert_not_called()

    def test_redacted_failures_never_follow_redirects_or_retry_post(self) -> None:
        self.verify()
        sensitive = f"::error::{READ}\n##[error]{WRITE}"
        for code in (302, 403, 429, 503):
            connection = self.registry.return_value
            connection.reset_mock()
            connection.getresponse.side_effect = [
                http_response(b"[]"),
                http_response(sensitive.encode(), "Location: https://example.com", status=code),
            ]
            log = StringIO()
            with (
                redirect_stdout(log),
                redirect_stderr(log),
                self.assertRaises(SystemExit) as failure,
            ):
                publisher.main(["submit"])
            self.assertEqual(connection.request.call_count, 2)
            self.assertEqual(log.getvalue(), "")
            self.assertIn("manual form", str(failure.exception))
            for text in (READ, WRITE, "::", "##["):
                self.assertNotIn(text, str(failure.exception))
        self.assertFalse(self.output.exists())
