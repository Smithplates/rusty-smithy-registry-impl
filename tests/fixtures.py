"""Example packages for offline registry tests."""

import json
from hashlib import sha256

from registry_tools import ROOT
from registry_tools.contracts import uploads
from registry_tools.models import Package, Release

EXAMPLES = ROOT / "examples"
EXAMPLE = (EXAMPLES / "package.json").read_bytes()


def rename(doc: Package, name: str) -> Package:
    doc["repository"] = name
    for release in doc["releases"]:
        for asset in uploads(release):
            asset["url"] = f"https://api.github.com/repos/{name}/releases/assets/{asset['assetId']}"
    return doc


def package(name: str = "example/tools", *, offset: int = 0) -> Package:
    """Make a moved copy, or allocate fresh GitHub IDs for a different repository."""
    doc: Package = json.loads(EXAMPLE)
    doc["repositoryId"] += offset
    for release in doc["releases"]:
        release["releaseId"] += offset
        for asset in uploads(release):
            asset["assetId"] += offset
    return rename(doc, name)


def next_release() -> Release:
    release = package(offset=10)["releases"][0]
    release["tag"] = "tools-v1.2.4"
    release["manifest"]["version"] = "1.2.4"
    manifest = json.dumps(release["manifest"]).encode()
    release["metadata"].update({"size": len(manifest), "sha256": sha256(manifest).hexdigest()})
    return release
