import json
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, cast

from registry_tools.contracts import Document, parse, verify_metadata
from registry_tools.models import Manifest, Package, Request, Search

from .fixtures import EXAMPLES

MANIFEST = (EXAMPLES / "rusty-smithy.json").read_bytes()
PACKAGE = (EXAMPLES / "package.json").read_bytes()
REQUEST = (EXAMPLES / "request.json").read_bytes()
SEARCH = (EXAMPLES / "search-index.json").read_bytes()
TAGS: dict[str, list[str]] = json.loads(
    (Path(__file__).parent / "data/exact-tags.json").read_bytes()
)

Kind = Literal["request", "release", "package", "search"]
JsonObject = dict[str, Any]


def check(kind: Kind, value: object) -> Document:
    return parse(kind, json.dumps(value).encode())


class ManifestTests(unittest.TestCase):
    def test_combined_manifest_and_distinct_advertised_ids(self) -> None:
        manifest = parse("release", MANIFEST)
        self.assertEqual([p["name"] for p in manifest["plugins"]], ["report", "check-service"])
        self.assertEqual(
            manifest["plugins"][0]["args"], ["--settings", "{settings}", "--output", "{output}"]
        )

    def test_model_only_and_binary_only(self) -> None:
        for field in ("plugins", "models"):
            with self.subTest(omit=field):
                data: dict[str, object] = json.loads(MANIFEST)
                del data[field]
                check("release", data)

    def test_required_fields_and_closed_objects(self) -> None:
        for field in ("schemaVersion", "name", "version", "authors", "description"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                data: dict[str, object] = json.loads(MANIFEST)
                del data[field]
                check("release", data)
        changes: tuple[dict[str, object], ...] = (
            {"models": [], "plugins": []},
            {"authors": []},
            {"setup": ["make"]},
            {"schemaVersion": 2},
            {"version": "latest"},
        )
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ValueError):
                check("release", json.loads(MANIFEST) | change)

    def test_invalid_plugin(self) -> None:
        changes: tuple[dict[str, object], ...] = (
            {"name": "report::alias"},
            {"name": "check-service"},
            {"targets": {}},
            {"protocol": "other"},
            {"args": ["{shell}"]},
            {"args": ["--out={output}"]},
            {"args": "run"},
            {"setup": "make"},
            {"name": "bad\n"},
        )
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ValueError):
                data: JsonObject = json.loads(MANIFEST)
                data["plugins"][0].update(change)
                check("release", data)

    def test_ordering_ids_require_portable_names_and_aliases(self) -> None:
        for field in ("before", "after"):
            data: Manifest = json.loads(MANIFEST)
            plugin = data["plugins"][0]
            plugin[field] = ["other", "foo::client"]
            check("release", data)
            for plugin_id in ("con", "Aux.txt", "a.", "foo::con", "x::x.", "aux::abc"):
                with (
                    self.subTest(field=field, plugin_id=plugin_id),
                    self.assertRaisesRegex(ValueError, "invalid plugin directory"),
                ):
                    plugin[field] = [plugin_id]
                    check("release", data)

    def test_duplicate_json_keys_and_non_integer_numbers(self) -> None:
        for change in (
            b'"schemaVersion":2,"schemaVersion":1',
            b'"schemaVersion":1.0',
            b'"schemaVersion":NaN',
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse("release", MANIFEST.replace(b'"schemaVersion": 1', change))

    def test_invalid_or_conflicting_asset(self) -> None:
        for change in (
            {"asset": "../a.smithy"},
            {"asset": "dir\\a.json"},
            {"asset": "/a.jar"},
            {"asset": "rusty-smithy.json"},
            {"asset": "a.sh"},
            {"sha256": "A" * 64},
            {"sha256": "a" * 63},
            {"url": "https://example.org/a.jar"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                data: JsonObject = json.loads(MANIFEST)
                data["models"][0].update(change)
                check("release", data)
        data = json.loads(MANIFEST)
        data["plugins"][1]["targets"]["x86_64-unknown-linux-gnu"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "conflicting asset"):
            check("release", data)

    def test_explicit_dependency_per_repository(self) -> None:
        data: Manifest = json.loads(MANIFEST)
        data["dependencies"] = [{"repository": "Example/Models", "tag": "v1"}]
        check("release", data)
        data["dependencies"].append({"repository": "example/models", "tag": "v2"})
        with self.assertRaisesRegex(ValueError, "multiple dependencies"):
            check("release", data)

    def test_portable_asset_names(self) -> None:
        for name in ("NUL.smithy", "con.jar", "Com1.json", "lpt9.more.json", "AUX.jar"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "reserved asset"):
                data: Manifest = json.loads(MANIFEST)
                data["models"][0]["asset"] = name
                check("release", data)

    def test_documentation_requires_a_host_and_valid_port(self) -> None:
        for url in (
            "https://<invalid>/",
            "https://bad%zz.com/",
            "https://?q=x",
            "https://example.com:bogus/",
            "https://example.com:65536/",
            "https://user@example.org/",
            "https://example.org:0",
            "https://example.123/",
            "https://192.0.2.256/",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                check("release", json.loads(MANIFEST) | {"documentation": url})
        for host in ("example.org", "123.example.org", "192.0.2.1", "[2001:db8::1]"):
            with self.subTest(host=host):
                check(
                    "release", json.loads(MANIFEST) | {"documentation": f"https://{host}:443/docs"}
                )


class ReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.package = parse("package", PACKAGE)
        self.release = self.package["releases"][0]

    def test_example_assets_match_measured_bytes(self) -> None:
        fixtures = {
            "traits.smithy": b"example model\n",
            "report-linux": b"example executable\n",
            "report-arm": b"example arm executable\n",
        }
        for record in self.release["assets"]:
            raw = fixtures[record["asset"]]
            self.assertEqual(record["size"], len(raw))
            self.assertEqual(record["sha256"], sha256(raw).hexdigest())

    def test_release_asset_wins_even_when_invalid(self) -> None:
        verify_metadata(self.release, uploaded=MANIFEST, tagged=b"bad")
        for uploaded in (b"", b"bad", MANIFEST + b" ", None):
            with self.subTest(uploaded=uploaded), self.assertRaises(ValueError):
                verify_metadata(self.release, uploaded=uploaded, tagged=MANIFEST)

    def test_tag_fallback_records_commit_and_requires_absent_asset(self) -> None:
        self.release["metadata"] = {
            "commit": "a" * 40,
            "size": len(MANIFEST),
            "sha256": sha256(MANIFEST).hexdigest(),
        }
        check("package", self.package)
        verify_metadata(self.release, uploaded=None, tagged=MANIFEST)
        with self.assertRaisesRegex(ValueError, "provenance"):
            verify_metadata(self.release, uploaded=MANIFEST, tagged=MANIFEST)
        with self.assertRaisesRegex(ValueError, "missing"):
            verify_metadata(self.release, uploaded=None, tagged=None)

    def test_embedded_manifest_must_match_bytes(self) -> None:
        self.release["manifest"]["description"] = "changed"
        with self.assertRaisesRegex(ValueError, "differs"):
            verify_metadata(self.release, uploaded=MANIFEST, tagged=None)

    def test_verified_asset_coverage_and_identity(self) -> None:
        for change in (
            {"assetId": 300},
            {"sha256": "0" * 64},
            {"size": 0},
            {"url": "https://api.github.com/repos/other/tools/releases/assets/301"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                example = deepcopy(self.package)
                asset = cast(dict[str, object], example["releases"][0]["assets"][0])
                asset.update(change)
                check("package", example)
        self.release["assets"].pop()
        with self.assertRaisesRegex(ValueError, "match the manifest"):
            check("package", self.package)

    def test_withdrawal_requires_advisory(self) -> None:
        self.release["status"] = "withdrawn"
        with self.assertRaises(ValueError):
            check("package", self.package)
        self.release["advisory"] = "Upstream removed an asset."
        check("package", self.package)

    def test_duplicate_versions(self) -> None:
        self.package["releases"].append(deepcopy(self.release))
        with self.assertRaisesRegex(ValueError, "duplicate tag"):
            check("package", self.package)

    def test_self_dependency_at_any_tag(self) -> None:
        for tag in ("tools-v1.2.3", "old"):
            self.release["manifest"]["dependencies"] = [{"repository": "Example/TOOLS", "tag": tag}]
            with self.subTest(tag=tag), self.assertRaisesRegex(ValueError, "self-dependency"):
                check("package", self.package)

    def test_plugin_ids_are_portable_output_directories(self) -> None:
        for name in ("CON", "NUL.json", "tool."):
            manifest: Manifest = json.loads(MANIFEST)
            manifest["plugins"][0]["name"] = name
            index: Search = json.loads(SEARCH)
            index["releases"][0]["plugins"] = {name: ["x86_64-unknown-linux-gnu"]}
            documents: dict[Kind, Document] = {"release": manifest, "search": index}
            for kind, doc in documents.items():
                with (
                    self.subTest(name=name, kind=kind),
                    self.assertRaisesRegex(ValueError, "directory"),
                ):
                    check(kind, doc)

    def test_request_and_search_point_to_same_release(self) -> None:
        request = parse("request", REQUEST)
        row = parse("search", SEARCH)["releases"][0]
        self.assertEqual(request["repository"], self.package["repository"])
        self.assertEqual(request["tag"], self.release["tag"])
        for key in ("repository", "tag"):
            self.assertEqual(row[key], request[key])
        self.assertEqual(row["repositoryId"], self.package["repositoryId"])
        self.assertEqual(
            row["plugins"],
            {p["name"]: sorted(p["targets"]) for p in self.release["manifest"]["plugins"]},
        )
        for field in ("authors", "version", "description", "name", "keywords", "languages"):
            self.assertEqual(row[field], self.release["manifest"][field])

    def test_exact_tags_across_documents(self) -> None:
        for tag in TAGS["valid"] + TAGS["invalid"]:
            request: Request = json.loads(REQUEST)
            request["tag"] = tag
            manifest: Manifest = json.loads(MANIFEST)
            manifest["dependencies"] = [{"repository": "example/models", "tag": tag}]
            package: Package = json.loads(PACKAGE)
            package["releases"][0]["tag"] = tag
            index: Search = json.loads(SEARCH)
            index["releases"][0]["tag"] = tag
            documents: dict[Kind, Document] = {
                "request": request,
                "release": manifest,
                "package": package,
                "search": index,
            }
            for kind, data in documents.items():
                with self.subTest(kind=kind, tag=tag):
                    if tag in TAGS["valid"]:
                        self.assertEqual(check(kind, data), data)
                    else:
                        with self.assertRaises(ValueError):
                            check(kind, data)

    def test_coordinate_limits_and_unsafe_paths(self) -> None:
        data: Request = json.loads(REQUEST)
        data.update({"tag": "a" * 255, "repository": "a" * 39 + "/" + "r" * 100})
        self.assertEqual(check("request", data), data)
        for tag in ("v1\n", "a" * 256):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                check("request", json.loads(REQUEST) | {"tag": tag})
        for repository in (
            "example/..",
            "example/.",
            "https://github.com/example/tools",
            "example/nul",
            "COM9/tools",
            "owner/repo.GIT",
            "example-/tools",
            "a--b/tools",
            "a" * 40 + "/tools",
            "example/" + "r" * 101,
        ):
            with self.subTest(repository=repository), self.assertRaises(ValueError):
                check("request", json.loads(REQUEST) | {"repository": repository})

    def test_search_key_folds_repository_case_only(self) -> None:
        index: Search = json.loads(SEARCH)
        index["releases"].append(index["releases"][0] | {"repository": "Example/Tools"})
        with self.assertRaisesRegex(ValueError, "duplicate search result"):
            check("search", index)
        index["releases"][1]["tag"] = "Tools-v1.2.3"
        with self.assertRaisesRegex(ValueError, "duplicate search result"):
            check("search", index)
        index["releases"][1]["version"] = "1.2.4"
        check("search", index)
        for change in ({"repositoryId": 101}, {"repository": "other/tools"}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "identity"):
                edited = deepcopy(index)
                row = cast(dict[str, object], edited["releases"][1])
                row.update(change)
                check("search", edited)
