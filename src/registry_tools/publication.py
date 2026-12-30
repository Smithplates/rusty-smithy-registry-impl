"""Validate an approved main tip, then fast-forward an existing db branch."""

import os
import re
import shutil
import subprocess
import sys
from base64 import b64encode
from contextlib import chdir, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

REMOTE = "https://github.com/Jacoby6000/rusty-smithy-plugin-registry.git"
MAIN = "refs/heads/main"
DB = "refs/heads/db"


def git(repo, *args, **env):
    return subprocess.run(
        ["git", "-c", "http.followRedirects=false", *args],
        cwd=repo,
        env={
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            **env,
        },
        capture_output=True,
        check=True,
    ).stdout


@contextmanager
def delivery(remote, source):
    if not re.fullmatch("[0-9a-f]{40}", source):
        raise ValueError("expected a full commit ID")
    with TemporaryDirectory() as directory:
        repo = Path(directory)
        git(repo, "init", "--bare", "--template=")
        git(repo, "fetch", "--no-tags", remote, f"{MAIN}:{MAIN}", f"{DB}:{DB}")
        commits = git(repo, "rev-list", "--first-parent", MAIN).decode().splitlines()
        if commits[0] != source:
            raise ValueError("stale main tip")
        base = git(repo, "rev-parse", DB).decode().strip()
        if base not in commits:
            raise ValueError("db is outside main's first-parent history")
        yield repo, commits[commits.index(base) :: -1]


def check(remote, source, validate):
    from .registration import snapshot
    from .validation import validate_transition

    with delivery(remote, source) as (repo, commits):
        if len(commits) == 1:
            return None
        with TemporaryDirectory() as directory, chdir(repo):
            before = Path(directory) / commits[0]
            snapshot(commits[0], before)
            moved = set()
            for commit in commits[1:]:
                after = Path(directory) / commit
                snapshot(commit, after)
                if commit == source:
                    validate(before, after, earlier_moves=moved)
                else:
                    moved.update(validate_transition(before, after))
                shutil.rmtree(before)
                before = after
        return commits[0]


# Git checks the advertised old ID under the server's ref lock. Also require
# that advertisement to equal our validated base, even for a fast-forward race.
PRE_PUSH = """#!/bin/sh
set -eu
read -r local_ref new dest old
test "$new $dest $old" = "$SOURCE refs/heads/db $BASE"
tip=$(git ls-remote --refs "$2" refs/heads/main)
test "$tip" = "$SOURCE\trefs/heads/main"
"""


def push(remote, source, base, *, token=None):
    with delivery(remote, source) as (repo, commits):
        if len(commits) == 1 or commits[0] != base:
            raise ValueError("db changed since validation")
        hook = repo / "hooks/pre-push"
        hook.parent.mkdir()
        hook.write_text(PRE_PUSH)
        hook.chmod(0o700)
        if not os.access(hook, os.X_OK):
            raise ValueError("pre-push hook requires an executable temporary directory")
        auth = {}
        if token:
            credentials = b64encode(f"x-access-token:{token}".encode()).decode()
            auth = {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credentials}",
            }
        git(repo, "push", remote, f"{source}:{DB}", SOURCE=source, BASE=base, **auth)


def main():
    source = os.environ["GITHUB_SHA"]
    if sys.argv[1:] == ["check"]:
        from functools import partial

        from .validation import validate_candidate

        validate = partial(validate_candidate, token=os.environ.get("REGISTRY_READ_TOKEN"))
        base = check(REMOTE, source, validate)
        if base:
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                print(f"base={base}", file=output)
    elif sys.argv[1:] == ["push"]:
        if os.environ["VALIDATED_ATTEMPT"] != os.environ["GITHUB_RUN_ATTEMPT"]:
            raise ValueError("rerun validation before publishing")
        token = os.environ["DB_WRITE_TOKEN"]
        if not token:
            raise ValueError("missing db credential")
        push(REMOTE, source, os.environ["VALIDATED_BASE"], token=token)
    else:
        raise ValueError("expected check or push")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Never interpret remote errors, paths or publisher text as workflow commands.
        sys.exit("Publication failed. Check branch tips, history, indexes and release evidence.")
