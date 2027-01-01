"""Run against the registry checkout mounted in the action image."""

import unittest
from pathlib import Path

from registry_tools import contracts, publisher
from registry_tools.publisher import REGISTRY
from registry_tools.validation import load_snapshot


class CatalogTests(unittest.TestCase):
    def test_examples_match_the_catalog_schemas(self) -> None:
        contracts.parse("release", Path("examples/rusty-smithy.json").read_bytes())
        contracts.parse("request", Path("examples/request.json").read_bytes())
        contracts.parse("package", Path("examples/package.json").read_bytes())
        contracts.parse("search", Path("examples/search-index.json").read_bytes())

    def test_snapshot(self) -> None:
        load_snapshot(Path.cwd())

    def test_staged_publisher(self) -> None:
        examples = Path("examples/publisher")
        publisher.check_stage(examples / "dist", "example/tools", {})
        with self.assertRaises(ValueError):
            publisher.check_stage(examples / "broken", "example/tools", {})


class ActionTests(unittest.TestCase):
    def test_examples_pin_tools_and_keep_submission_separate(self) -> None:
        example = Path("examples/publisher")
        check = (example / "check-release.yml").read_text()
        submit = (example / "request-registration.yml").read_text()
        self.assertIn("persist-credentials: false", check)
        self.assertNotIn("secrets.", check)
        self.assertNotIn("checkout", submit)
        self.assertIn("types: [published]", submit)
        self.assertIn("environment: registry-request", submit)
        self.assertIn("group: smithy-registration-${{ github.event.release.id }}", submit)
        self.assertIn("!github.event.repository.fork", submit)
        for name, template in (("check-release", check), ("request-registration", submit)):
            self.assertIn(f"{REGISTRY}/actions/{name}@", template)
            self.assertNotIn(": write", template)
            action = (Path("actions") / name / "action.yml").read_text()
            self.assertIn("docker run", action)
            self.assertIn("Smithplates/rusty-smithy-registry-impl@", action)
            self.check_pins(action + "\n" + template)
            if name == "request-registration":
                read, write = action.split("    - name: Open review issue")
                self.assertNotIn("inputs.registry-issue-token", read)
                self.assertNotIn("github.token", write)
                self.assertIn("steps.verify.outputs.receipt", write)

    def check_pins(self, workflow: str) -> None:
        for line in workflow.splitlines():
            if "uses:" in line:
                self.assertRegex(line, r"@[a-f0-9]{40}$")
            if "run:" in line:
                self.assertNotIn("${{", line)

    def test_writer_rerun_downloads_the_verified_attempt(self) -> None:
        verify, review = Path("templates/registration/register.yml").read_text().split("  review:")
        self.assertIn("attempt: ${{ github.run_attempt }}", verify.split("    steps:")[0])
        self.assertIn("name: proposal-${{ github.run_attempt }}", verify)
        self.assertIn("name: proposal-${{ needs.verify.outputs.attempt }}", review)
        self.assertIn("DIGEST: ${{ needs.verify.outputs.digest }}", review)

    def test_guide_writer_uses_verified_attempt_and_separate_authorization(self) -> None:
        workflow = Path(".github/workflows/site-guides.yml").read_text()
        self.check_pins(workflow)
        collect, writer = workflow.split("  open:")
        self.assertIn("      guide:", collect.split("permissions:")[0])
        self.assertIn("attempt: ${{ github.run_attempt }}", collect.split("    steps:")[0])
        self.assertIn("name: site-guides-${{ github.run_attempt }}", collect)
        self.assertIn("name: site-guides-${{ needs.collect.outputs.attempt }}", writer)
        self.assertIn("DIGEST: ${{ needs.collect.outputs.digest }}", writer)
        self.assertIn("needs.collect.outputs.digest != ''", writer)
        self.assertIn("environment: site-guides", writer)
        self.assertIn("repositories: smithplates.ai", writer)
        self.assertNotIn("SITE_TOKEN", collect)
        for job in (collect, writer):
            self.assertIn("vars.SITE_GUIDES_ENABLED == 'true'", job)
            self.assertIn("ref: ${{ github.workflow_sha }}", job)
            self.assertIn("fetch-depth: 0", job)
            self.assertIn("persist-credentials: false", job)

    def test_templates_trust_and_trigger_boundary(self) -> None:
        register = Path("templates/registration/register.yml").read_text()
        validate = Path("templates/registration/validate.yml").read_text()
        for text in (register, validate):
            self.check_pins(text)
            count = text.count("actions/checkout@")
            self.assertGreater(count, 0)
            self.assertEqual(count, text.count("ref: ${{ github.workflow_sha }}"))
            self.assertEqual(count, text.count("persist-credentials: false"))
            self.assertEqual(count, text.count("Smithplates/rusty-smithy-registry-impl@"))
            self.assertEqual(count, text.count("docker run"))
        self.assertIn("pull_request_target:", validate)
        self.assertNotIn("write", validate)
        self.assertNotIn("write", register.split("  review:")[0])
        self.assertNotRegex(register, r"(?m)^concurrency\s*:")
        self.assertIn("!github.event.issue.pull_request", register)
        self.assertIn("github.event.comment.body == 'retry'", register)
        self.assertIn("needs.verify.outputs.digest", register)
