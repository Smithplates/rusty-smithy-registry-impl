"""Recover first approvals from the reviewed registry branch, without publisher access."""

import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

from . import indexes, validation
from .models import Packages
from .registration import git, snapshot


class Approval(TypedDict):
    registryCommit: str
    repository: str


@dataclass(frozen=True)
class History:
    revisions: dict[str, int]
    approvals: dict[str, Approval]
    packages: Packages

    def position(self, commit: str) -> int:
        if commit not in self.revisions:
            raise ValueError("commit is outside main's first-parent history")
        return self.revisions[commit]

    def metadata(self, commit: str) -> bytes:
        """Website provenance includes every release visible at the pin, even without guides."""
        end = self.position(commit)
        approvals = {
            key: row
            for key, row in self.approvals.items()
            if self.revisions[row["registryCommit"]] <= end
        }
        return indexes.encode({"registryCommit": commit, "approvals": approvals})


def replay(main: str) -> History:
    if not re.fullmatch("[0-9a-f]{40}", main):
        raise ValueError("expected full registry commit")
    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("need full registry history")
    commits = git("rev-list", "--first-parent", "--reverse", main).decode().splitlines()
    approvals: dict[str, Approval] = {}
    roots: list[bytes] = []
    packages: Packages = {}
    with TemporaryDirectory() as tmp:
        before = Path(tmp) / "empty"
        (before / "registry").mkdir(parents=True)
        indexes.update(before, check=False)
        for revision in commits:
            # Compare Git entries, including modes. Skip commits with identical catalog trees.
            entries = git("ls-tree", "-z", revision).split(b"\0")[:-1]
            trees = [
                entry
                for entry in entries
                if validation.is_catalog_root(
                    entry.split(b"\t", 1)[1].decode(errors="surrogateescape")
                )
            ]
            if trees == roots:
                continue
            after = Path(tmp) / revision
            snapshot(revision, after)
            validation.validate_transition(before, after)
            packages, _ = validation.load_snapshot(after)
            for package in packages.values():
                for release in package["releases"]:
                    approvals.setdefault(
                        str(release["releaseId"]),
                        {"registryCommit": revision, "repository": package["repository"]},
                    )
            shutil.rmtree(before)
            before, roots = after, trees
    if not roots:
        raise ValueError("missing registry snapshot")
    return History({rev: i for i, rev in enumerate(commits)}, approvals, packages)
