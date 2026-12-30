"""First registrations in a disposable Git repository, with in-memory releases."""

import json
import os
import unittest
from contextlib import chdir
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from registry_tools import contracts, indexes
from registry_tools.models import Asset, Manifest, Package, Release
from registry_tools.registration import git, parse_issue, prepare, snapshot, validate_pr

from .fixtures import rename
from .test_release_verifier import REQUEST, TAG, GitHub, Reply, Repository

GENERATOR = "demo/smithplates"
TARGET = "x86_64-unknown-linux-gnu"
BINARY = f"smithplates-{TARGET}"
FIRST = "rust-v0.1.0"
SECOND = "rust-v0.1.1"


def smithplates(
    repo: Repository, tag: str, version: str, day: int, *, binary: bytes | None = None
) -> dict[str, bytes]:
    repo.release(tag, 400 + day, f"2026-01-{day:02}T00:00:00Z")
    if binary is None:
        binary = f"fixture generator {version}\n".encode()
    files = {BINARY: binary}

    def evidence(name: str) -> Asset:
        return {"asset": name, "sha256": sha256(files[name]).hexdigest()}

    for suffix in ("http", "http.client-bindings", "http.model-policies", "sql", "sql.service"):
        files[f"smithplates.codegen.{suffix}.smithy"] = f"// fixture {suffix}\n".encode()
    manifest: Manifest = {
        "schemaVersion": 1,
        "name": "Smithplates",
        "authors": ["Demo Publisher"],
        "description": "Generate HTTP services and clients, SQL schemas and JPA entities.",
        "version": version,
        "keywords": ["http", "jpa", "sql"],
        "languages": ["java", "python", "rust", "typescript"],
        "models": [evidence(name) for name in files if name.endswith(".smithy")],
        "plugins": [
            {
                "name": "smithplates",
                "protocol": "smithy-run-v1",
                "args": ["--settings", "{settings}", "--output", "{output}"],
                "targets": {TARGET: evidence(BINARY)},
            }
        ],
    }
    files["rusty-smithy.json"] = indexes.encode(manifest)
    for asset_id, (name, data) in enumerate(files.items(), start=500 + day * 10):
        repo.upload(asset_id, name, data)
    return files


def revision(ref: str) -> str:
    return git("rev-parse", ref).decode().strip()


def commit() -> str:
    git("add", "-A")
    git("commit", "-m", "Catalog snapshot")
    return revision("HEAD")


