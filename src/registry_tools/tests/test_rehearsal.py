"""First registrations in a disposable Git repository, with in-memory releases."""

import json
import os
from contextlib import chdir
from functools import partial
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from registry_tools import contracts, indexes, publication
from registry_tools.registration import parse_issue, prepare, validate_pr
from registry_tools.validation import validate_candidate

from .test_publication import LocalCatalog
from .test_release_verifier import GitHub, Repository, REQUEST, TAG

GENERATOR = "demo/smithplates"
TARGET = "x86_64-unknown-linux-gnu"
BINARY = f"smithplates-{TARGET}"
FIRST = "rust-v0.1.0"
SECOND = "rust-v0.1.1"


def smithplates(repo, tag, version, day, *, binary=None):
    repo.release(tag, 400 + day, f"2026-01-{day:02}T00:00:00Z")
    if binary is None:
        binary = f"fixture generator {version}\n".encode()
    files = {BINARY: binary}

    def evidence(name):
        return {"asset": name, "sha256": sha256(files[name]).hexdigest()}

    for suffix in ("http", "http.client-bindings", "http.model-policies", "sql", "sql.service"):
        files[f"smithplates.codegen.{suffix}.smithy"] = f"// fixture {suffix}\n".encode()
    manifest = {
        "schemaVersion": 1,
        "name": "Smithplates",
        "authors": ["Demo Publisher"],
        "description": "Generate HTTP services and clients, SQL schemas and JPA entities.",
        "version": version,
        "keywords": ["http", "jpa", "sql"],
        "languages": ["java", "python", "rust", "typescript"],
        "models": [evidence(name) for name in files if name.endswith(".smithy")],
        "plugins": [{
            "name": "smithplates",
            "protocol": "smithy-run-v1",
            "args": ["--settings", "{settings}", "--output", "{output}"],
            "targets": {TARGET: evidence(BINARY)},
        }],
    }
    files["rusty-smithy.json"] = indexes.encode(manifest)
    for asset_id, (name, data) in enumerate(files.items(), start=500 + day * 10):
        repo.upload(asset_id, name, data)
    return files


