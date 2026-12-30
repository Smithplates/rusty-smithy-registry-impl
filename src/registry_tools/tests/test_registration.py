import json
import os
import re
import unittest
from contextlib import chdir
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest.mock import patch

from registry_tools import ROOT, indexes
from registry_tools import registration_workflow as workflow
from registry_tools.registration import git, parse_issue, snapshot, validate_pr
from registry_tools.validation import validate_transition

from .test_release_verifier import GitHub, PACKAGE, RAW, REQUEST, TAG
from .test_validation import catalog

TEMPLATES = ROOT / "templates/registration"
REPOSITORY = "example/registry"
HEAD = "f" * 40


def form_issue():
    form = (TEMPLATES / "issue.yml").read_text()
    label = re.search(r"label: (.*)", form)[1]
    language = re.search(r"render: (.*)", form)[1]
    request = dedent(form.split("value: |\n")[1].split("    validations:")[0])
    return {
        "number": 17, "state": "open", "title": "[Register] tools",
        "body": f"### {label}\n\n```{language}\n{request}```".replace("\n", "\r\n"),
    }


class Registry:
    """Only implement the API methods available to the two issue jobs."""

    def __init__(self, base):
        self.base = base
        self.issue = form_issue()
        self.ref = None
        self.tree = None
        self.pulls = []
        self.writes = []

    def __call__(self, path, payload=None):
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
            self.commit = {
                "tree": {"sha": payload["tree"]}, "parents": [{"sha": p} for p in payload["parents"]]
            }
            return {"sha": HEAD}
        if path == "git/commits/" + HEAD:
            return self.commit
        if path == "git/refs" and not self.ref:
            self.ref = {"ref": payload["ref"], "object": {"sha": payload["sha"]}}
            return self.ref
        if path.startswith("git/ref/heads/registration/"):
            return self.ref
        if path.startswith("pulls?"):
            return self.pulls
        if path == "pulls" and not self.pulls:
            self.pulls.append({
                **payload, "state": "open", "number": 20,
                "head": {"sha": HEAD, "repo": {"full_name": REPOSITORY}},
                "base": {"ref": payload["base"], "sha": self.base},
            })
            return self.pulls[0]
        raise AssertionError(f"unexpected API call: {path}")


def commit():
    git("add", "-A")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "snapshot")
    return git("rev-parse", "HEAD").decode().strip()


