import os
import subprocess
import sys
import unittest
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from registry_tools import indexes, publication
from registry_tools.validation import validate_candidate

from .fixtures import package
from .test_release_verifier import MODEL, GitHub


class LocalCatalog(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.remote = Path(directory.name)
        self.git("init", "--template=", "-b", "main")
        self.git("config", "user.name", "Registry test")
        self.git("config", "user.email", "registry@example.com")
        (self.remote / "registry").mkdir()
        (self.remote / "registry/.gitkeep").touch()
        self.base = self.commit()
        self.git("branch", "db", self.base)

    def git(self, *args):
        return publication.git(self.remote, *args).decode().strip()

    def commit(self, *, rebuild=True):
        if rebuild:
            indexes.update(self.remote, check=False)
        self.git("add", ".")
        self.git("commit", "--allow-empty", "-m", "Reviewed snapshot")
        return self.git("rev-parse", "HEAD")

    def record(self, doc):
        path = self.remote / f"registry/{doc['repository']}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(indexes.encode(doc))

    def assert_db(self, expected):
        self.assertEqual(self.git("rev-parse", "db"), expected)


class PublicationTests(LocalCatalog):
    def move(self, old, new, aliases):
        (self.remote / f"registry/{old}.json").unlink()
        self.record(package(new))
        path = self.remote / "history/aliases.json"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(indexes.encode({"schemaVersion": 1, "aliases": aliases}))
        return self.commit()

    def test_exact_blobs_full_commit_and_repeat(self):
        self.record(package())
        (self.remote / ".gitattributes").write_text("*.json export-ignore\n")
        (self.remote / "registry_tools").mkdir()
        (self.remote / "registry_tools/validation.py").write_text("raise AssertionError()\n")
        source = self.commit()
        path = "registry/example/tools.json"
        expected = (self.remote / path).read_bytes()
        (self.remote / path).write_text("uncommitted change")

        def inspect(before, after, *, earlier_moves):
            self.assertEqual(earlier_moves, set())
            self.assertFalse((before / path).exists())
            self.assertEqual((after / path).read_bytes(), expected)
            self.assertFalse((after / "registry_tools/validation.py").exists())
            indexes.update(after, check=True)

        base = publication.check(self.remote, source, inspect)
        self.assertEqual(base, self.base)
        self.assert_db(self.base)
        publication.push(self.remote, source, base)
        self.assert_db(source)
        self.assertEqual(self.git("show", "db:plugin_db/plugin_list_index.txt"), "example/tools")
        self.assertIsNone(publication.check(self.remote, source, self.fail))

    def test_missing_db_never_created_implicitly(self):
        self.git("branch", "-d", "db")
        source = self.commit()
        with self.assertRaises(subprocess.CalledProcessError):
            publication.check(self.remote, source, self.fail)
        with self.assertRaises(subprocess.CalledProcessError):
            publication.push(self.remote, source, self.base)
        self.assertEqual(self.git("branch", "--list", "db"), "")

    def test_reject_stale_and_non_sha_sources(self):
        source = self.commit()
        for stale in (self.base, source[:12], "main", "--all", source + "\n"):
            with self.subTest(stale=stale), self.assertRaises(ValueError):
                publication.check(self.remote, stale, self.fail)
        self.assert_db(self.base)

    def test_reject_db_edits_even_after_side_merge(self):
        self.git("switch", "db")
        (self.remote / "extra").touch()
        edit = self.commit()
        self.git("switch", "main")
        source = self.commit()
        with self.assertRaisesRegex(ValueError, "first-parent"):
            publication.check(self.remote, source, self.fail)
        self.git("merge", "--no-ff", "db", "-m", "Merge side history")
        with self.assertRaisesRegex(ValueError, "first-parent"):
            publication.check(self.remote, self.git("rev-parse", "main"), self.fail)
        self.assert_db(edit)

    def test_reverify_release_at_exact_tip_and_reject_deleted_index(self):
        self.record(package())
        self.commit()
        source = self.commit()
        api = GitHub()
        validate = partial(validate_candidate, transport=api)
        self.assertEqual(publication.check(self.remote, source, validate), self.base)
        self.assertIn(MODEL, api.paths())
        api.routes[MODEL] = b"other model!!\n"
        with self.assertRaises(ValueError):
            publication.check(self.remote, source, validate)
        (self.remote / "plugin_db/search-index.json").unlink()
        with self.assertRaisesRegex(ValueError, "stale plugin_db"):
            publication.check(self.remote, self.commit(rebuild=False), validate)
        self.assert_db(self.base)

    def test_cli_passes_only_validated_base_to_writer(self):
        source = self.commit()
        with TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            env = {"GITHUB_SHA": source, "GITHUB_OUTPUT": str(output)}
            with (
                patch.object(publication, "REMOTE", self.remote),
                patch.dict(os.environ, env),
                patch.object(sys, "argv", ["publication.py", "check"]),
            ):
                publication.main()
                self.assertEqual(output.read_text(), f"base={self.base}\n")
                self.assert_db(self.base)
                os.environ.update(
                    VALIDATED_BASE=self.base,
                    VALIDATED_ATTEMPT="1",
                    GITHUB_RUN_ATTEMPT="2",
                    DB_WRITE_TOKEN="test",
                )
                sys.argv[1] = "push"
                with self.assertRaisesRegex(ValueError, "rerun validation"):
                    publication.main()
                self.assert_db(self.base)
                os.environ["VALIDATED_ATTEMPT"] = "2"
                publication.main()
                self.assert_db(source)

    def test_reject_symlinks_before_reading_snapshot(self):
        (self.remote / "history").symlink_to(self.remote / "registry")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            publication.check(self.remote, self.commit(), self.fail)
        self.assert_db(self.base)

    def test_replay_rejects_release_first_registered_as_withdrawn(self):
        doc = package()
        doc["releases"][0].update(status="withdrawn", advisory="Missing upload.")
        self.record(doc)
        self.commit()
        source = self.commit()
        validate = Mock(wraps=partial(validate_candidate, transport=GitHub()))
        with self.assertRaisesRegex(ValueError, "cannot add a withdrawn"):
            publication.check(self.remote, source, validate)
        validate.assert_not_called()
        self.assert_db(self.base)

    def test_replay_catches_temporary_withdrawal(self):
        doc = package()
        self.record(doc)
        self.commit()
        release = doc["releases"][0]
        release.update(status="withdrawn", advisory="Missing upload.")
        self.record(doc)
        self.commit()
        release.update(status="active", advisory="Reinstated.")
        self.record(doc)
        self.commit()
        with self.assertRaisesRegex(ValueError, "cannot restore"):
            publication.check(self.remote, self.commit(), self.fail)
        self.assert_db(self.base)

    def test_withdrawal_after_skipped_add_does_not_need_lost_assets(self):
        doc = package()
        self.record(doc)
        self.commit()
        doc["releases"][0].update(status="withdrawn", advisory="Missing upload.")
        self.record(doc)
        source = self.commit()
        validate = partial(validate_candidate, transport=self.fail)
        self.assertEqual(publication.check(self.remote, source, validate), self.base)
        publication.push(self.remote, source, self.base)
        doc["releases"][0].update(status="active", advisory="Reinstated.")
        self.record(doc)
        with self.assertRaisesRegex(ValueError, "cannot restore"):
            publication.check(self.remote, self.commit(), validate)
        self.assert_db(source)

    def test_replay_retains_aliases_from_db_through_two_more_moves(self):
        self.record(package())
        self.commit()
        aliases = {"example/tools": 100}
        moved = self.move("example/tools", "next/tools", aliases)
        self.git("update-ref", publication.DB, moved, self.base)
        aliases["next/tools"] = 100
        self.move("next/tools", "third/tools", aliases)
        aliases["third/tools"] = 100
        self.move("third/tools", "fourth/tools", aliases)
        source = self.commit()
        inspect = Mock()
        self.assertEqual(publication.check(self.remote, source, inspect), moved)
        inspect.assert_called_once()
        validate = partial(validate_candidate, transport=GitHub())
        # The final transition must also retain each alias.
        (self.remote / "history/aliases.json").unlink()
        with self.assertRaisesRegex(ValueError, "aliases"):
            publication.check(self.remote, self.commit(), validate)
        self.assert_db(moved)
        with self.assertRaisesRegex(ValueError, "aliases"):
            publication.check(self.remote, self.commit(), self.fail)
        self.assert_db(moved)

    def test_recheck_final_identity_after_skipped_move_and_withdrawal(self):
        self.record(package("old/tools"))
        original = self.commit()
        self.git("update-ref", publication.DB, original, self.base)
        self.move("old/tools", "example/tools", {"old/tools": 100})
        doc = package()
        doc["releases"][0].update(status="withdrawn", advisory="Missing upload.")
        self.record(doc)
        source = self.commit()
        api = GitHub()
        by_id = "https://api.github.com/repositories/100"
        api.routes[by_id] = dict(api.routes[""], full_name="old/tools")
        validate = partial(validate_candidate, transport=api)
        with self.assertRaisesRegex(ValueError, "repository move"):
            publication.check(self.remote, source, validate)
        self.assert_db(original)
        api.routes[by_id] = api.routes[""]
        self.assertEqual(publication.check(self.remote, source, validate), original)
        self.assertNotIn(MODEL, api.paths())

    def test_both_tips_rechecked_after_validation(self):
        middle = self.commit()
        source = self.commit()
        base = publication.check(self.remote, source, Mock())
        self.git("update-ref", publication.DB, middle, base)
        with self.assertRaisesRegex(ValueError, "db changed"):
            publication.push(self.remote, source, base)
        self.commit()
        with self.assertRaisesRegex(ValueError, "stale"):
            publication.push(self.remote, source, base)
        self.assert_db(middle)

    def test_races_after_writer_fetch_even_if_still_fast_forward(self):
        middle = self.commit()
        source = self.commit()
        git = publication.git

        def race(repo, command, *args, **env):
            if command == "push":
                edit()
            return git(repo, command, *args, **env)

        for edit, expected in (
            (lambda: self.git("update-ref", publication.DB, middle, self.base), middle),
            (self.commit, middle),
        ):
            with self.subTest(edit=edit), patch.object(publication, "git", race):
                base = publication.check(self.remote, source, Mock())
                with self.assertRaises(subprocess.CalledProcessError):
                    publication.push(self.remote, source, base)
                self.assert_db(expected)
