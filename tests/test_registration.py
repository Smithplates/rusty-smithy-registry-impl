import json
import os
import re
import unittest
from contextlib import chdir
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from typing import cast
from unittest.mock import patch

from registry_tools import ROOT, indexes
from registry_tools import registration_workflow as workflow
from registry_tools.models import Manifest, Package
from registry_tools.registration import Issue, git, parse_issue, snapshot, validate_pr
from registry_tools.validation import validate_transition

from .test_release_verifier import PACKAGE, RAW, REQUEST, TAG, GitHub, JsonObject
from .test_validation import catalog

REPOSITORY = "example/registry"
HEAD = "f" * 40
RegistryResponse = Issue | JsonObject | list[JsonObject] | None


def form_issue() -> Issue:
    form = (ROOT / "templates/registration/issue.yml").read_text()
    label = re.search(r"label: (.*)", form)
    language = re.search(r"render: (.*)", form)
    assert label is not None and language is not None
    request = dedent(form.split("value: |\n")[1].split("    validations:")[0])
    return {
        "number": 17,
        "state": "open",
        "title": "[Register] tools",
        "body": f"### {label[1]}\n\n```{language[1]}\n{request}```".replace("\n", "\r\n"),
    }


class Registry:
    """Only implement the API methods available to the two issue jobs."""

    def __init__(self, base: str) -> None:
        self.base = base
        self.issue = form_issue()
        self.ref: JsonObject | None = None
        self.tree: JsonObject | None = None
        self.pulls: list[JsonObject] = []
        self.writes: list[str] = []

    def __call__(self, path: str, payload: JsonObject | None = None) -> RegistryResponse:
        if payload is not None:
            self.writes.append(path)
        if path == "issues/17":
            return self.issue
        if path == "git/ref/heads/main":
            return {"object": {"sha": self.base}}
        if path == "git/trees":
            self.tree = payload
            return {"sha": "a" * 40}
        if path.startswith("git/matching-refs/heads/"):
            return [self.ref] if self.ref else []
        if path == "git/commits":
            assert payload is not None
            self.commit: JsonObject = {
                "tree": {"sha": payload["tree"]},
                "parents": [{"sha": p} for p in payload["parents"]],
            }
            return {"sha": HEAD}
        if path == "git/commits/" + HEAD:
            return self.commit
        if path == "git/refs" and not self.ref:
            assert payload is not None
            self.ref = {"ref": payload["ref"], "object": {"sha": payload["sha"]}}
            return self.ref
        if path.startswith("git/ref/heads/registration/"):
            return self.ref
        if path.startswith("pulls?"):
            return self.pulls
        if path == "pulls" and not self.pulls:
            assert payload is not None
            self.pulls.append(
                {
                    **payload,
                    "state": "open",
                    "number": 20,
                    "head": {"sha": HEAD, "repo": {"full_name": REPOSITORY}},
                    "base": {"ref": payload["base"], "sha": self.base},
                }
            )
            return self.pulls[0]
        raise AssertionError(f"unexpected API call: {path}")


def commit() -> str:
    git("add", "-A")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "snapshot")
    return git("rev-parse", "HEAD").decode().strip()


def commit_tree(revision: str, *parents: str) -> str:
    args = [arg for parent in parents for arg in ("-p", parent)]
    return (
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit-tree",
            f"{revision}^{{tree}}",
            *args,
            "-m",
            "snapshot",
        )
        .decode()
        .strip()
    )


class WorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(TemporaryDirectory())
        self.root = Path(tmp)
        self.repo = catalog(self.root / "trusted")
        self.enterContext(chdir(self.repo))
        git("init", "-b", "main")
        self.base = commit()
        self.registry = Registry(self.base)
        self.enterContext(patch.object(workflow, "api", self.registry))
        self.github = GitHub()
        connection = self.enterContext(
            patch("registry_tools.release_verifier.HTTPSConnection")
        ).return_value
        connection.getresponse.side_effect = lambda: self.github(
            "https://api.github.com" + connection.request.call_args.args[1],
            headers=connection.request.call_args.kwargs["headers"],
            timeout=15,
        )
        self.event = self.root / "event.json"
        self.event.write_text(json.dumps({"issue": {"number": 17, "body": "stale"}}))
        self.output = self.root / "output"
        self.summary = self.root / "summary"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GITHUB_EVENT_PATH": str(self.event),
                    "GH_TOKEN": "read-only",
                    "GITHUB_REPOSITORY": REPOSITORY,
                    "TOOL_SHA": self.base,
                    "GITHUB_OUTPUT": str(self.output),
                    "GITHUB_STEP_SUMMARY": str(self.summary),
                    "RUNNER_TEMP": tmp,
                },
            )
        )

    def verify(self) -> bytes:
        workflow.main("verify")
        digest = self.output.read_text().strip().removeprefix("digest=")
        raw = (self.root / "registration/proposal.json").read_bytes()
        self.assertEqual(sha256(raw).hexdigest(), digest)
        self.assertEqual(self.registry.writes, [])
        os.environ.update(DIGEST=digest, GH_TOKEN="writer")
        return raw

    def commit_proposal(self, raw: bytes) -> str:
        changes: dict[str, str] = json.loads(raw)[3]
        for name, text in changes.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return commit()

    def test_current_issue_to_review_no_candidate_execution_or_merge(self) -> None:
        self.assertEqual(parse_issue(self.registry.issue), REQUEST)
        self.verify()
        workflow.main("open")
        self.assertTrue(self.github.calls)
        self.assertTrue(
            all(h["Authorization"] == "Bearer read-only" for _, h, _ in self.github.calls)
        )
        self.assertEqual(self.registry.writes, ["git/trees", "git/commits", "git/refs", "pulls"])
        assert self.registry.tree is not None
        self.assertEqual(
            self.registry.tree["base_tree"], git("rev-parse", "HEAD^{tree}").decode().strip()
        )
        diff = {entry["path"]: entry["content"] for entry in self.registry.tree["tree"]}
        self.assertEqual(len(diff), 4)
        self.assertEqual(json.loads(diff["registry/example/tools.json"]), PACKAGE)
        (pull,) = self.registry.pulls
        self.assertIn("Closes #17", pull["body"])
        self.assertIn("(version `1.2.3`)", pull["body"])
        self.assertIn("Plugins: 2, models: 1, payloads: 3", pull["body"])
        self.assertIn("close and reopen", pull["body"])
        self.assertIn(self.base, pull["body"])
        self.assertIn("/pull/20", self.summary.read_text())
        self.assertEqual(git("status", "--porcelain"), b"")
        workflow.main("open")
        self.assertEqual(self.registry.writes.count("git/refs"), 1)
        self.assertEqual(self.registry.writes.count("pulls"), 1)
        self.registry.commit["tree"]["sha"] = "b" * 40
        with self.assertRaisesRegex(ValueError, "conflicting"):
            workflow.main("open")

    def test_long_version_is_truncated_only_in_review_text(self) -> None:
        version = "9" * 66_000 + ".0.0"
        manifest: Manifest = json.loads(RAW)
        manifest["version"] = version
        self.github.manifest(manifest)
        self.verify()
        workflow.main("open")
        (pull,) = self.registry.pulls
        self.assertLessEqual(len(pull["body"]), 65_536)
        self.assertIn(f"version `{version[:128]}`, truncated", pull["body"])
        self.assertIn(self.base, pull["body"])
        assert self.registry.tree is not None
        diff = {entry["path"]: entry["content"] for entry in self.registry.tree["tree"]}
        package: Package = json.loads(diff["registry/example/tools.json"])
        self.assertEqual(package["releases"][-1]["manifest"]["version"], version)

    def test_changed_input_or_base_never_creates_branch(self) -> None:
        raw = self.verify()
        with self.assertRaisesRegex(ValueError, "digest"):
            workflow.open_review(raw + b" ", os.environ["DIGEST"], self.base, 17, REPOSITORY)
        body = self.registry.issue["body"]
        assert body is not None
        self.registry.issue["body"] = body.replace(TAG, "v2")
        with self.assertRaisesRegex(ValueError, "issue changed"):
            workflow.main("open")
        self.registry.issue = form_issue()
        self.registry.base = HEAD
        with self.assertRaisesRegex(ValueError, "main changed"):
            workflow.main("open")
        self.assertFalse(self.registry.writes)

    def test_invalid_issues_do_not_write_or_download(self) -> None:
        body = form_issue()["body"]
        assert body is not None
        changes: tuple[dict[str, object], ...] = (
            {"pull_request": {}},
            {"state": "closed"},
            {"title": "Other"},
            {"body": body + body},
            {"body": body.replace(TAG, "latest")},
            {"body": body.replace("example/tools", "../workflows")},
            {"body": body.replace('"tag":', '"tag":"v1","tag":')},
            {"body": body.replace(TAG, "$(id)::error::")},
        )
        for change in changes:
            self.registry.issue = cast(Issue, form_issue() | change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                workflow.main("verify")
        self.assertFalse(self.registry.writes or self.github.calls or self.output.exists())
        log = workflow.diagnostic(ValueError("\n::add-mask::x\r##[error]\x1b[0m"))
        for text in ("\r", "\n", "::", "##[", "\x1b"):
            self.assertNotIn(text, log)

    def test_direct_pr_pinned_blobs_and_policy(self) -> None:
        head = self.commit_proposal(self.verify())
        self.assertTrue(validate_pr(self.base, head, transport=self.github))
        Path("registry_tools").mkdir()
        Path("registry_tools/contracts.py").write_text('raise AssertionError("candidate code")')
        mixed = commit()
        with self.assertRaisesRegex(ValueError, "separate"):
            validate_pr(self.base, mixed, transport=self.github)
        self.assertFalse(validate_pr(head, mixed, transport=self.github))
        git("checkout", "-b", "updated", self.base)
        Path("registry/bad").symlink_to("elsewhere")
        with self.assertRaisesRegex(ValueError, "unsafe Git entry"):
            validate_pr(self.base, commit(), transport=self.github)
        with self.assertRaisesRegex(ValueError, "update the PR"):
            validate_pr(git("rev-parse", "HEAD").decode().strip(), head, transport=self.github)

    def test_direct_pr_allows_equivalent_alias_maps_without_a_move(self) -> None:
        base = self.commit_proposal(self.verify())
        aliases = Path("history/aliases.json")
        aliases.parent.mkdir()
        aliases.write_text('{"schemaVersion":1,"aliases":{}}')
        empty = commit()
        self.assertTrue(validate_pr(base, empty, transport=self.github))
        aliases.write_text('{"schemaVersion":1,"aliases":{"example/old":100}}')
        with self.assertRaisesRegex(ValueError, "aliases must preserve history"):
            validate_pr(empty, commit(), transport=self.github)

    def test_wrong_case_catalog_roots_in_pr_and_existing_base(self) -> None:
        proposal = self.commit_proposal(self.verify())
        aliases = self.root / "aliases.json"
        aliases.write_text('{"schemaVersion":1,"aliases":{}}')
        oid = git("hash-object", "-w", str(aliases)).decode().strip()

        def add_root(revision: str, name: str, parent: str) -> str:
            # Build case collisions in the index even on case-insensitive filesystems.
            git("read-tree", revision)
            git("update-index", "--add", "--cacheinfo", f"100644,{oid},{name}/aliases.json")
            return commit_tree(git("write-tree").decode().strip(), parent)

        for name in ("History", "Registry", "Plugin_db"):
            bad = add_root(self.base, name, self.base)
            head = add_root(proposal, name, bad)
            for base, tip in ((self.base, bad), (bad, head)):
                with (
                    self.subTest(name=name, base=base),
                    self.assertRaisesRegex(ValueError, f"expected {name.lower()}, found {name}"),
                ):
                    validate_pr(base, tip, transport=self.github)

    def test_unrelated_unicode_paths_in_pr_and_existing_base(self) -> None:
        proposal = self.verify()
        Path("café").mkdir()
        Path("café/notes.txt").touch()
        base = commit()
        self.assertFalse(validate_pr(self.base, base, transport=self.github))
        head = self.commit_proposal(proposal)
        self.assertTrue(validate_pr(base, head, transport=self.github))

    def test_first_parent_replay_requires_one_reviewed_transition(self) -> None:
        Path("registry/example").mkdir()
        Path("registry/example/tools.json").write_bytes(indexes.encode(PACKAGE))
        incomplete = commit()
        indexes.update(self.repo, check=False)
        head = commit()
        self.assertTrue(validate_pr(self.base, head, transport=self.github))

        def replay(tip: str) -> None:
            before = self.root / tip / self.base
            snapshot(self.base, before)
            revisions = git("rev-list", "--first-parent", "--reverse", f"{self.base}..{tip}")
            for revision in revisions.decode().splitlines():
                after = self.root / tip / revision
                snapshot(revision, after)
                validate_transition(before, after)
                before = after

        replay(commit_tree(head, self.base))  # Squash
        replay(commit_tree(head, self.base, head))  # Merge commit
        # Rebase preserves the two separate trees on main's first-parent chain.
        with self.assertRaisesRegex(ValueError, "stale plugin_db"):
            replay(commit_tree(head, commit_tree(incomplete, self.base)))

    def test_stale_pr_classifies_only_branch_changes(self) -> None:
        Path("registry/example").mkdir()
        Path("registry/example/tools.json").write_bytes(indexes.encode(PACKAGE))
        indexes.update(self.repo, check=False)
        main = commit()
        git("checkout", "-b", "docs", self.base)
        Path("README.md").write_text("Updated documentation")
        self.assertFalse(validate_pr(main, commit(), transport=self.github))
        Path("registry/extra").touch()
        with self.assertRaisesRegex(ValueError, "update the PR"):
            validate_pr(main, commit(), transport=self.github)
        self.assertFalse(self.github.calls)

    def test_ambiguous_merge_base_fails_closed(self) -> None:
        Path("README.md").write_text("First")
        first = commit()
        git("checkout", "-b", "other", self.base)
        Path("README.md").write_text("Second")
        second = commit()
        main = commit_tree(first, first, second)
        head = commit_tree(first, second, first)
        with self.assertRaisesRegex(ValueError, "merge base"):
            validate_pr(main, head, transport=self.github)

    def test_human_reopen_revalidates_when_bot_pr_has_no_downstream_check(self) -> None:
        raw = self.verify()
        workflow.main("open")
        self.assertEqual(self.github.paths().count("/releases/assets/301"), 2)
        head = self.commit_proposal(raw)
        git("update-ref", "refs/pull/20/head", head)
        git("checkout", "--detach", self.base)
        git("config", f"url.{self.repo.as_uri()}.insteadOf", f"https://github.com/{REPOSITORY}.git")
        (pull,) = self.registry.pulls
        pull["head"]["sha"] = head
        self.event.write_text(json.dumps({"action": "reopened", "pull_request": pull}))
        os.environ.update(GH_TOKEN="read-only", GIT_ALLOW_PROTOCOL="file")

        def read(path: str) -> RegistryResponse:
            return pull if path == "pulls/20" else self.registry(path)

        with patch.object(workflow, "api", read):
            workflow.main("validate")
            self.assertIn(f"Validated `{self.base}` → `{head}`", self.summary.read_text())
            self.assertEqual(self.github.paths().count("/releases/assets/301"), 3)
            self.assertEqual(git("rev-parse", "HEAD").decode().strip(), self.base)
            pull["head"]["sha"] = HEAD
            with self.assertRaisesRegex(ValueError, "PR changed"):
                workflow.main("validate")
