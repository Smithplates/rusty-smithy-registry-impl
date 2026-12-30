"""Check registry readiness before either tag action can prepare an image."""

from .test_tag_actions import Runner

REPO = "repos/Smithplates/rusty-smithy-plugin-registry"


class TagSetupTests(Runner):
    def setUp(self) -> None:
        super().setUp()
        self.activate()

        # Change one response from the action fixture, leaving the others intact.
        self.env.update(GH_TOKEN="publisher", GITHUB_TOKEN="fallback")
        gh = self.temp / "gh"
        gh.rename(gh.with_name("gh-fixture"))
        gh.write_text("""#!/bin/sh
set -eu
test "$GH_HOST" = github.com
case "$2" in
    */actions/workflows/*) test -z "${GH_TOKEN-}${GITHUB_TOKEN-}" ;;
esac
if test "$2" = "${ENDPOINT-}"; then
    "$0-fixture" "$@" | jq "$FILTER"
    exit "$STATUS"
fi
exec "$0-fixture" "$@"
""")
        gh.chmod(0o700)

    def reject(self, endpoint: str, change: str, status: int = 0) -> None:
        self.env.update(ENDPOINT=endpoint, FILTER=change, STATUS=str(status))
        self.assertNotEqual(self.call("tag-setup.sh"), 0)
        self.assertNotIn("docker", self.log.read_text())

    def test_workflow_lookups_are_public(self) -> None:
        self.assertEqual(self.call("tag-setup.sh"), 0)
        for name in ("validate.yml", "register.yml"):
            self.assertIn(f"gh api {REPO}/actions/workflows/{name}\n", self.log.read_text())

    def test_require_public_registry_with_issues_on_default_main(self) -> None:
        for change in (
            ".id += 1",
            ".full_name |= ascii_downcase",
            ".private = true",
            '.default_branch = "other"',
            ".has_issues = false",
            '.has_issues = "true"',
            "empty",
            "., .",
        ):
            with self.subTest(change=change):
                self.reject(REPO, change)

    def test_require_both_exact_workflows_active(self) -> None:
        for name in ("validate.yml", "register.yml"):
            for change in ('.state = "disabled_manually"', '.path = "other.yml"', "del(.state)"):
                with self.subTest(name=name, change=change):
                    self.reject(f"{REPO}/actions/workflows/{name}", change)

    def test_workflow_path_must_exist_in_the_main_tree(self) -> None:
        workflows = self.catalog / ".github/workflows"
        workflows.rename(workflows.with_name("other"))
        workflows.symlink_to("other")
        self.git(self.catalog, "add", ".github")
        self.git(self.catalog, "commit", "-m", "move workflows")
        self.assertNotEqual(self.call("tag-setup.sh"), 0)
        self.assertNotIn("docker", self.log.read_text())

    def test_reject_failed_requests_even_with_valid_json(self) -> None:
        for endpoint in (REPO, f"{REPO}/actions/workflows/register.yml"):
            with self.subTest(endpoint=endpoint):
                self.reject(endpoint, ".", status=1)
