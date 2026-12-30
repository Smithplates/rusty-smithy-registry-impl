import json
import unittest
from collections.abc import Callable, Mapping
from copy import deepcopy
from functools import partial
from hashlib import sha256
from http.client import HTTPResponse
from io import BytesIO
from typing import Any, Never, TypedDict, Unpack, cast
from unittest.mock import Mock, patch
from urllib.parse import quote

from registry_tools import contracts
from registry_tools import release_verifier as verifier
from registry_tools.models import Coordinate, Package, Packages, Release, Request, Status

from .fixtures import EXAMPLES

REQUEST: Request = contracts.parse("request", (EXAMPLES / "request.json").read_bytes())
PACKAGE: Package = contracts.parse("package", (EXAMPLES / "package.json").read_bytes())
RAW = (EXAMPLES / "rusty-smithy.json").read_bytes()
ROOT = "https://api.github.com/repos/example/tools"
TAG = REQUEST["tag"]
RELEASE = "/releases/tags/" + TAG
REF = "/git/ref/tags/" + TAG
PAGE = "/releases/200/assets?per_page=100&page="
COMMIT = "a" * 40
TREE = "b" * 40
BLOB = "96cc8403c04d621cf6a5356572782b5a56b762ff"  # git hash-object examples/rusty-smithy.json
META = "/releases/assets/300"
MODEL = "/releases/assets/301"
CDN = "https://release-assets.githubusercontent.com/download?signature=secret"


def http_response(body: bytes, *headers: str, status: int = 200) -> HTTPResponse:
    sock = Mock()
    head = "\r\n".join((f"HTTP/1.1 {status} Test", *headers, "", ""))
    sock.makefile.return_value = BytesIO(head.encode("ascii") + body)
    result = HTTPResponse(sock)
    result.begin()
    return result


class Response(BytesIO):
    read_limit = 97

    def __init__(self, body: bytes = b"", status: int = 200, **headers: str | None) -> None:
        super().__init__(body)
        self.status = status
        self.headers = headers

    def read(self, n: int | None = -1) -> bytes:
        if n is None or not 0 < n <= verifier.CHUNK:
            raise AssertionError("unbounded read")
        return super().read(min(n, self.read_limit))


# Tests mutate raw GitHub fields to exercise malformed responses.
JsonObject = dict[str, Any]
Reply = Response | HTTPResponse
Route = JsonObject | list[JsonObject] | bytes | Callable[[], Reply]


class Repository:
    def __init__(self, name: str, repo_id: int) -> None:
        self.calls: list[tuple[str, dict[str, str], int]] = []
        self.root = f"https://api.github.com/repos/{name}"
        self.routes: dict[str, Route] = {"": {"id": repo_id, "full_name": name, "private": False}}

    def document(self, path: str) -> JsonObject:
        route = self.routes[path]
        assert isinstance(route, dict)
        return route

    def payload(self, path: str) -> bytes:
        route = self.routes[path]
        assert isinstance(route, bytes)
        return route

    def release(self, tag: str, release_id: int, published: str) -> None:
        self.assets: list[JsonObject] = []
        self.routes["/releases/tags/" + quote(tag, safe="")] = {
            "id": release_id,
            "url": f"{self.root}/releases/{release_id}",
            "published_at": published,
            "draft": False,
            "tag_name": tag,
            "assets": self.assets,
        }
        self.routes["/git/ref/tags/" + quote(tag, safe="")] = {
            "ref": "refs/tags/" + tag,
            "object": {"type": "commit", "sha": COMMIT},
        }
        self.routes[f"/releases/{release_id}/assets?per_page=100&page=1"] = self.assets

    def upload(self, id: int, name: str, data: bytes) -> None:
        path = f"/releases/assets/{id}"
        self.routes[path] = data
        self.assets.append(
            {
                "id": id,
                "name": name,
                "url": self.root + path,
                "size": len(data),
                "state": "uploaded",
                "digest": "sha256:" + sha256(data).hexdigest(),
            }
        )

    def __call__(self, url: str, *, headers: dict[str, str], timeout: int) -> Reply:
        path = url.removeprefix(self.root)
        self.calls.append((path, headers, timeout))
        if path not in self.routes:
            raise AssertionError(f"unexpected GET {path}")
        route = self.routes[path]
        if callable(route):
            return route()
        return Response(route if isinstance(route, bytes) else json.dumps(route).encode())

    def paths(self) -> list[str]:
        return [path for path, _, _ in self.calls]


