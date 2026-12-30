"""Standard-library v1 checks shared by staging and catalog validation."""

import re

DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", re.ASCII | re.IGNORECASE)
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,254}")


def repository_key(repository: str) -> str:
    if not _REPOSITORY.fullmatch(repository):
        raise ValueError("invalid repository")
    repository = repository.lower()
    owner, name = repository.split("/")
    if (
        owner.endswith("-")
        or "--" in owner
        or name in (".", "..")
        or name.endswith(".git")
        or DEVICE.fullmatch(owner)
        or DEVICE.fullmatch(name.split(".")[0])
    ):
        raise ValueError("invalid repository")
    return repository


def is_version_range(tag: str) -> bool:
    # Skip package prefixes. Wildcard text in prerelease or build metadata is literal.
    release, plus, metadata = tag.lower().partition("+")
    parts = release.split("-")
    for index, part in enumerate(parts):
        is_last = index == len(parts) - 1
        core = part.removeprefix("v")
        components = core.split(".")
        if is_last and plus and not metadata and all(n.isdigit() for n in components):
            return True
        major, *rest = components
        if rest:
            if major.isdigit():
                return "x" in rest or (is_last and bool(plus) and core.endswith("."))
            if major == "x" and all(n.isdigit() or n == "x" for n in rest):
                return True
        elif is_last and major == "x":
            return True
    return False


def is_exact_tag(tag: str) -> bool:
    return (
        _TAG.fullmatch(tag) is not None
        and tag.lower() != "latest"
        and ".." not in tag
        and not tag.endswith((".", ".lock"))
        and not is_version_range(tag)
    )


def check_coordinate(repository: str, tag: str) -> tuple[str, str]:
    key = repository_key(repository)
    if not is_exact_tag(tag):
        raise ValueError("expected an exact release tag")
    return key, tag
