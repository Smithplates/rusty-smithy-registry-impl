"""Validate two isolated registry snapshots with trusted tooling."""

from pathlib import Path

from . import contracts, indexes
from .history import check_history, check_snapshot, immutable_evidence
from .models import Aliases, Package, Packages, Release, Request
from .release_verifier import Transport, check_dependencies, https_get, verify_move, verify_release


def is_catalog_root(name: str) -> bool:
    canonical = name.casefold()
    if canonical not in ("registry", "plugin_db", "history"):
        return False
    if name != canonical:
        raise ValueError(f"expected {canonical}, found {name}")
    return True


def load_snapshot(root: Path) -> tuple[Packages, Aliases | None]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("expected a snapshot directory")
    names = {entry.name for entry in root.iterdir() if is_catalog_root(entry.name)}
    packages = indexes.update(root, check=True)
    aliases = None
    if "history" in names:
        for path in indexes.files(root / "history"):
            if path.relative_to(root).as_posix() != "history/aliases.json":
                raise ValueError("expected only history/aliases.json")
            aliases = contracts.parse("aliases", path.read_bytes())
    return packages, aliases


def former_names(packages: Packages, history: Aliases | None) -> dict[str, str]:
    if not history:
        return {}
    names, aliases = check_snapshot(packages, history)
    return {key: names[rid] for key, rid in aliases.items()}


def check_evidence(package: Package, release: Release, verified: Package) -> None:
    # Release notes are reviewer text. History still freezes them after approval.
    evidence = immutable_evidence(release)
    evidence.pop("releaseNotes", None)
    if (
        package["repository"] != verified["repository"]
        or package["repositoryId"] != verified["repositoryId"]
        or evidence != immutable_evidence(verified["releases"][0])
    ):
        raise ValueError(f"GitHub evidence differs: {package['repository']}:{release['tag']}")


def _transition(before: Path, after: Path) -> tuple[set[int], Packages, dict[str, str]]:
    old, reserved = load_snapshot(before)
    new, proposed = load_snapshot(after)
    check_history(old, new, before_aliases=reserved, after_aliases=proposed)

    previous = {p["repositoryId"]: p for p in old.values()}
    former = former_names(new, proposed)
    approved = {(rid, r["tag"]) for rid, p in previous.items() for r in p["releases"]}
    moved = set()
    for key, package in new.items():
        rid = package["repositoryId"]
        if rid in previous and previous[rid]["repository"] != package["repository"]:
            moved.add(rid)
        for release in package["releases"]:
            tag = release["tag"]
            existing = (rid, tag) in approved
            if release["status"] == "withdrawn":
                if not existing:
                    raise ValueError(f"cannot add a withdrawn release: {key}:{tag}")
                continue

            manifest = release["manifest"]
            if not existing:
                for dependency in manifest.get("dependencies", []):
                    dep, required = contracts.coordinate(dependency)
                    if dep not in new or (new[dep]["repositoryId"], required) not in approved:
                        raise ValueError(f"dependency must already be approved: {dep}:{required}")
            check_dependencies(manifest, new, former if existing else None)
    return moved, new, former


def validate_transition(before: Path, after: Path) -> set[int]:
    """Replay offline and return moved repository IDs for verification at the tip."""
    moved, _, _ = _transition(before, after)
    return moved


def validate_candidate(
    before: Path,
    after: Path,
    *,
    token: str | None = None,
    transport: Transport = https_get,
) -> None:
    """Check a transition and verify current identities and selectable releases."""
    moved, new, former = _transition(before, after)
    for key, package in new.items():
        repository = package["repository"]
        rid = package["repositoryId"]
        if rid in moved:
            try:
                verify_move(package, token=token, transport=transport)
            except ValueError as error:
                raise ValueError(f"{repository} (ID {rid}): {error}") from error
        for release in package["releases"]:
            if release["status"] == "withdrawn":
                continue
            tag = release["tag"]
            request: Request = {
                "schemaVersion": 1,
                "action": "add-release",
                "repository": key,
                "tag": tag,
            }
            try:
                verified = verify_release(
                    request,
                    new,
                    token=token,
                    transport=transport,
                    former_names=former,
                )
            except ValueError as error:
                raise ValueError(f"{repository}:{tag}: {error}") from error
            check_evidence(package, release, verified)