class RegistrationRehearsal(unittest.TestCase):
    def setUp(self) -> None:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.repo = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(self.repo))
        git("init", "--template=", "-b", "main")
        git("config", "user.name", "Registry test")
        git("config", "user.email", "registry@example.com")
        Path("registry").mkdir()
        Path("registry/.gitkeep").touch()
        indexes.update(self.repo, check=False)
        commit()

        self.tools = GitHub()
        self.generator = Repository(GENERATOR, 400)
        self.first = smithplates(self.generator, FIRST, "0.1.0", day=1)
        self.good = self.approve(self.propose(GENERATOR, FIRST))

    def get(self, url: str, *, headers: dict[str, str], timeout: int) -> Reply:
        repo = self.tools if url.startswith(self.tools.root) else self.generator
        return repo(url, headers=headers, timeout=timeout)

    def changes(self, repository: str, tag: str) -> dict[str, str]:
        raw = json.dumps(REQUEST | {"repository": repository, "tag": tag})
        request = parse_issue(
            {
                "state": "open",
                "title": f"[Register] {repository}",
                "body": f"### Registration request\n\n```json\n{raw}\n```",
            }
        )
        with TemporaryDirectory() as tmp:
            return prepare(self.repo, Path(tmp) / "proposal", request, transport=self.get)

    def propose(self, repository: str, tag: str) -> str:
        git("switch", "--detach", "main")
        changes = self.changes(repository, tag)
        expected = {
            f"registry/{repository}.json",
            f"plugin_db/packages/{repository}.json",
            "plugin_db/search-index.json",
        }
        if not Path(f"registry/{repository}.json").exists():
            expected.add("plugin_db/plugin_list_index.txt")
        self.assertEqual(changes.keys(), expected)
        for name, text in changes.items():
            path = Path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
        return commit()

    def commit_package(self, doc: Package) -> str:
        path = Path(f"registry/{doc['repository']}.json")
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(indexes.encode(doc))
        indexes.update(self.repo, check=False)
        return commit()

    def approve(self, head: str) -> str:
        self.assertEqual(git("branch", "--show-current"), b"")
        self.assertTrue(validate_pr(revision("main"), head, transport=self.get))
        git("switch", "main")
        git("merge", "--ff-only", head)
        self.assertEqual(revision("main"), head)
        return head

    def read(self, sha: str, path: str) -> bytes:
        return git("show", f"{sha}:plugin_db/{path}")

    def details(self, sha: str, name: str = GENERATOR) -> list[Release]:
        return contracts.parse("package", self.read(sha, f"packages/{name}.json"))["releases"]

    def check_files(self, release: Release, files: dict[str, bytes]) -> None:
        records = list(contracts.uploads(release))
        self.assertCountEqual([r["asset"] for r in records], files.keys())
        for record in records:
            data = files[record["asset"]]
            self.assertEqual(record["size"], len(data))
            self.assertEqual(record["sha256"], sha256(data).hexdigest())

    def test_two_publishers_version_lookup_and_withdrawal(self) -> None:
        self.approve(self.propose(REQUEST["repository"], TAG))
        second = smithplates(self.generator, SECOND, "0.1.1", day=2)
        approved = self.approve(self.propose(GENERATOR, SECOND))
        self.assertEqual(self.changes(GENERATOR, SECOND), {})
        self.assertEqual(
            self.read(approved, "plugin_list_index.txt"), b"demo/smithplates\nexample/tools\n"
        )
        found = contracts.parse("search", self.read(approved, "search-index.json"))["releases"]
        self.assertEqual(
            [(r["repository"], r["tag"], r["authors"], sorted(r["plugins"])) for r in found],
            [
                (GENERATOR, SECOND, ["Demo Publisher"], ["smithplates"]),
                (GENERATOR, FIRST, ["Demo Publisher"], ["smithplates"]),
                ("example/tools", TAG, ["A. Publisher"], ["check-service", "report"]),
            ],
        )
        newest, older = self.details(approved)
        self.assertEqual(
            [(r["tag"], r["manifest"]["version"]) for r in (newest, older)],
            [(SECOND, "0.1.1"), (FIRST, "0.1.0")],
        )
        self.check_files(newest, second)
        self.check_files(older, self.first)
        (tools,) = self.details(approved, "example/tools")
        self.assertEqual(tools["tag"], TAG)
        files = {
            asset["name"]: self.tools.payload(f"/releases/assets/{asset['id']}")
            for asset in self.tools.assets
            if asset["name"] != "extras.zip"
        }
        self.check_files(tools, files)

        git("switch", "--detach", "main")
        path = Path(f"registry/{GENERATOR}.json")
        doc = contracts.parse("package", path.read_bytes())
        advisory = "Use rust-v0.1.1."
        doc["releases"][0].update({"status": "withdrawn", "advisory": advisory})
        withdrawn = self.approve(self.commit_package(doc))
        self.assertEqual(
            self.details(withdrawn), [newest, older | {"status": "withdrawn", "advisory": advisory}]
        )
        current = contracts.parse("search", self.read(withdrawn, "search-index.json"))["releases"]
        self.assertEqual(current, [found[0], found[1] | {"status": "withdrawn"}, found[2]])
        self.assertEqual(self.details(approved), [newest, older])

    def check_last_good(self) -> None:
        self.assertEqual(revision("main"), self.good)
        (release,) = self.details("main")
        self.assertEqual((release["tag"], release["status"]), (FIRST, "active"))
        self.check_files(release, self.first)

    def reject(self, head: str, error: str) -> None:
        with self.assertRaisesRegex(ValueError, error):
            self.approve(head)
        self.check_last_good()

    def test_replaced_bytes_before_merge(self) -> None:
        head = self.propose(REQUEST["repository"], TAG)
        binary = next(a for a in self.generator.assets if a["name"] == BINARY)
        self.generator.routes[f"/releases/assets/{binary['id']}"] = b"x" * len(self.first[BINARY])
        self.reject(head, "GitHub digest mismatch")

    def test_consistent_replacement_before_merge(self) -> None:
        head = self.propose(REQUEST["repository"], TAG)
        # Rebuild the manifest and GitHub digests while keeping the release and asset IDs.
        replacement = b"x" * len(self.first[BINARY])
        smithplates(self.generator, FIRST, "0.1.0", day=1, binary=replacement)
        self.reject(head, f"GitHub evidence differs: {GENERATOR}:{FIRST}")

    def test_conflicting_version_under_new_tag(self) -> None:
        smithplates(self.generator, "other", "0.1.0", day=2)
        with self.assertRaisesRegex(ValueError, "duplicate tag, package version or release ID"):
            self.propose(GENERATOR, "other")
        self.check_last_good()

    def test_stale_search_index(self) -> None:
        self.propose(REQUEST["repository"], TAG)
        git("restore", "--source=main", "plugin_db/search-index.json")
        self.reject(commit(), "stale plugin_db: search-index.json")

    def test_withdrawn_release_still_requires_verified_move(self) -> None:
        git("switch", "--detach", "main")
        path = Path(f"registry/{GENERATOR}.json")
        doc = contracts.parse("package", path.read_bytes())
        path.unlink()
        moved = "other/smithplates"
        rename(doc, moved)
        doc["releases"][0].update({"status": "withdrawn", "advisory": "Missing upload."})
        Path("history").mkdir()
        Path("history/aliases.json").write_bytes(
            indexes.encode({"schemaVersion": 1, "aliases": {GENERATOR: 400}})
        )
        head = self.commit_package(doc)

        by_id = "https://api.github.com/repositories/400"
        old = self.generator.document("")
        self.generator = Repository(moved, 400)
        self.generator.routes[by_id] = old
        self.reject(head, "repository move disagrees with GitHub")
        self.generator.routes[by_id] = self.generator.document("")
        self.approve(head)
        self.assertEqual(self.details("main", moved)[0]["status"], "withdrawn")

    def test_snapshot_reads_only_committed_catalog_blobs(self) -> None:
        git("switch", "--detach", "main")
        Path(".gitattributes").write_text("*.json export-ignore\n")
        Path("registry_tools").mkdir()
        Path("registry_tools/validation.py").write_text("raise AssertionError()\n")
        path = Path(f"registry/{GENERATOR}.json")
        expected = b"\n" + path.read_bytes()
        path.write_bytes(expected)
        head = commit()
        path.write_text("uncommitted change")

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot(head, root)
            self.assertEqual((root / path).read_bytes(), expected)
            self.assertEqual({p.name for p in root.iterdir()}, {"registry", "plugin_db"})
            indexes.update(root, check=True)