class RegistrationRehearsal(LocalCatalog):
    def setUp(self):
        # The snapshot reader inherits the environment, unlike publication.git.
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        super().setUp()
        self.tools = GitHub()
        self.generator = Repository(GENERATOR, 400)
        self.first = smithplates(self.generator, FIRST, "0.1.0", day=1)
        self.validate = partial(validate_candidate, transport=self.get)
        self.register(GENERATOR, FIRST)
        self.good = self.publish()

    def get(self, url, **kwargs):
        repo = self.generator if url.startswith(self.generator.root) else self.tools
        return repo(url, **kwargs)

    def propose(self, repository, tag):
        raw = json.dumps(REQUEST | {"repository": repository, "tag": tag})
        request = parse_issue({
            "state": "open", "title": f"[Register] {repository}",
            "body": f"### Registration request\n\n```json\n{raw}\n```",
        })
        with TemporaryDirectory() as tmp:
            return prepare(self.remote, Path(tmp) / "proposal", request, transport=self.get)

    def register(self, repository, tag):
        changes = self.propose(repository, tag)
        expected = {f"registry/{repository}.json", f"plugin_db/packages/{repository}.json",
                    "plugin_db/search-index.json"}
        if not (self.remote / f"registry/{repository}.json").exists():
            expected.add("plugin_db/plugin_list_index.txt")
        self.assertEqual(changes.keys(), expected)
        for name, text in changes.items():
            path = self.remote / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
        self.approve()

    def approve(self):
        base = self.git("rev-parse", "main")
        self.git("switch", "--detach")
        head = self.commit(rebuild=False)
        with chdir(self.remote):
            self.assertTrue(validate_pr(base, head, transport=self.get))
        self.git("switch", "main")
        self.git("merge", "--ff-only", head)

    def publish(self):
        source = self.git("rev-parse", "main")
        base = publication.check(self.remote, source, self.validate)
        self.assert_db(base)
        publication.push(self.remote, source, base)
        self.assert_db(source)
        return source

    def read(self, sha, path):
        return publication.git(self.remote, "show", f"{sha}:plugin_db/{path}")

    def details(self, sha, name=GENERATOR):
        return contracts.parse("package", self.read(sha, f"packages/{name}.json"))["releases"]

    def check_files(self, release, files):
        records = [release["metadata"], *release["assets"]]
        self.assertCountEqual([r["asset"] for r in records], files.keys())
        for record in records:
            data = files[record["asset"]]
            self.assertEqual(record["size"], len(data))
            self.assertEqual(record["sha256"], sha256(data).hexdigest())

    def test_two_publishers_version_lookup_and_withdrawal(self):
        self.register(REQUEST["repository"], TAG)
        second = smithplates(self.generator, SECOND, "0.1.1", day=2)
        self.register(GENERATOR, SECOND)
        self.assert_db(self.good)
        approved = self.publish()
        self.assertEqual(self.propose(GENERATOR, SECOND), {})
        self.assertEqual(self.read(approved, "plugin_list_index.txt"), b"demo/smithplates\nexample/tools\n")
        found = contracts.parse("search", self.read(approved, "search-index.json"))["releases"]
        self.assertEqual(
            [(r["repository"], r["tag"], r["authors"], sorted(r["plugins"])) for r in found],
            [(GENERATOR, SECOND, ["Demo Publisher"], ["smithplates"]),
             (GENERATOR, FIRST, ["Demo Publisher"], ["smithplates"]),
             ("example/tools", TAG, ["A. Publisher"], ["check-service", "report"])],
        )
        newest, older = self.details(approved)
        self.assertEqual([(r["tag"], r["manifest"]["version"]) for r in (newest, older)],
                         [(SECOND, "0.1.1"), (FIRST, "0.1.0")])
        self.check_files(newest, second)
        self.check_files(older, self.first)
        tools, = self.details(approved, "example/tools")
        self.assertEqual(tools["tag"], TAG)
        self.check_files(tools, {
            asset["name"]: self.tools.routes[f"/releases/assets/{asset['id']}"]
            for asset in self.tools.assets if asset["name"] != "extras.zip"
        })

        doc = json.loads((self.remote / f"registry/{GENERATOR}.json").read_bytes())
        advisory = "Use rust-v0.1.1."
        doc["releases"][0].update(status="withdrawn", advisory=advisory)
        self.record(doc)
        indexes.update(self.remote, check=False)
        self.approve()
        withdrawn = self.publish()
        self.assertEqual(self.details(withdrawn),
                         [newest, older | {"status": "withdrawn", "advisory": advisory}])
        current = contracts.parse("search", self.read(withdrawn, "search-index.json"))["releases"]
        self.assertEqual(current, [found[0], found[1] | {"status": "withdrawn"}, found[2]])
        self.assertEqual(self.details(approved), [newest, older])

    def check_last_good(self):
        self.assert_db(self.good)
        release, = self.details(self.git("rev-parse", "db"))
        self.assertEqual((release["tag"], release["status"]), (FIRST, "active"))
        self.check_files(release, self.first)

    def test_replaced_bytes_after_review(self):
        self.register(REQUEST["repository"], TAG)
        binary = next(a for a in self.generator.assets if a["name"] == BINARY)
        self.generator.routes[f"/releases/assets/{binary['id']}"] = b"x" * len(self.first[BINARY])
        with self.assertRaisesRegex(ValueError, "GitHub digest mismatch"):
            self.publish()
        self.check_last_good()

    def test_consistent_replacement_after_review(self):
        self.register(REQUEST["repository"], TAG)
        # Rebuild the manifest and GitHub digests while keeping the release and asset IDs.
        replacement = b"x" * len(self.first[BINARY])
        smithplates(self.generator, FIRST, "0.1.0", day=1, binary=replacement)
        with self.assertRaisesRegex(ValueError, f"GitHub evidence differs: {GENERATOR}:{FIRST}"):
            self.publish()
        self.check_last_good()

    def test_conflicting_version_under_new_tag(self):
        smithplates(self.generator, "other", "0.1.0", day=2)
        with self.assertRaisesRegex(ValueError, "duplicate tag, package version or release ID"):
            self.propose(GENERATOR, "other")
        self.check_last_good()

    def test_stale_search_index(self):
        self.register(REQUEST["repository"], TAG)
        path = "search-index.json"
        (self.remote / "plugin_db" / path).write_bytes(self.read(self.good, path))
        self.commit(rebuild=False)
        with self.assertRaisesRegex(ValueError, "stale plugin_db: search-index.json"):
            self.publish()
        self.check_last_good()