class VerifyOptions(TypedDict, total=False):
    token: str | None
    former_names: Mapping[str, str] | None
    publisher: verifier.PublishedRelease | None


class GitHub(Repository):
    def __init__(self, name: str = "example/tools", *, offset: int = 0) -> None:
        super().__init__(name, 100 + offset)
        self.release(TAG, 200 + offset, "2026-01-02T00:00:00Z")
        self.upload(300 + offset, "rusty-smithy.json", RAW)
        self.upload(301 + offset, "traits.smithy", b"example model\n")
        self.upload(302 + offset, "report-linux", b"example executable\n")
        self.upload(303 + offset, "report-arm", b"example arm executable\n")
        self.upload(304 + offset, "extras.zip", b"unused")

    def manifest(self, manifest: Mapping[str, object]) -> None:
        metadata = self.assets.pop(0)
        self.upload(metadata["id"], "rusty-smithy.json", json.dumps(manifest).encode())

    def tagged(self) -> JsonObject:
        entry: JsonObject = {
            "type": "blob",
            "mode": "100644",
            "path": "rusty-smithy.json",
            "sha": BLOB,
            "size": len(RAW),
        }
        self.routes.update(
            {
                "/git/commits/" + COMMIT: {"sha": COMMIT, "tree": {"sha": TREE}},
                "/git/trees/" + TREE: {"sha": TREE, "truncated": False, "tree": [entry]},
                "/git/blobs/" + BLOB: RAW,
            }
        )
        return entry

    def verify(self, packages: Packages | None = None, **kwargs: Unpack[VerifyOptions]) -> Package:
        return verifier.verify_release(REQUEST, packages or {}, transport=self, **kwargs)


