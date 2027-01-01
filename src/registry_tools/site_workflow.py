"""Read-only collection and separately authorized website review jobs."""

import json
import os
import sys
from functools import partial
from hashlib import sha256
from pathlib import Path

from . import site_proposals, site_writer
from .approval_history import History, replay
from .registration import git
from .registration_workflow import current_base, diagnostic
from .site_proposals import REGISTRY, Proposal


def approvals(history: History, event_name: str, raw: bytes, main: str) -> tuple[set[str], str]:
    event = json.loads(raw)
    if event["repository"]["id"] != 1514154573 or event["repository"]["full_name"] != REGISTRY:
        raise ValueError("unexpected event repository")
    if event_name == "push" and event["ref"] == "refs/heads/main":
        if event["after"] != main or event.get("forced") or event.get("deleted"):
            raise ValueError("expected a normal push to current main")
        start = history.position(event["before"])
        return {sha for sha, pos in history.revisions.items() if pos > start}, ""
    if event_name == "workflow_dispatch" and event["ref"] in ("main", "refs/heads/main"):
        commit = event["inputs"]["approval"]
        history.position(commit)
        if not any(row["registryCommit"] == commit for row in history.approvals.values()):
            raise ValueError("select the main commit that first approved the release")
        guide = event["inputs"].get("guide", "")
        if not isinstance(guide, str):
            raise ValueError("expected a guide selector string")
        return {commit}, guide
    raise ValueError("expected push or dispatch on registry main")


def summarize(message: str) -> None:
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(message, file=summary, end="\n\n")


def open_reviews(history: History, proposals: list[Proposal], main: str) -> None:
    batch = site_writer.Batch(
        token=os.environ["SITE_TOKEN"],
        check_current=partial(current_base, main),
        check_catalog=partial(site_proposals.check_catalog, history),
    )
    for writer in batch.preflight(proposals):
        summarize(f"`{writer.directory}`: {writer.publish()}")


def main(mode: str) -> None:
    base = os.environ["TOOL_SHA"]
    if (
        os.environ["GITHUB_REPOSITORY"] != REGISTRY
        or git("rev-parse", "HEAD").decode().strip() != base
    ):
        raise ValueError("expected trusted registry checkout at the workflow commit")
    current_base(base)
    history = replay(base)
    commits, guide = approvals(
        history,
        os.environ["GITHUB_EVENT_NAME"],
        Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes(),
        base,
    )
    batch = site_proposals.select(history, commits)
    if guide:
        # An operator may select one sibling after a stopped batch. Use only
        # identities from the approval; the input never supplies a path.
        key, _, plugin = guide.partition("/")
        if key not in batch or plugin not in batch[key].release["docs"]["plugins"]:
            raise ValueError("expected an eligible release-ID/plugin at this approval")
        batch = {key: batch[key]}
    artifact = Path(os.environ["RUNNER_TEMP"]) / "guides/proposal.json"
    if mode == "collect":
        messages = ["No eligible plugin guides."]
        if batch:
            raw = site_proposals.collect(batch, os.environ["GH_TOKEN"])
            current_base(base)
            artifact.parent.mkdir()
            artifact.write_bytes(raw)
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                print("digest=" + sha256(raw).hexdigest(), file=output)
            messages = [
                f"Verified `{item.package['repository']}` release {key}. "
                f"Approval: `{item.approval['registryCommit']}`."
                for key, item in batch.items()
            ]
            if guide:
                messages.append(f"Only propose `{guide}`.")
        summarize("\n\n".join(messages))
    elif mode == "open":
        raw = artifact.read_bytes()
        if not batch or sha256(raw).hexdigest() != os.environ["DIGEST"]:
            raise ValueError("missing eligible releases or guide artifact digest mismatch")
        proposals = site_proposals.restore(batch, raw)
        if guide:
            proposals = [p for p in proposals if p.metadata["plugin"] == plugin]
        open_reviews(history, proposals, base)
    else:
        raise ValueError("expected collect or open")
    current_base(base)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as error:
        sys.exit(f"Guide proposal failed: {diagnostic(error)}")
