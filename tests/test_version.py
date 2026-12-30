import unittest
from importlib.metadata import version as installed
from pathlib import Path
from tomllib import loads

from scripts.version import version


class VersionTests(unittest.TestCase):
    def test_installed_version(self) -> None:
        project = Path(__file__).resolve().parents[1] / "pyproject.toml"
        value = loads(project.read_text())["project"]["version"]
        self.assertEqual(version(value, f"v{value}"), installed("rusty-smithy-registry-impl"))

    def test_normal_versions(self) -> None:
        self.assertEqual(version("0.1.0"), "0.1.0")
        self.assertEqual(version("12.0.100", "v12.0.100"), "12.0.100")
        for value in ("01.1.0", "1.01.0", "1.0.00", "1.0", "v1.2.3", "1.0.0-rc1", "1.0.0+test"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                version(value)

    def test_tag_matches_project(self) -> None:
        for tag in ("v0.1.1", "V0.1.0", "0.1.0", "v0.1.0-rc.1", "v0.1.0\n", ""):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                version("0.1.0", tag)
