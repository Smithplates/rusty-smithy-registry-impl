"""Compare approved and proposed registry snapshots offline."""

from .contracts import uploads, validate


def check_snapshot_ids(packages):
    """Check IDs across validated packages and return repository names by ID."""
    names = {}
    releases = set()
    assets = set()
    for key, package in packages.items():
        repo_id = package["repositoryId"]
        if repo_id in names:
            raise ValueError(f"duplicate repository ID: {repo_id}")
        names[repo_id] = key
        for release in package["releases"]:
            release_id = release["releaseId"]
            if release_id in releases:
                raise ValueError(f"duplicate release ID: {release_id}")
            releases.add(release_id)
            for asset in uploads(release):
                asset_id = asset["assetId"]
                if asset_id in assets:
                    raise ValueError(f"duplicate asset ID: {asset_id}")
                assets.add(asset_id)
    return names


def check_snapshot(packages, history):
    aliases = {}
    if history is not None:
        validate("aliases", history)
        aliases = history["aliases"]
    for key, package in packages.items():
        validate("package", package)
        if key != package["repository"].lower():
            raise ValueError(f"wrong package key: {key}")
        if key in aliases:
            raise ValueError(f"reserved alias: {key}")
    names = check_snapshot_ids(packages)
    for alias, repo_id in aliases.items():
        if repo_id not in names:
            raise ValueError(f"unknown repository ID for alias: {alias}")
    return names, aliases


def immutable_evidence(release):
    # Package validation already binds each URL to the exact repository and asset ID.
    evidence = release.copy()
    evidence.pop("status")
    evidence.pop("advisory", None)
    evidence["metadata"] = release["metadata"].copy()
    evidence["metadata"].pop("url", None)
    evidence["assets"] = {
        asset["assetId"]: {k: v for k, v in asset.items() if k != "url"}
        for asset in release["assets"]
    }
    return evidence


def _check_releases(key, before, after):
    proposed = {r["tag"]: r for r in after["releases"]}
    for old in before["releases"]:
        tag = old["tag"]
        new = proposed.get(tag)
        if new is None:
            raise ValueError(f"removed release: {key}:{tag}")
        if immutable_evidence(old) != immutable_evidence(new):
            raise ValueError(f"changed release evidence: {key}:{tag}")
        if "advisory" in old and "advisory" not in new:
            raise ValueError(f"removed advisory: {key}:{tag}")
        if old["status"] != new["status"]:
            if old["status"] == "withdrawn":
                raise ValueError(f"cannot restore withdrawn release: {key}:{tag}")
            if new.get("advisory", "").strip() == old.get("advisory", "").strip():
                raise ValueError(f"status change requires a new advisory: {key}:{tag}")


def check_history(before, after, *, before_aliases=None, after_aliases=None):
    """Raise ValueError on unsafe changes. Supply both alias documents once moves begin."""
    previous, reserved = check_snapshot(before, before_aliases)
    current, proposed = check_snapshot(after, after_aliases)
    required = reserved.copy()
    for repo_id, key in previous.items():
        if key in after and after[key]["repositoryId"] != repo_id:
            raise ValueError(f"repository identity changed: {key}")
        if repo_id not in current:
            raise ValueError(f"removed repository: {key}")
        name = current[repo_id]
        if name != key:
            required[key] = repo_id
        _check_releases(key, before[key], after[name])
    if proposed != required:
        raise ValueError("aliases must preserve history and add exactly the former names")
