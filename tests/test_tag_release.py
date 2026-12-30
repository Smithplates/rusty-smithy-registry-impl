"""Exercise a protected push through the public download checks and issue API."""

import json
import os
import shutil
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from registry_tools import distribution, publisher, tag_release
from registry_tools.registration import Issue, parse_issue, prepare

from .fixtures import EXAMPLES, package
from .test_release_verifier import COMMIT, Repository
from .test_validation import catalog

NAME = "example/tools"
TAG = "v1.0.0"
DATE = "2026-12-01T12:02:03Z"
REF = f"/git/ref/tags/{TAG}"
RELEASE = f"/releases/tags/{TAG}"


class TagTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.catalog = catalog(self.root / "catalog")
        self.files = self.root / "uploads"
        shutil.copytree(EXAMPLES / "publisher/dist", self.files)
        self.metadata = self.files / "rusty-smithy.json"
        self.api = Repository(NAME, 100)
        self.api.document("").update(fork=False, owner={"id": 20})
        self.api.release(TAG, 200, DATE)
        self.event: tag_release.Push = {
            "repository": self.api.document("").copy(),
            "ref": "refs/tags/" + TAG,
            "created": True,
            "deleted": False,
            "forced": False,
            "before": "0" * 40,
            "after": COMMIT,
        }
        self.path = self.root / "event"
        self.env = {
            "EXPECTED_REPOSITORY": NAME,
            "EXPECTED_REPOSITORY_ID": "100",
            "EXPECTED_OWNER_ID": "20",
            "EXPECTED_WORKFLOW": "release.yml",
            "TAG_PREFIX": "v",
            "MODELS": "greeting.smithy",
            "PLUGIN": "",
            "DEPENDENCIES": "",
            "ARCHIVES": "false",
            "DRAFT_ID": "200",
            "GITHUB_REPOSITORY": NAME,
            "GITHUB_REPOSITORY_ID": "100",
            "GITHUB_REPOSITORY_OWNER_ID": "20",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_EVENT_PATH": str(self.path),
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_RUN_ID": "111",
            "GITHUB_SHA": COMMIT,
            "GITHUB_WORKFLOW_SHA": COMMIT,
            "GITHUB_REF_PROTECTED": "true",
            "GITHUB_REF": self.event["ref"],
            "GITHUB_WORKFLOW_REF": f"{NAME}/.github/workflows/release.yml@refs/tags/{TAG}",
            "SOURCE_TOKEN": "read",
        }
        get = self.enterContext(
            patch("registry_tools.release_verifier.HTTPSConnection")
        ).return_value
        get.getresponse.side_effect = lambda: self.api(
            "https://api.github.com" + get.request.call_args.args[1],
            headers=get.request.call_args.kwargs["headers"],
            timeout=15,
        )
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network")))

    def invoke(self, step: str, **changes: str) -> dict[str, str]:
        self.path.write_text(json.dumps(self.event))
        return tag_release.run(step, self.env | changes, self.files, self.catalog)

    def upload_draft(self) -> None:
        self.env["CHECKED"] = self.invoke("preflight")["checked"]
        for number, path in enumerate(sorted(self.files.iterdir()), 300):
            self.api.upload(number, path.name, path.read_bytes())
        tag = self.event["ref"].removeprefix("refs/tags/")
        release = self.api.document("/releases/tags/" + tag)
        self.api.routes["/releases/200"] = release | {"draft": True, "published_at": None}
        release["immutable"] = True

    def publish(self) -> None:
        self.upload_draft()
        self.assertEqual(self.invoke("draft"), {})
        outputs = self.invoke("confirm")
        self.assertEqual(
            outputs,
            {
                "release-id": "200",
                "published-at": DATE,
                "manifest-sha256": sha256(self.metadata.read_bytes()).hexdigest(),
            },
        )
        self.env.update({key.upper().replace("-", "_"): value for key, value in outputs.items()})

    def test_annotated_push_to_one_review_request(self) -> None:
        tip = "b" * 40
        self.api.routes["/git/tags/" + tip] = {
            "sha": tip,
            "object": self.api.document(REF)["object"],
        }
        self.api.document(REF)["object"] = {"type": "tag", "sha": tip}
        self.event["after"] = tip
        self.publish()
        shutil.rmtree(self.files)
        self.env["VERIFIED_EVENT"] = self.invoke("verify")["receipt"]
        self.assertTrue(all(h["Authorization"] == "Bearer read" for _, h, _ in self.api.calls))
        self.env.pop("SOURCE_TOKEN")
        self.env["REGISTRY_ISSUE_TOKEN"] = "write"
        issues: list[Issue] = []

        def post(repo: str, token: str, path: str, data: Issue | None = None) -> object:
            self.assertEqual((repo, token), (publisher.REGISTRY, "write"))
            if data is None:
                return issues
            self.assertEqual(path, "issues")
            created: Issue = {**data, "number": 1, "state": "open"}
            issues.append(created)
            return created

        count = len(self.api.calls)
        with patch.object(publisher, "registry_api", side_effect=post):
            self.assertEqual(
                self.invoke("submit"),
                {"issue-url": f"https://github.com/{publisher.REGISTRY}/issues/1"},
            )
            with self.assertRaisesRegex(ValueError, "already requested"):
                self.invoke("submit")
        self.assertEqual(len(self.api.calls), count)
        (issue,) = issues
        request = parse_issue(issue)
        self.assertEqual(request, publisher.request(NAME, TAG))
        diff = prepare(self.catalog, self.root / "candidate", request, transport=self.api)
        self.assertIn("registry/example/tools.json", diff)

    def test_only_expected_new_protected_tag_workflow(self) -> None:
        for name, value in {
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_REF_PROTECTED": "false",
            "GITHUB_REPOSITORY": "other/tools",
            "GITHUB_REPOSITORY_ID": "101",
            "GITHUB_REPOSITORY_OWNER_ID": "21",
            "GITHUB_WORKFLOW_SHA": "c" * 40,
            "GITHUB_WORKFLOW_REF": f"{NAME}/.github/workflows/release.yml@refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_SERVER_URL": "https://other",
            "EXPECTED_WORKFLOW": "other.yml",
            "TAG_PREFIX": "rust-v",
        }.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.invoke("preflight", **{name: value})
        for key, item in {
            "ref": "refs/heads/main",
            "created": False,
            "deleted": True,
            "forced": True,
            "before": COMMIT,
            "repository": self.api.document("") | {"fork": True},
        }.items():
            with (
                self.subTest(key=key),
                patch.dict(cast(dict[str, object], self.event), {key: item}),
                self.assertRaises(ValueError),
            ):
                self.invoke("preflight")
        self.assertFalse(self.api.calls)

    def test_only_enrolled_public_repository_and_live_tag(self) -> None:
        for changes in ({"owner": {"id": 30}}, {"id": 10}, {"private": True}, {"fork": True}):
            with patch.dict(self.api.document(""), changes), self.assertRaises(ValueError):
                self.invoke("preflight")
        self.api.document(REF)["object"]["sha"] = "d" * 40
        with self.assertRaisesRegex(ValueError, "tag target"):
            self.invoke("preflight")

    def test_tag_prefix_must_start_with_a_letter_or_digit(self) -> None:
        self.event["ref"] = ref = "refs/tags/_v1.0.0"
        with self.assertRaisesRegex(ValueError, "protected release tag"):
            self.invoke(
                "preflight",
                GITHUB_REF=ref,
                GITHUB_WORKFLOW_REF=f"{NAME}/.github/workflows/release.yml@{ref}",
                TAG_PREFIX="_v",
            )
        self.assertFalse(self.api.calls)

    def test_manifest_and_prerequisites_checked_before_writes(self) -> None:
        for changes in (
            {"MODELS": "missing.smithy"},
            {"PLUGIN": "tools"},
            {"DEPENDENCIES": "other/traits:v1.2.3"},
            {"ARCHIVES": "yes"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.invoke("preflight", **changes)
        manifest = json.loads(self.metadata.read_bytes())
        manifest["version"] = "1.0.1"
        self.metadata.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "version"):
            self.invoke("preflight")
        manifest["version"] = "1.0.0"
        manifest["dependencies"] = [{"repository": "other/traits", "tag": "tools-v1.2.3"}]
        self.metadata.write_text(json.dumps(manifest))
        self.env["DEPENDENCIES"] = "other/traits:tools-v1.2.3"
        with self.assertRaisesRegex(ValueError, "unavailable dependency"):
            self.invoke("preflight")
        self.assertFalse(self.api.calls)
        self.catalog = catalog(self.root / "ready", package("other/traits", offset=10))
        self.invoke("preflight")

    def test_reused_tag_and_repository_identity_conflict(self) -> None:
        prior = package()
        prior["releases"][0]["tag"] = TAG
        self.catalog = catalog(self.root / "taken", prior)
        with self.assertRaisesRegex(ValueError, "tag already"):
            self.invoke("preflight")
        self.catalog = catalog(self.root / "other", package("other/tools"))
        with self.assertRaisesRegex(ValueError, "identity"):
            self.invoke("preflight")
        self.assertFalse(self.api.calls)

    def test_rust_distribution_tag_requires_its_exact_target_and_arguments(self) -> None:
        tag = "rust-v1.0.0"
        self.api.release(tag, 200, DATE)
        self.event["ref"] = "refs/tags/" + tag
        self.env.update(
            GITHUB_REF=self.event["ref"],
            GITHUB_WORKFLOW_REF=f"{NAME}/.github/workflows/rust-distribution.yml@refs/tags/{tag}",
            EXPECTED_WORKFLOW="rust-distribution.yml",
            TAG_PREFIX="rust-v",
            PLUGIN="tools",
        )
        name = "tools-" + tag_release.TARGET
        binary = self.files / name
        binary.write_bytes(b"test binary")
        binary.chmod(0o644)  # The runner's artifact download drops executable bits.
        manifest = json.loads(self.metadata.read_bytes())
        target = {"asset": name, "sha256": sha256(binary.read_bytes()).hexdigest()}
        manifest["plugins"] = [
            {
                "name": "tools",
                "protocol": "smithy-run-v1",
                "args": ["--settings", "{settings}", "--output", "{output}"],
                "targets": {tag_release.TARGET: target},
            }
        ]
        self.metadata.write_text(json.dumps(manifest))
        self.publish()
        self.invoke("verify")
        for change in ({"args": ["--other"]}, {"targets": {"other-target-x64": target}}):
            with patch.dict(manifest["plugins"][0], change):
                self.metadata.write_text(json.dumps(manifest))
                with self.assertRaisesRegex(ValueError, "plugin contract"):
                    self.invoke("preflight")

    def test_undeclared_or_different_archives_and_invalid_checksums(self) -> None:
        check = self.enterContext(patch.object(distribution, "check_archive"))
        for suffix in ("src", tag_release.TARGET):
            archive = self.files / f"tools-1.0.0-{suffix}.tar.gz"
            archive.write_bytes(b"archive")
            checksum = archive.with_suffix(".gz.sha256")
            checksum.write_text(f"{sha256(b'archive').hexdigest()}  {archive.name}\n")
        with self.assertRaisesRegex(ValueError, "exact"):
            self.invoke("preflight")
        self.env["ARCHIVES"] = "true"
        self.publish()
        self.assertEqual(check.call_count, 6)
        changed = next(a for a in self.api.assets if a["name"].endswith("src.tar.gz"))
        changed["digest"] = None
        self.api.routes[f"/releases/assets/{changed['id']}"] = b"changed"
        with self.assertRaisesRegex(ValueError, "published bytes"):
            self.invoke("confirm")
        checksum.write_text("stale")
        with self.assertRaisesRegex(ValueError, "archive checksum"):
            self.invoke("preflight")

    def test_read_only_checks_reject_excessive_upload_count(self) -> None:
        for number in range(tag_release.MAX_TAG_FILES - 1):
            (self.files / str(number)).touch()
        with self.assertRaisesRegex(ValueError, "too many files"):
            self.invoke("preflight")
        self.assertFalse(self.api.calls)

    def test_wrong_draft_or_incomplete_uploads_stop_publication(self) -> None:
        self.upload_draft()
        for change in (
            {"id": 201},
            {"tag_name": "v1.0.1"},
            {"url": "unexpected"},
            {"draft": False},
            {"published_at": DATE},
        ):
            with (
                patch.dict(self.api.document("/releases/200"), change),
                self.assertRaises(ValueError),
            ):
                self.invoke("draft")
        for bad_id in ("", "0", "-1", "1\nid=2"):
            with self.assertRaises(ValueError):
                self.invoke("draft", DRAFT_ID=bad_id)
        self.api.assets[0]["state"] = "starter"
        with self.assertRaisesRegex(ValueError, "not uploaded"):
            self.invoke("draft")
        self.api.assets[0]["state"] = "uploaded"
        self.api.routes["/releases/assets/300"] = b"wrong bytes"
        with self.assertRaises(ValueError):
            self.invoke("draft")
        self.api.assets.pop()
        with self.assertRaisesRegex(ValueError, "upload set"):
            self.invoke("draft")

    def test_replaced_annotated_tag_at_same_commit_is_rejected(self) -> None:
        # Even if the push reports the peeled commit, pin the original tag object.
        target = self.api.document(REF)["object"]
        for letter in ("b", "d"):
            tip = letter * 40
            self.api.routes["/git/tags/" + tip] = {"sha": tip, "object": target}
            self.api.document(REF)["object"] = {"type": "tag", "sha": tip}
            if letter == "b":
                self.publish()
        for step in ("draft", "confirm"):
            with self.assertRaisesRegex(ValueError, "tag changed"):
                self.invoke(step)

    def test_public_release_must_be_the_same_draft_and_immutable(self) -> None:
        self.publish()
        with self.assertRaisesRegex(ValueError, "release identity"):
            self.invoke("confirm", DRAFT_ID="201")
        for step in ("confirm", "verify"):
            for immutable in (False, None):
                with (
                    patch.dict(self.api.document(RELEASE), immutable=immutable),
                    self.assertRaises(ValueError),
                ):
                    self.invoke(step)

    def test_changed_or_additional_uploads(self) -> None:
        self.publish()
        self.api.upload(901, "unexpected", b"extra")
        with self.assertRaisesRegex(ValueError, "upload set"):
            self.invoke("confirm")
        self.metadata.write_bytes(self.metadata.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "staged files"):
            self.invoke("confirm")

    def test_replaced_publication_or_event_never_submits(self) -> None:
        self.publish()
        self.env["VERIFIED_EVENT"] = self.invoke("verify")["receipt"]
        changes = {
            "RELEASE_ID": "201",
            "PUBLISHED_AT": "2026-12-01T00:00:00Z",
            "MANIFEST_SHA256": "0" * 64,
        }
        for name, value in changes.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.invoke("verify", **{name: value})
        with patch.object(publisher, "submit") as submit:
            for name, value in (changes | {"GITHUB_RUN_ID": "222"}).items():
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "verified tag"):
                    self.invoke("submit", **{name: value})
            self.event["after"] = "c" * 40
            with self.assertRaisesRegex(ValueError, "verified tag"):
                self.invoke("submit")
            submit.assert_not_called()

    def test_bad_input_has_static_diagnostic(self) -> None:
        with patch.dict(os.environ, {"GITHUB_EVENT_PATH": "secret"}, clear=True):
            with self.assertRaises(SystemExit) as error:
                tag_release.main(["submit"])
            self.assertNotIn("secret", str(error.exception))
