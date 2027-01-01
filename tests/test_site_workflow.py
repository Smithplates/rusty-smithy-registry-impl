import json
import os
import shutil
import unittest
from contextlib import chdir
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from registry_tools import indexes, release_verifier, site_workflow, site_writer
from registry_tools.approval_history import replay
from registry_tools.models import Package
from registry_tools.registration import git
from registry_tools.site_proposals import REGISTRY, Proposal, check_catalog, restore, select

from .fixtures import package, rename
from .test_registration import commit, commit_tree
from .test_validation import catalog, withdraw

FILES = {
    "report": {"index.md": b"# Report\r\n", "plot.png": b"\x89PNG\r\n\x1a\n\xff"},
    "check-service": {"index.md": b"# Check\n"},
}


def documented() -> Package:
    doc = package("Example/Tools")
    release = doc["releases"][0]
    release["docs"] = {"sourceCommit": "a" * 40, "plugins": {}}
    for plugin in release["manifest"]["plugins"]:
        name = plugin["name"]
        plugin["docsDir"] = f"docs/{name}/"
        release["docs"]["plugins"][name] = {
            "files": [
                {"path": path, "size": len(data), "sha256": sha256(data).hexdigest()}
                for path, data in FILES[name].items()
            ]
        }
    return doc


class GuideJobs(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.repo = catalog(self.root / "registry")
        self.enterContext(chdir(self.repo))
        git("init", "-b", "main")
        self.empty = commit()
        self.doc = documented()
        self.approval = self.record()
        self.event = self.root / "event"
        self.output = self.root / "output"
        self.summary = self.root / "summary"
        self.artifact = self.root / "guides/proposal.json"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GH_TOKEN": "read-only",
                    "GITHUB_REPOSITORY": REGISTRY,
                    "GITHUB_EVENT_PATH": str(self.event),
                    "GITHUB_OUTPUT": str(self.output),
                    "GITHUB_STEP_SUMMARY": str(self.summary),
                    "RUNNER_TEMP": str(self.root),
                },
            )
        )
        self.fetch = self.enterContext(
            patch.object(release_verifier, "fetch_docs", return_value=FILES)
        )
        self.current = self.enterContext(patch.object(site_workflow, "current_base"))
        self.batch = self.enterContext(patch.object(site_writer, "Batch"))
        self.preflight = self.batch.return_value.preflight
        self.preflight.side_effect = self.prepare
        self.publish = Mock(return_value="opened")
        self.push(self.empty, self.approval)

    def prepare(self, proposals: list[Proposal]) -> list[Mock]:
        def writer(p: Proposal) -> Mock:
            return Mock(directory=p.directory, publish=lambda: self.publish(p))

        return [writer(p) for p in proposals]

    def record(self, *extra: Package, aliases: dict[str, int] | None = None) -> str:
        for folder in ("registry", "history", "plugin_db"):
            if Path(folder).exists():
                shutil.rmtree(folder)
        catalog(self.repo, self.doc, *extra, aliases=aliases)
        return commit()

    def event_data(self, **fields: object) -> None:
        self.event.write_bytes(
            indexes.encode({"repository": {"full_name": REGISTRY, "id": 1514154573}, **fields})
        )

    def push(self, before: str, after: str) -> None:
        os.environ.update(GITHUB_EVENT_NAME="push", TOOL_SHA=after)
        self.event_data(ref="refs/heads/main", before=before, after=after)

    def dispatch(self, main: str, approval: str) -> None:
        os.environ.update(GITHUB_EVENT_NAME="workflow_dispatch", TOOL_SHA=main)
        self.event_data(ref="main", inputs={"approval": approval})

    def collect(self) -> bytes:
        site_workflow.main("collect")
        digest = self.output.read_text().splitlines()[-1].removeprefix("digest=")
        raw = self.artifact.read_bytes()
        self.assertEqual(sha256(raw).hexdigest(), digest)
        os.environ.update(SITE_TOKEN="website", DIGEST=digest)
        return raw

    def test_new_guides_use_one_fetch_and_separate_scoped_writes(self) -> None:
        self.collect()
        self.fetch.assert_called_once_with(
            "Example/Tools", 100, self.doc["releases"][0], token="read-only"
        )
        self.publish.assert_not_called()
        site_workflow.main("open")
        self.preflight.assert_called_once()
        self.assertEqual(len(self.preflight.call_args.args[0]), 2)
        self.assertEqual(self.publish.call_count, 2)
        self.fetch.assert_called_once()
        first, second = self.publish.call_args_list
        self.assertEqual(self.batch.call_args.kwargs["token"], "website")
        self.batch.call_args.kwargs["check_current"]()
        self.current.assert_called_with(self.approval)
        p = first.args[0]
        self.assertNotEqual(p.branch, second.args[0].branch)
        self.assertEqual(p.directory, "content/plugins/100/report/1.2.3")
        self.assertEqual(p.paths()[p.directory + "/docs/plot.png"], FILES["report"]["plot.png"])
        self.assertEqual(json.loads(p.paths()[p.directory + "/metadata.json"]), p.metadata)
        self.assertEqual(p.metadata["registryCommit"], self.approval)
        self.assertEqual(p.metadata["docsDir"], "docs/report/")
        title, body = p.review()
        self.assertIn("report 1.2.3", title)
        for expected in (
            self.approval,
            "Example/Tools/tree/" + "a" * 40,
            "tools-v1.2.3",
            "A. Publisher",
            "MIT",
            sha256(FILES["report"]["index.md"]).hexdigest(),
        ):
            self.assertIn(expected, body)

    def test_preflight_failure_blocks_all_writes(self) -> None:
        self.collect()
        self.preflight.side_effect = ValueError("refresh catalog")
        with self.assertRaisesRegex(ValueError, "refresh catalog"):
            site_workflow.main("open")
        self.publish.assert_not_called()

    def test_reconcile_one_sibling_still_checks_the_whole_release(self) -> None:
        self.dispatch(self.approval, self.approval)
        self.event_data(
            ref="main", inputs={"approval": self.approval, "guide": "200/check-service"}
        )
        raw = self.collect()
        self.assertIn("Only propose `200/check-service`", self.summary.read_text())
        self.assertEqual(set(json.loads(raw)["200"]), {"report", "check-service"})
        site_workflow.main("open")
        self.publish.assert_called_once()
        self.assertEqual(self.publish.call_args.args[0].metadata["plugin"], "check-service")
        wrong = raw.replace(b"report", b"absent")
        self.artifact.write_bytes(wrong)
        os.environ["DIGEST"] = sha256(wrong).hexdigest()
        with self.assertRaisesRegex(ValueError, "inventory"):
            site_workflow.main("open")
        self.publish.assert_called_once()

    def test_manual_selection_is_exact_and_limited_to_eligible_guides(self) -> None:
        self.dispatch(self.approval, self.approval)
        for guide in ("report", "200/", "201/report", "200/Report", "200/../report", None):
            self.event_data(ref="main", inputs={"approval": self.approval, "guide": guide})
            with self.subTest(guide=guide), self.assertRaises(ValueError):
                site_workflow.main("collect")
        self.fetch.assert_not_called()
        self.preflight.assert_not_called()

    def test_report_success_before_interrupted_write(self) -> None:
        self.collect()
        self.publish.side_effect = ["https://example.org/pull/1", OSError("interrupted")]
        with self.assertRaisesRegex(OSError, "interrupted"):
            site_workflow.main("open")
        text = self.summary.read_text()
        self.assertIn("content/plugins/100/report/1.2.3", text)
        self.assertIn("https://example.org/pull/1", text)
        self.assertNotIn("content/plugins/100/check-service/1.2.3", text)

    def test_long_publisher_fields_preserve_license_and_identity_in_review(self) -> None:
        history = replay(self.approval)
        p = restore(select(history, {self.approval}), self.collect())[0]
        p.metadata["authors"] = ["A" * 3000]
        p.metadata["version"] = "1" * 96 + ".1.1"
        p.metadata["plugin"] = "P" * 100
        p = replace(p, repository="O" * 39 + "/" + "R" * 100)
        title, body = p.review()
        self.assertLessEqual(len(title), 256)
        self.assertIn(p.metadata["plugin"], title)
        self.assertIn(p.metadata["version"], title)
        self.assertIn(p.repository, body)
        self.assertIn("MIT", body)
        self.assertIn("see metadata.json", body)

    def test_recover_after_expiry_and_two_moves_keep_the_original_approval(self) -> None:
        raw = self.collect()
        self.artifact.unlink()
        self.artifact.parent.rmdir()
        self.fetch.reset_mock()
        rename(self.doc, "Example/Second")
        self.record(aliases={"example/tools": 100})
        rename(self.doc, "Other/Third")
        self.doc["releases"][0].update({"status": "deprecated", "advisory": "Use another release."})
        main = self.record(aliases={"example/tools": 100, "example/second": 100})
        self.push(self.approval, main)
        site_workflow.main("collect")
        self.fetch.assert_not_called()
        self.assertFalse(self.artifact.exists())
        self.dispatch(main, self.approval)
        self.assertEqual(self.collect(), raw)
        self.fetch.assert_called_once_with(
            "Other/Third", 100, self.doc["releases"][0], token="read-only"
        )
        site_workflow.main("open")
        p = self.publish.call_args_list[0].args[0]
        self.assertEqual(p.repository, "Other/Third")
        self.assertEqual(p.metadata["repository"], "Example/Tools")
        self.assertEqual(p.metadata["registryCommit"], self.approval)
        self.assertIn("Other/Third/tree", p.review()[1])
        history = replay(main)
        check_catalog(
            history,
            history.metadata(main),
            Path("plugin_db/packages/other/third.json").read_bytes(),
            p,
        )
        with self.assertRaisesRegex(ValueError, "refresh"):
            check_catalog(
                history,
                history.metadata(self.approval),
                git("show", self.approval + ":plugin_db/packages/example/tools.json"),
                p,
            )

    def test_only_approved_commits_on_the_main_chain_can_be_reconciled(self) -> None:
        side = commit_tree(self.approval, commit_tree(self.empty, self.empty))
        main = commit_tree(self.approval, self.approval, side)
        git("checkout", "--detach", main)
        for sha in (self.empty, main, side, "z" * 40, self.approval[:8]):
            with self.subTest(sha=sha), self.assertRaises(ValueError):
                self.dispatch(main, sha)
                site_workflow.main("collect")
        self.push(side, main)
        with self.assertRaisesRegex(ValueError, "first-parent"):
            site_workflow.main("collect")
        self.fetch.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_earlier_pin_can_lag_unrelated_changes_but_must_match_history(self) -> None:
        pkg = Path("plugin_db/packages/example/tools.json").read_bytes()
        other = package("Example/Other", offset=10)
        main = self.record(other)
        self.push(self.empty, main)
        raw = self.collect()
        history = replay(main)
        self.assertEqual(set(history.approvals), {"200", "210"})
        proposal = restore(select(history, {self.approval}), raw)[0]
        pin = history.metadata(self.approval)
        check_catalog(history, pin, pkg, proposal)
        wrong = json.loads(history.metadata(main))
        del wrong["approvals"]["210"]
        for meta, data in [(pin, pkg + b" "), (indexes.encode(wrong), pkg), (pin + b"\n", pkg)]:
            with self.assertRaisesRegex(ValueError, "refresh"):
                check_catalog(history, meta, data, proposal)
        self.doc["releases"][0]["advisory"] = "Recheck your configuration."
        updated = self.record(other)
        with self.assertRaisesRegex(ValueError, "refresh"):
            check_catalog(replay(updated), pin, pkg, proposal)

    def test_intermediate_evidence_edit_fails_even_when_reverted(self) -> None:
        self.doc["releases"][0]["docs"]["sourceCommit"] = "b" * 40
        self.record()
        self.doc = documented()
        self.dispatch(self.record(), self.approval)
        with self.assertRaisesRegex(ValueError, "changed release evidence"):
            site_workflow.main("collect")
        self.fetch.assert_not_called()

    def test_withdrawal_prevents_retry_even_with_an_old_artifact(self) -> None:
        self.collect()
        withdraw(self.doc)
        self.dispatch(self.record(), self.approval)
        with self.assertRaisesRegex(ValueError, "eligible"):
            site_workflow.main("open")
        self.artifact.unlink()
        site_workflow.main("collect")
        self.assertFalse(self.artifact.exists())
        self.fetch.assert_called_once()
        self.publish.assert_not_called()

    def test_artifact_cannot_choose_releases_paths_or_content(self) -> None:
        raw = self.collect()
        self.artifact.write_bytes(raw + b" ")
        with self.assertRaisesRegex(ValueError, "digest"):
            site_workflow.main("open")
        for data in (
            b"{}",
            raw.replace(b"index.md", b"other.md"),
            raw.replace(b"report", b"unknown"),
            raw.replace(b"IyBD", b"IyBE"),
            raw.replace(b"IyBD", b"????"),
        ):
            self.assertNotEqual(data, raw)
            self.artifact.write_bytes(data)
            os.environ["DIGEST"] = sha256(data).hexdigest()
            with self.assertRaises(ValueError):
                site_workflow.main("open")
        self.preflight.assert_not_called()

    def test_main_must_still_match_at_collection_and_open(self) -> None:
        self.collect()
        self.current.side_effect = ValueError("main changed")
        for mode in ("open", "collect"):
            with self.assertRaisesRegex(ValueError, "main changed"):
                site_workflow.main(mode)
        self.preflight.assert_not_called()