def commit_tree(revision, *parents):
    args = [arg for parent in parents for arg in ("-p", parent)]
    return git(
        "-c", "user.name=Test", "-c", "user.email=test@example.org",
        "commit-tree", f"{revision}^{{tree}}", *args, "-m", "snapshot",
    ).decode().strip()


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.root = Path(tmp)
        self.repo = catalog(self.root / "trusted")
        self.enterContext(chdir(self.repo))
        git("init", "-b", "main")
        self.base = commit()
        self.registry = Registry(self.base)
        self.enterContext(patch.object(workflow, "api", self.registry))
        self.github = GitHub()
        connection = self.enterContext(patch("registry_tools.release_verifier.HTTPSConnection")).return_value
        connection.getresponse.side_effect = lambda: self.github(
            "https://api.github.com" + connection.request.call_args.args[1],
            headers=connection.request.call_args.kwargs["headers"], timeout=15,
        )
        self.event = self.root / "event.json"
        self.event.write_text(json.dumps({"issue": {"number": 17, "body": "stale"}}))
        self.output = self.root / "output"
        self.summary = self.root / "summary"
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_EVENT_PATH": str(self.event), "GH_TOKEN": "read-only",
            "GITHUB_REPOSITORY": REPOSITORY, "TOOL_SHA": self.base,
            "GITHUB_OUTPUT": str(self.output), "GITHUB_STEP_SUMMARY": str(self.summary),
            "RUNNER_TEMP": tmp,
        }))

    def verify(self):
        workflow.main("verify")
        digest = self.output.read_text().strip().removeprefix("digest=")
        raw = (self.root / "registration/proposal.json").read_bytes()
        self.assertEqual(sha256(raw).hexdigest(), digest)
        self.assertEqual(self.registry.writes, [])
        os.environ.update(DIGEST=digest, GH_TOKEN="writer")
        return raw

    def commit_proposal(self, raw):
        for name, text in json.loads(raw)[3].items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return commit()

    def test_current_issue_to_review_no_candidate_execution_or_merge(self):
        self.assertEqual(parse_issue(self.registry.issue), REQUEST)
        self.verify()
        workflow.main("open")
        self.assertTrue(self.github.calls)
        self.assertTrue(all(h["Authorization"] == "Bearer read-only" for _, h, _ in self.github.calls))
        self.assertEqual(self.registry.writes, ["git/trees", "git/commits", "git/refs", "pulls"])
        self.assertEqual(self.registry.tree["base_tree"], git("rev-parse", "HEAD^{tree}").decode().strip())
        diff = {entry["path"]: entry["content"] for entry in self.registry.tree["tree"]}
        self.assertEqual(len(diff), 4)
        self.assertEqual(json.loads(diff["registry/example/tools.json"]), PACKAGE)
        pull, = self.registry.pulls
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

    def test_long_version_is_truncated_only_in_review_text(self):
        version = "9" * 66_000 + ".0.0"
        self.github.manifest(json.loads(RAW) | {"version": version})
        self.verify()
        workflow.main("open")
        pull, = self.registry.pulls
        self.assertLessEqual(len(pull["body"]), 65_536)
        self.assertIn(f"version `{version[:128]}`, truncated", pull["body"])
        self.assertIn(self.base, pull["body"])
        diff = {entry["path"]: entry["content"] for entry in self.registry.tree["tree"]}
        package = json.loads(diff["registry/example/tools.json"])
        self.assertEqual(package["releases"][-1]["manifest"]["version"], version)

    def test_changed_input_or_base_never_creates_branch(self):
        raw = self.verify()
        with self.assertRaisesRegex(ValueError, "digest"):
            workflow.open_review(raw + b" ", os.environ["DIGEST"], self.base, 17, REPOSITORY)
        self.registry.issue["body"] = self.registry.issue["body"].replace(TAG, "v2")
        with self.assertRaisesRegex(ValueError, "issue changed"):
            workflow.main("open")
        self.registry.issue = form_issue()
        self.registry.base = HEAD
        with self.assertRaisesRegex(ValueError, "main changed"):
            workflow.main("open")
        self.assertFalse(self.registry.writes)

    def test_invalid_issues_do_not_write_or_download(self):
        body = form_issue()["body"]
        for change in (
            {"pull_request": {}}, {"state": "closed"}, {"title": "Other"},
            {"body": body + body}, {"body": body.replace(TAG, "latest")},
            {"body": body.replace("example/tools", "../workflows")},
            {"body": body.replace('"tag":', '"tag":"v1","tag":')},
            {"body": body.replace(TAG, "$(id)::error::")},
        ):
            self.registry.issue = form_issue() | change
            with self.subTest(change=change), self.assertRaises(ValueError):
                workflow.main("verify")
        self.assertFalse(self.registry.writes or self.github.calls or self.output.exists())
        log = workflow.diagnostic(ValueError("\n::add-mask::x\r##[error]\x1b[0m"))
        for text in ("\r", "\n", "::", "##[", "\x1b"):
            self.assertNotIn(text, log)

    def test_direct_pr_pinned_blobs_and_policy(self):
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

    def test_direct_pr_allows_equivalent_alias_maps_without_a_move(self):
        base = self.commit_proposal(self.verify())
        aliases = Path("history/aliases.json")
        aliases.parent.mkdir()
        aliases.write_text('{"schemaVersion":1,"aliases":{}}')
        empty = commit()
        self.assertTrue(validate_pr(base, empty, transport=self.github))
        aliases.write_text('{"schemaVersion":1,"aliases":{"example/old":100}}')
        with self.assertRaisesRegex(ValueError, "aliases must preserve history"):
            validate_pr(empty, commit(), transport=self.github)

    def test_wrong_case_catalog_roots_in_pr_and_existing_base(self):
        proposal = self.commit_proposal(self.verify())
        aliases = self.root / "aliases.json"
        aliases.write_text('{"schemaVersion":1,"aliases":{}}')
        oid = git("hash-object", "-w", str(aliases)).decode().strip()

        def add_root(revision, name, parent):
            # Build case collisions in the index even on case-insensitive filesystems.
            git("read-tree", revision)
            git("update-index", "--add", "--cacheinfo", f"100644,{oid},{name}/aliases.json")
            return commit_tree(git("write-tree").decode().strip(), parent)

        for name in ("History", "Registry", "Plugin_db"):
            bad = add_root(self.base, name, self.base)
            head = add_root(proposal, name, bad)
            for base, tip in ((self.base, bad), (bad, head)):
                with self.subTest(name=name, base=base), self.assertRaisesRegex(
                    ValueError, f"expected {name.lower()}, found {name}"
                ):
                    validate_pr(base, tip, transport=self.github)

    def test_unrelated_unicode_paths_in_pr_and_existing_base(self):
        proposal = self.verify()
        Path("café").mkdir()
        Path("café/notes.txt").touch()
        base = commit()
        self.assertFalse(validate_pr(self.base, base, transport=self.github))
        head = self.commit_proposal(proposal)
        self.assertTrue(validate_pr(base, head, transport=self.github))

    def test_first_parent_replay_requires_one_reviewed_transition(self):
        Path("registry/example").mkdir()
        Path("registry/example/tools.json").write_bytes(indexes.encode(PACKAGE))
        incomplete = commit()
        indexes.update(self.repo, check=False)
        head = commit()
        self.assertTrue(validate_pr(self.base, head, transport=self.github))

        def replay(tip):
            before = self.root / tip / self.base
            snapshot(self.base, before)
            revisions = git("rev-list", "--first-parent", "--reverse", f"{self.base}..{tip}")
            for revision in revisions.decode().splitlines():
                after = self.root / tip / revision
                snapshot(revision, after)
                validate_transition(before, after)
                before = after

        replay(commit_tree(head, self.base))        # Squash
        replay(commit_tree(head, self.base, head))  # Merge commit
        # Rebase preserves the two separate trees on main's first-parent chain.
        with self.assertRaisesRegex(ValueError, "stale plugin_db"):
            replay(commit_tree(head, commit_tree(incomplete, self.base)))

    def test_stale_pr_classifies_only_branch_changes(self):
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

    def test_ambiguous_merge_base_fails_closed(self):
        Path("README.md").write_text("First")
        first = commit()
        git("checkout", "-b", "other", self.base)
        Path("README.md").write_text("Second")
        second = commit()
        main = commit_tree(first, first, second)
        head = commit_tree(first, second, first)
        with self.assertRaisesRegex(ValueError, "merge base"):
            validate_pr(main, head, transport=self.github)

    def test_human_reopen_revalidates_when_bot_pr_has_no_downstream_check(self):
        raw = self.verify()
        workflow.main("open")
        self.assertEqual(self.github.paths().count("/releases/assets/301"), 2)
        head = self.commit_proposal(raw)
        git("update-ref", "refs/pull/20/head", head)
        git("checkout", "--detach", self.base)
        git("config", f"url.{self.repo.as_uri()}.insteadOf", f"https://github.com/{REPOSITORY}.git")
        pull, = self.registry.pulls
        pull["head"]["sha"] = head
        self.event.write_text(json.dumps({"action": "reopened", "pull_request": pull}))
        os.environ.update(GH_TOKEN="read-only", GIT_ALLOW_PROTOCOL="file")

        def read(path):
            return pull if path == "pulls/20" else self.registry(path)

        with patch.object(workflow, "api", read):
            workflow.main("validate")
            self.assertIn(f"Validated `{self.base}` → `{head}`", self.summary.read_text())
            self.assertEqual(self.github.paths().count("/releases/assets/301"), 3)
            self.assertEqual(git("rev-parse", "HEAD").decode().strip(), self.base)
            pull["head"]["sha"] = HEAD
            with self.assertRaisesRegex(ValueError, "PR changed"):
                workflow.main("validate")

    def test_writer_rerun_downloads_the_verified_attempt(self):
        verify, review = (TEMPLATES / "register.yml").read_text().split("  review:")
        self.assertIn("attempt: ${{ github.run_attempt }}", verify.split("    steps:")[0])
        self.assertIn("name: proposal-${{ github.run_attempt }}", verify)
        self.assertIn("name: proposal-${{ needs.verify.outputs.attempt }}", review)
        self.assertIn("DIGEST: ${{ needs.verify.outputs.digest }}", review)

    def test_templates_trust_and_trigger_boundary(self):
        register = (TEMPLATES / "register.yml").read_text()
        validate = (TEMPLATES / "validate.yml").read_text()
        for text in (register, validate):
            for line in text.splitlines():
                if "uses:" in line:
                    self.assertRegex(line, r"@[a-f0-9]{40}$")
                if "run:" in line:
                    self.assertNotIn("${{", line)
            self.assertEqual(text.count("actions/checkout@"), text.count("ref: ${{ github.workflow_sha }}"))
            self.assertEqual(text.count("actions/checkout@"), text.count("persist-credentials: false"))
        self.assertIn("pull_request_target:", validate)
        self.assertNotIn("write", validate)
        self.assertNotIn("write", register.split("  review:")[0])
        # Unrelated comments must not displace pending retries before the job filter.
        self.assertNotRegex(register, r"(?m)^concurrency\s*:")
        self.assertIn("!github.event.issue.pull_request", register)
        self.assertIn("github.event.comment.body == 'retry'", register)
        self.assertIn("needs.verify.outputs.digest", register)
