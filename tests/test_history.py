import unittest
from copy import deepcopy
from typing import cast

from registry_tools.contracts import parse
from registry_tools.history import check_history
from registry_tools.models import Aliases, Tagged

from .fixtures import next_release, package

OLD = "example/tools"
NEW = "publisher/reports"
MOVE: Aliases = {"schemaVersion": 1, "aliases": {OLD: 100}}


class HistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.before = {OLD: package()}
        self.after = deepcopy(self.before)
        self.old = self.before[OLD]["releases"][0]
        self.new = self.after[OLD]["releases"][0]

    def test_add_package_version_and_reorder_like_index(self) -> None:
        check_history({}, self.before)
        self.after[OLD]["releases"].insert(0, next_release())
        self.new["assets"].reverse()
        self.after[NEW] = package(NEW, offset=20)
        original = deepcopy(self.after)
        check_history(self.before, self.after)
        check_history(self.after, self.after)
        self.assertEqual(self.after, original)

    def test_no_silent_removal_or_tag_change(self) -> None:
        with self.assertRaisesRegex(ValueError, "removed repository"):
            check_history(self.before, {})
        self.after[OLD]["releases"] = [next_release()]
        with self.assertRaisesRegex(ValueError, "removed release"):
            check_history(self.before, self.after)
        self.new["tag"] = self.new["tag"].upper()
        self.after[OLD]["releases"] = [self.new]
        with self.assertRaisesRegex(ValueError, "removed release"):
            check_history(self.before, self.after)

    def test_version_and_tag_cannot_be_registered_twice(self) -> None:
        for field in ("version", "tag"):
            extra = next_release()
            if field == "version":
                extra["manifest"]["version"] = self.new["manifest"]["version"]
            else:
                extra["tag"] = self.new["tag"]
            self.after[OLD]["releases"] = [self.new, extra]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "duplicate tag"):
                check_history(self.before, self.after)

    def test_immutable_even_with_a_status_change(self) -> None:
        for target, field, value in (
            ("release", "releaseId", 201),
            ("release", "publishedAt", "2026-02-01T00:00:00Z"),
            ("release", "releaseNotes", "Changed"),
            ("manifest", "version", "1.2.4"),
            ("manifest", "description", "Retouched"),
            ("metadata", "size", 5),
            ("metadata", "sha256", "0" * 64),
            ("asset", "size", 5),
        ):
            proposed = deepcopy(self.after)
            release = proposed[OLD]["releases"][0]
            release.update({"status": "withdrawn", "advisory": "Asset missing."})
            parts = {**release, "release": release, "asset": release["assets"][0]}
            part = cast(dict[str, object], parts[target])
            part[field] = value
            with (
                self.subTest(target=target, field=field),
                self.assertRaisesRegex(ValueError, "changed release evidence"),
            ):
                check_history(self.before, proposed)

    def test_matching_replacement_hash_is_still_an_overwrite(self) -> None:
        self.new["assets"][0]["sha256"] = "0" * 64
        self.new["manifest"]["models"][0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "changed release evidence"):
            check_history(self.before, self.after)

    def test_advisory_deprecation_withdrawal_and_correction(self) -> None:
        self.new["advisory"] = "Known limitation."
        check_history(self.before, self.after)
        warned = deepcopy(self.after)
        self.new.update({"status": "deprecated", "advisory": "Use 1.2.4."})
        check_history(warned, self.after)
        deprecated = deepcopy(self.after)
        self.new.update({"status": "active", "advisory": "Support restored."})
        check_history(deprecated, self.after)
        self.new.update({"status": "withdrawn", "advisory": "Asset removed."})
        check_history(deprecated, self.after)
        withdrawn = deepcopy(self.after)
        self.new["advisory"] = "Asset report-arm removed."
        check_history(withdrawn, self.after)
        with self.assertRaisesRegex(ValueError, "cannot restore"):
            check_history(withdrawn, deprecated)

    def test_no_erasure_or_recycling_an_old_warning_for_a_status_change(self) -> None:
        self.old["advisory"] = "Known limitation."
        with self.assertRaisesRegex(ValueError, "removed advisory"):
            check_history(self.before, self.after)
        self.new.update({"status": "withdrawn", "advisory": " Known limitation. "})
        with self.assertRaisesRegex(ValueError, "new advisory"):
            check_history(self.before, self.after)
        self.new["advisory"] = " "
        with self.assertRaises(ValueError):
            check_history(self.before, self.after)

    def test_move_and_repository_name_reuse(self) -> None:
        moved = {NEW: package(NEW)}
        with self.assertRaisesRegex(ValueError, "aliases"):
            check_history(self.before, moved)
        check_history(self.before, moved, after_aliases=MOVE)
        reused = {OLD: package(offset=10)}
        with self.assertRaisesRegex(ValueError, "identity changed"):
            check_history(self.before, reused)
        with self.assertRaisesRegex(ValueError, "reserved alias"):
            check_history(self.before, moved | reused, after_aliases=MOVE)
        with self.assertRaisesRegex(ValueError, "reserved alias"):
            check_history(moved, moved | reused, before_aliases=MOVE, after_aliases=MOVE)
        with self.assertRaisesRegex(ValueError, "preserve history"):
            check_history(moved, moved | reused, before_aliases=MOVE)

    def test_alias_history_is_exact_and_append_only_across_multiple_moves(self) -> None:
        moved = {NEW: package(NEW)}
        third = "other/tools"
        again = {third: package(third)}
        both: Aliases = {"schemaVersion": 1, "aliases": {OLD: 100, NEW: 100}}
        check_history(moved, again, before_aliases=MOVE, after_aliases=both)
        check_history(again, again, before_aliases=both, after_aliases=both)
        with self.assertRaisesRegex(ValueError, "preserve history"):
            check_history(moved, again, before_aliases=MOVE, after_aliases=MOVE)
        with self.assertRaisesRegex(ValueError, "preserve history"):
            check_history({}, again, after_aliases=both)
        again["elsewhere/tools"] = package("elsewhere/tools", offset=10)
        changed: Aliases = {"schemaVersion": 1, "aliases": {OLD: 110, NEW: 100}}
        with self.assertRaisesRegex(ValueError, "preserve history"):
            check_history(again, again, before_aliases=both, after_aliases=changed)

    def test_alias_validation(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            parse("aliases", b'{"schemaVersion":1,"aliases":{"x/y":100,"x/y":101}}')
        for name, repo_id in (("A/b", 100), ("a/..", 100), ("a/b", 101), ("a/b", 100.0)):
            # Pass the invalid float through to the runtime validator.
            aliases = cast(Aliases, {"schemaVersion": 1, "aliases": {name: repo_id}})
            with self.subTest(name=name, repo_id=repo_id), self.assertRaises(ValueError):
                check_history(
                    self.before, self.after, before_aliases=aliases, after_aliases=aliases
                )

    def test_rename_requires_exact_urls_and_preserves_upload_ids(self) -> None:
        for part in ("metadata", "asset"):
            for change in ("stale", "other", "replaced"):
                doc = package(NEW)
                release = doc["releases"][0]
                asset = release["metadata"] if part == "metadata" else release["assets"][0]
                assert "commit" not in asset
                if change == "replaced":
                    asset["assetId"] = 400
                    asset["url"] = f"https://api.github.com/repos/{NEW}/releases/assets/400"
                else:
                    asset["url"] = asset["url"].replace(NEW, OLD if change == "stale" else "a/b")
                with self.subTest(part=part, change=change), self.assertRaises(ValueError):
                    check_history(self.before, {NEW: doc}, after_aliases=MOVE)
        check_history(self.before, {OLD: package(OLD.upper())})

    def test_tag_fallback_provenance_survives_moves(self) -> None:
        doc = package(NEW)
        release = doc["releases"][0]
        proof = self.old["metadata"]
        tagged: Tagged = {"commit": "a" * 40, "size": proof["size"], "sha256": proof["sha256"]}
        release["metadata"] = tagged
        with self.assertRaisesRegex(ValueError, "changed release evidence"):
            check_history(self.before, {NEW: doc}, after_aliases=MOVE)
        self.old["metadata"] = tagged.copy()
        check_history(self.before, {NEW: doc}, after_aliases=MOVE)
        tagged["commit"] = "b" * 40
        with self.assertRaisesRegex(ValueError, "changed release evidence"):
            check_history(self.before, {NEW: doc}, after_aliases=MOVE)

    def test_catalog_collisions_and_wrong_keys(self) -> None:
        for key in (OLD.upper(), NEW):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "wrong package key"):
                check_history({}, {key: package()})
        for kind in ("repository", "release", "asset"):
            doc = package(NEW, offset=10)
            if kind == "repository":
                doc["repositoryId"] = 100
            elif kind == "release":
                doc["releases"][0]["releaseId"] = 200
            else:
                asset = doc["releases"][0]["assets"][0]
                asset["assetId"] = 300
                asset["url"] = f"https://api.github.com/repos/{NEW}/releases/assets/300"
            with (
                self.subTest(kind=kind),
                self.assertRaisesRegex(ValueError, f"duplicate {kind} ID"),
            ):
                check_history({}, self.before | {NEW: doc})