class ReleaseTests(unittest.TestCase):
    def test_combined_reproducible_and_shared_executable_once(self) -> None:
        api = GitHub()
        self.assertEqual(api.verify(), PACKAGE)
        self.assertEqual(api.paths().count("/releases/assets/302"), 1)
        self.assertNotIn("/releases/assets/304", api.paths())
        api.assets.reverse()
        prior = deepcopy(PACKAGE)
        prior["releases"][0]["tag"] = "older"
        prior["releases"][0]["manifest"]["version"] = "1.2.2"
        prior["releases"][0]["releaseId"] = 199
        self.assertEqual(api.verify({"example/tools": prior}), PACKAGE)
        self.assertEqual(prior["releases"][0]["tag"], "older")
        self.assertEqual(api.verify({"example/tools": PACKAGE}), PACKAGE)

    def test_model_only_and_multiple_binaries(self) -> None:
        for omit, expected in (("plugins", [301]), ("models", [302, 303])):
            with self.subTest(omit=omit):
                api = GitHub()
                manifest: JsonObject = json.loads(RAW)
                del manifest[omit]
                api.manifest(manifest)
                release = api.verify()["releases"][0]
                self.assertEqual(release["manifest"], manifest)
                self.assertEqual([a["assetId"] for a in release["assets"]], expected)

    def test_canonical_case_and_encoded_exact_tag(self) -> None:
        api = GitHub()
        canonical = ROOT.replace("example/tools", "Example/Tools")
        api.document("")["full_name"] = "Example/Tools"
        api.document(RELEASE).update(tag_name="R+1", url=canonical + "/releases/200")
        api.document(REF)["ref"] = "refs/tags/R+1"
        for asset in api.assets:
            asset["url"] = asset["url"].replace(ROOT, canonical)
        api.routes["/releases/tags/R%2B1"] = api.routes.pop(RELEASE)
        api.routes["/git/ref/tags/R%2B1"] = api.routes.pop(REF)

        def get(url: str, *, headers: dict[str, str], timeout: int) -> Reply:
            return api(url.replace(canonical, ROOT), headers=headers, timeout=timeout)

        result = verifier.verify_release(REQUEST | {"tag": "R+1"}, {}, transport=get)
        self.assertEqual(result["repository"], "Example/Tools")
        self.assertEqual(result["releases"][0]["tag"], "R+1")
        self.assertEqual(result["releases"][0]["metadata"].get("url"), canonical + META)

    def test_annotated_tag_fallback_pins_regular_blob(self) -> None:
        api = GitHub()
        api.assets.pop(0)
        api.tagged()
        tip = "d" * 40
        api.routes["/git/tags/" + tip] = {"sha": tip, "object": api.document(REF)["object"]}
        api.document(REF)["object"] = {"sha": tip, "type": "tag"}
        release = api.verify()["releases"][0]
        self.assertEqual(
            release["metadata"],
            {
                "commit": COMMIT,
                "size": len(RAW),
                "sha256": sha256(RAW).hexdigest(),
            },
        )
        contracts.verify_metadata(release, uploaded=None, tagged=RAW)
        self.assertNotIn(META, api.paths())

    def test_same_size_tagged_metadata_substitution_stops_before_payloads(self) -> None:
        api = GitHub()
        api.assets.pop(0)
        api.tagged()
        substituted = RAW.replace(b"1.2.3", b"1.2.4", 1)
        self.assertNotEqual(substituted, RAW)
        self.assertEqual(len(substituted), len(RAW))
        api.routes["/git/blobs/" + BLOB] = substituted
        with self.assertRaisesRegex(ValueError, "Git blob ID mismatch"):
            api.verify()
        self.assertFalse(any(path.startswith("/releases/assets/") for path in api.paths()))

    def test_missing_or_symlinked_tagged_metadata(self) -> None:
        for change in ({"mode": "120000"}, {"path": "other.json"}, {"size": 0}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                api = GitHub()
                api.assets.pop(0)
                api.tagged().update(change)
                api.verify()

    def test_invalid_override_never_falls_back(self) -> None:
        for value in (lambda: Response(status=404), b"!" * len(RAW), b"", b"\xff" * len(RAW)):
            with self.subTest(value=value):
                api = GitHub()
                api.tagged()
                api.routes[META] = value
                api.assets[0]["digest"] = None
                with self.assertRaises(ValueError):
                    api.verify()
                self.assertNotIn("/git/commits/" + COMMIT, api.paths())

    def test_metadata_on_second_page_and_inconsistent_listing(self) -> None:
        api = GitHub()
        metadata = api.assets.pop(0)
        for i in range(400, 496):
            api.upload(i, str(i), b"unused")
        api.routes[PAGE + "2"] = [metadata]
        self.assertEqual(api.verify(), PACKAGE)
        api.document(RELEASE)["assets"] = [metadata]
        api.routes[PAGE + "2"] = []
        with self.assertRaisesRegex(ValueError, "inventory"):
            api.verify()

    def test_short_page_with_next_never_allows_tag_fallback(self) -> None:
        api = GitHub()
        api.tagged()
        api.manifest({"invalid": True})
        api.routes[PAGE + "2"] = [api.assets.pop()]
        for i in range(400, 495):
            api.upload(i, str(i), b"unused")
        self.assertEqual(len(api.assets), 99)
        body = json.dumps(api.assets).encode()
        for headers in (
            (f'Link: <{ROOT}{PAGE}2>; rel="next"',),
            ('Link: <first>; rel="first", <https://example.org/>; rel=next',),
            ('Link: <other>; rel="next"', 'Link: <first>; rel="first"'),
            ('Link: <first>; rel="first"', 'lInK: <other>; ReL = "NeXt"'),
        ):
            with self.subTest(headers=headers):
                api.routes[PAGE + "1"] = partial(http_response, body, *headers)
                with self.assertRaisesRegex(ValueError, "incomplete GitHub asset list"):
                    api.verify(token="token")
                self.assertNotIn("/git/commits/" + COMMIT, api.paths())
                self.assertNotIn(PAGE + "2", api.paths())

    def test_short_final_page_with_back_links_and_recheck(self) -> None:
        api = GitHub()
        metadata = api.assets.pop(0)
        for i in range(400, 496):
            api.upload(i, str(i), b"unused")
        body = json.dumps([metadata]).encode()
        back = f'Link: <{ROOT}{PAGE}1>; rel="prev", <{ROOT}{PAGE}1>; rel="first"'
        api.routes[PAGE + "2"] = lambda: http_response(body, back)
        self.assertEqual(api.verify(), PACKAGE)
        pages = iter(((back,), (back, f'Link: <{ROOT}{PAGE}3>; rel="next"')))
        api.routes[PAGE + "2"] = lambda: http_response(body, *next(pages))
        with self.assertRaisesRegex(ValueError, "incomplete GitHub asset list"):
            api.verify()

    def test_asset_limit_requires_complete_empty_eleventh_page(self) -> None:
        api = GitHub()
        api.document(RELEASE)["assets"] = []
        for i in range(400, 1396):
            api.upload(i, str(i), b"unused")
        for page in range(1, 11):
            api.routes[PAGE + str(page)] = api.assets[(page - 1) * 100 : page * 100]
        api.routes[PAGE + "11"] = []
        self.assertEqual(api.verify(), PACKAGE)
        api.routes[PAGE + "11"] = api.assets[1000:]
        with self.assertRaisesRegex(ValueError, "excessive GitHub asset list"):
            api.verify()
        api.routes[PAGE + "11"] = lambda: Response(b"[]", Link=f'<{ROOT}{PAGE}12>; rel="next"')
        with self.assertRaisesRegex(ValueError, "incomplete GitHub asset list"):
            api.verify()
        self.assertNotIn(PAGE + "12", api.paths())

    def test_duplicate_id_or_name_across_pages(self) -> None:
        api = GitHub()
        api.document(RELEASE)["assets"] = []
        for i in range(400, 495):
            api.upload(i, str(i), b"unused")
        api.routes[PAGE + "2"] = []
        self.assertEqual(api.verify(), PACKAGE)
        for change in ({"name": "other.json"}, {"id": 600, "url": ROOT + "/releases/assets/600"}):
            with self.subTest(change=change):
                api.routes[PAGE + "2"] = [api.assets[0] | change]
                with self.assertRaisesRegex(ValueError, "duplicate"):
                    api.verify()

    def test_invalid_embedded_metadata_before_and_during_download(self) -> None:
        changes: tuple[tuple[Callable[[list[JsonObject]], None], str], ...] = (
            (lambda rows: rows.append(rows[0].copy()), "duplicate"),
            (lambda rows: rows[0].update(url=ROOT + MODEL), "unexpected release asset URL"),
        )
        for change, error in changes:
            for during_download in (False, True):
                with self.subTest(error=error, during_download=during_download):
                    api = GitHub()
                    embedded = deepcopy(api.assets)
                    api.document(RELEASE)["assets"] = embedded
                    if during_download:
                        data = api.payload(MODEL)

                        def download(
                            change: Callable[[list[JsonObject]], None] = change,
                            rows: list[JsonObject] = embedded,
                            data: bytes = data,
                        ) -> Response:
                            change(rows)
                            return Response(data)

                        api.routes[MODEL] = download
                    else:
                        change(embedded)
                    with self.assertRaisesRegex(ValueError, error):
                        api.verify()
                    self.assertEqual(api.paths().count(RELEASE), 2 if during_download else 1)
                    self.assertEqual(META in api.paths(), during_download)

    def test_embedded_assets_must_be_a_list(self) -> None:
        invalid: JsonObject | str | None
        for invalid in ({}, "", None):
            with self.subTest(invalid=invalid):
                api = GitHub()
                api.document(RELEASE)["assets"] = invalid
                with self.assertRaises(ValueError):
                    api.verify()
                self.assertNotIn(META, api.paths())

    def test_conflicting_embedded_asset_evidence(self) -> None:
        for change in ({"size": 15}, {"state": "new"}, {"digest": "sha256:" + "0" * 64}):
            with self.subTest(change=change):
                api = GitHub()
                embedded = deepcopy(api.assets)
                api.document(RELEASE)["assets"] = embedded
                embedded[1].update(change)
                with self.assertRaisesRegex(ValueError, "inventory"):
                    api.verify()
                self.assertNotIn(META, api.paths())

    def test_digest_from_either_endpoint_is_checked(self) -> None:
        for source in ("embedded", "paged"):
            with self.subTest(source=source):
                api = GitHub()
                embedded = deepcopy(api.assets)
                api.document(RELEASE)["assets"] = embedded
                embedded[1]["download_count"] = 1
                api.assets[1]["download_count"] = 2
                if source == "embedded":
                    api.assets[1]["digest"] = None
                    supplied = embedded[1]
                else:
                    del embedded[1]["digest"]
                    supplied = api.assets[1]
                self.assertEqual(api.verify(), PACKAGE)
                supplied["digest"] = "sha256:" + "0" * 64
                with self.assertRaisesRegex(ValueError, "GitHub digest mismatch"):
                    api.verify()

    def test_identity_and_exact_published_tag(self) -> None:
        for route, change in (
            ("", {"private": True}),
            ("", {"full_name": "other/tools"}),
            ("", {"id": True}),
            (RELEASE, {"draft": True}),
            (RELEASE, {"published_at": None}),
            (RELEASE, {"tag_name": TAG.upper()}),
            (RELEASE, {"id": 201}),
            (REF, {"ref": "refs/heads/" + TAG}),
            (REF, {"object": {"type": "tree", "sha": TREE}}),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                api = GitHub()
                api.document(route).update(change)
                api.verify()
        for key, id in (("example/tools", 101), ("other/tools", 100)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "identity"):
                GitHub().verify({key: PACKAGE | {"repositoryId": id}})

    def test_recheck_after_download(self) -> None:
        for route, change in (
            ("", {"id": 101}),
            (REF, {"object": {"type": "commit", "sha": "e" * 40}}),
            (RELEASE, {"published_at": "2026-01-03T00:00:00Z"}),
            (PAGE + "1", {"size": 12}),
        ):
            with self.subTest(route=route), self.assertRaisesRegex(ValueError, "changed"):
                api = GitHub()
                data = api.payload(MODEL)

                target = api.assets[1] if route == PAGE + "1" else api.document(route)

                def replace(
                    target: JsonObject = target, change: JsonObject = change, data: bytes = data
                ) -> Response:
                    target.update(change)
                    return Response(data)

                api.routes[MODEL] = replace
                api.verify()

    def test_ambiguous_missing_or_mismatched_asset(self) -> None:
        for index, change in (
            (0, {"state": "new"}),
            (0, {"name": "RUSTY-SMITHY.JSON"}),
            (1, {"name": "Traits.smithy"}),
            (1, {"size": 13}),
            (1, {"size": 15}),
            (1, {"state": "open"}),
            (1, {"digest": "sha256:" + "0" * 64}),
            (1, {"url": "https://example.org"}),
            (2, {"name": "different"}),
            (4, {"name": "report-linux"}),
            (4, {"name": "Rusty-Smithy.json"}),
            (4, {"id": 300}),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                api = GitHub()
                api.assets[index].update(change)
                api.verify()
        api = GitHub()
        api.assets[1].pop("digest")
        api.routes[MODEL] = b"X" * 14
        with self.assertRaisesRegex(ValueError, "manifest SHA-256"):
            api.verify()

    def test_invalid_target_or_undeclared_request_override(self) -> None:
        class RequestWithTarget(Request):
            target: str

        api = GitHub()
        request: RequestWithTarget = {**REQUEST, "target": "win"}
        with self.assertRaises(ValueError):
            verifier.verify_release(request, {}, transport=api)
        self.assertFalse(api.calls)
        manifest: JsonObject = json.loads(RAW)
        manifest["plugins"][0].pop("targets")
        api.manifest(manifest)
        with self.assertRaises(ValueError):
            api.verify()

    def test_explicit_dependency_must_exist_and_be_available(self) -> None:
        api = GitHub()
        dep: Coordinate = {"repository": "Example/Models", "tag": "V1"}
        api.manifest(json.loads(RAW) | {"dependencies": [dep]})
        key = "example/models"
        base: Package = {**PACKAGE, "repositoryId": 42, "repository": key}

        def dependency(tag: str, status: Status) -> Packages:
            # The dependency check reads only these two release fields.
            release = cast(Release, {"tag": tag, "status": status})
            return {key: {**base, "releases": [release]}}

        with self.assertRaisesRegex(ValueError, "unavailable"):
            api.verify()
        unavailable: tuple[tuple[str, Status], ...] = (("v1", "active"), ("V1", "withdrawn"))
        for tag, status in unavailable:
            with self.subTest(tag=tag), self.assertRaisesRegex(ValueError, "unavailable"):
                api.verify(dependency(tag, status))
        self.assertNotIn(MODEL, api.paths())
        available: tuple[Status, ...] = ("active", "deprecated")
        for status in available:
            api.verify(dependency("V1", status))
        api = GitHub()
        api.manifest(json.loads(RAW) | {"dependencies": [dep | {"repository": "Example/TOOLS"}]})
        with self.assertRaisesRegex(ValueError, "self-dependency"):
            api.verify()


class TransportTests(unittest.TestCase):
    def test_ambiguous_http_framing_stops_before_read(self) -> None:
        for headers in (
            ("Content-Length: 14", "content-length: 15"),
            ("content-length: 15", "Content-Length: 14"),
            ("Content-Length: 14", "Content-Length: 14"),
            ("Content-Length: 14, 14",),
            ("transfer-encoding: chunked", "Content-Length: 14"),
            ("Transfer-Encoding: gzip",),
            ("Transfer-Encoding: chunked", "transfer-encoding: gzip"),
            ("Content-Encoding: identity", "content-encoding: gzip"),
        ):
            with self.subTest(headers=headers):
                api = GitHub()
                response = http_response(api.payload(MODEL) + b"!", *headers)

                def reply(response: HTTPResponse = response) -> HTTPResponse:
                    return response

                api.routes[MODEL] = reply
                with (
                    patch.object(response, "read", wraps=response.read) as read,
                    self.assertRaises(ValueError),
                ):
                    api.verify()
                read.assert_not_called()
                self.assertEqual(api.paths().count(MODEL), 1)

    def test_chunked_http_download(self) -> None:
        api = GitHub()
        data = api.payload(MODEL)
        body = f"{len(data):x}\r\n".encode() + data + b"\r\n0\r\n\r\n"
        api.routes[MODEL] = lambda: http_response(
            body, "Transfer-Encoding: Chunked", "Content-Encoding: Identity"
        )
        self.assertEqual(api.verify(), PACKAGE)

    def test_mapping_headers_reject_ambiguous_or_unexpected_framing(self) -> None:
        for headers in (
            {"Content-Length": "14", "content-length": "15"},
            {"content-length": None},
            {"content-length": "14", "transfer-encoding": "chunked"},
            {"transfer-encoding": "gzip, chunked"},
            {"content-encoding": "gzip"},
        ):
            with self.subTest(headers=headers):
                api = GitHub()
                api.routes[MODEL] = partial(Response, api.payload(MODEL), status=200, **headers)
                with self.assertRaises(ValueError):
                    api.verify()

    def test_real_adapter_streams_and_strips_credentials_on_redirect(self) -> None:
        api = GitHub()
        data = api.payload(MODEL)
        api.routes[MODEL] = lambda: Response(status=302, Location=CDN)
        api.routes[CDN] = data
        responses: list[Reply] = []

        class Connection:
            def __init__(self, host: str, timeout: int) -> None:
                self.host, self.timeout = host, timeout

            def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
                assert method == "GET"
                self.response = api(
                    "https://" + self.host + path, headers=headers, timeout=self.timeout
                )
                responses.append(self.response)

            def getresponse(self) -> Reply:
                return self.response

            def close(self) -> None:
                pass

        with patch.object(verifier, "HTTPSConnection", Connection):
            self.assertEqual(verifier.verify_release(REQUEST, {}, token="token"), PACKAGE)
        self.assertTrue(all(r.closed for r in responses))
        self.assertIn(CDN, api.paths())
        for path, headers, timeout in api.calls:
            self.assertEqual(timeout, 15)
            if path == CDN:
                self.assertNotIn("Authorization", headers)
            else:
                self.assertEqual(headers["Authorization"], "Bearer token")

    def test_reject_untrusted_redirects_and_loops(self) -> None:
        for url in (
            CDN.replace("https", "http"),
            "https://example.org",
            CDN + "/loop",
            "https://user@objects.githubusercontent.com/file",
            ROOT,
            "/relative",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                api = GitHub()
                api.routes[META] = partial(Response, status=302, Location=url)
                if url.endswith("/loop"):
                    api.routes[url] = api.routes[META]
                api.verify(token="token")

    def test_lowercase_location_redirect_strips_credentials(self) -> None:
        api = GitHub()
        api.routes[CDN] = api.routes[MODEL]
        api.routes[MODEL] = lambda: Response(status=302, location=CDN)
        self.assertEqual(api.verify(token="token"), PACKAGE)
        self.assertEqual(api.paths().count(CDN), 1)
        for path, headers, _ in api.calls:
            if path == CDN:
                self.assertNotIn("Authorization", headers)

    def test_ambiguous_location_stops_before_redirect(self) -> None:
        for redirect in (
            lambda: http_response(b"", f"Location: {CDN}", f"Location: {CDN}", status=302),
            lambda: Response(status=302, Location=CDN, location=CDN + "2"),
            lambda: Response(status=302, Location=f"{CDN},{CDN}"),
            lambda: Response(status=302, Location=f"{CDN}\r\n {CDN}"),
        ):
            with self.subTest(redirect=redirect):
                api = GitHub()
                api.routes[MODEL] = redirect
                with self.assertRaises(ValueError):
                    api.verify(token="token")
                self.assertEqual(api.paths()[-1], MODEL)

    @patch("registry_tools.release_verifier.time.sleep")
    def test_lowercase_retry_after_stops_before_retry(self, sleep: Mock) -> None:
        api = GitHub()
        responses = [
            Response(api.payload(MODEL)),
            Response(b"", status=503, **{"retry-after": "60"}),
        ]
        api.routes[MODEL] = responses.pop
        with self.assertRaisesRegex(ValueError, "503"):
            api.verify()
        self.assertEqual(api.paths().count(MODEL), 1)
        sleep.assert_not_called()

    @patch("registry_tools.release_verifier.time.sleep")
    def test_retry_after_stops_before_redirect(self, sleep: Mock) -> None:
        api = GitHub()
        api.routes[CDN] = api.routes[MODEL]
        api.routes[MODEL] = lambda: Response(b"", status=302, Location=CDN, **{"Retry-After": "60"})
        with self.assertRaisesRegex(ValueError, "302"):
            api.verify()
        self.assertNotIn(CDN, api.paths())
        self.assertEqual(api.paths().count(MODEL), 1)
        sleep.assert_not_called()

    @patch("registry_tools.release_verifier.time.sleep")
    def test_premature_http_eof_restarts_from_first_byte(self, sleep: Mock) -> None:
        api = GitHub()
        data = api.payload(MODEL)

        bodies = iter((data[:7], data))
        api.routes[MODEL] = lambda: http_response(next(bodies), "Content-Length: 14")
        self.assertEqual(api.verify(), PACKAGE)
        self.assertEqual(api.paths().count(MODEL), 2)
        sleep.assert_called_once_with(1)

        api = GitHub()
        api.routes[MODEL] = lambda: http_response(data[:7], "Content-Length: 14")
        with self.assertRaisesRegex(ValueError, "IncompleteRead after three attempts"):
            api.verify()
        self.assertEqual(api.paths().count(MODEL), 3)

    @patch("registry_tools.release_verifier.time.sleep")
    def test_transient_failures_restart_from_first_byte(self, sleep: Mock) -> None:
        api = GitHub()
        data = api.payload(MODEL)

        class Interrupted(Response):
            read_limit = 2

            def read(self, n: int | None = -1) -> bytes:
                if self.tell():
                    raise TimeoutError("secret")
                return super().read(n)

        responses = [Response(data), Interrupted(data), Response(status=503)]
        api.routes[MODEL] = responses.pop
        self.assertEqual(api.verify(), PACKAGE)
        self.assertEqual(api.paths().count(MODEL), 3)
        self.assertEqual(sleep.call_count, 2)

    @patch("registry_tools.release_verifier.time.sleep")
    def test_timeout_exhaustion_and_rate_limit(self, sleep: Mock) -> None:
        api = GitHub()

        def timeout() -> Never:
            raise TimeoutError(CDN)

        api.routes[META] = timeout
        with self.assertRaisesRegex(ValueError, "TimeoutError") as raised:
            api.verify()
        self.assertNotIn("secret", str(raised.exception))
        self.assertEqual(api.paths().count(META), 3)
        api.routes[META] = lambda: Response(status=429)
        with self.assertRaisesRegex(ValueError, "429"):
            api.verify()
        self.assertEqual(api.paths().count(META), 4)

    @patch("registry_tools.release_verifier.time.sleep")
    def test_stream_limits_and_truncation(self, sleep: Mock) -> None:
        for key, maximum in (("MAX_TOTAL", 34), ("MAX_ASSET", 18), ("MAX_METADATA", 100)):
            with (
                self.subTest(key=key),
                patch.object(verifier, key, maximum),
                self.assertRaises(ValueError),
            ):
                GitHub().verify()
        for headers in ({"Content-Length": "15"}, {"Content-Encoding": "gzip"}):
            with self.subTest(headers=headers), self.assertRaises(ValueError):
                api = GitHub()
                api.routes[MODEL] = partial(Response, api.payload(MODEL), status=200, **headers)
                api.verify()
        with (
            patch.object(verifier, "MAX_JSON", 20),
            self.assertRaisesRegex(ValueError, "size limit"),
        ):
            GitHub().verify()
        api = GitHub()
        api.routes[MODEL] = b"x" * 13
        with self.assertRaisesRegex(ValueError, "truncated"):
            api.verify()
        api.routes[MODEL] = lambda: Response(b"x" * 14, status=200, **{"Content-Length": "14"})
        with self.assertRaisesRegex(ValueError, "GitHub digest mismatch"):
            api.verify()
        sleep.assert_not_called()
