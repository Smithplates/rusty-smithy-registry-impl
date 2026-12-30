"""Check the generator's two distribution archives without unpacking or running them."""

import io
import re
import tarfile
import tomllib
import zlib
from pathlib import Path, PurePosixPath

from .release_verifier import MAX_METADATA

MAX_BYTES = 32 * 1024**2
MAX_MEMBERS = 1024
SOURCE_TREES = ("generator/src/", "traits/src/", "generator/templates/", "generator/resources/")
SOURCE = {
    "LICENSE",
    "Cargo.toml",
    "Cargo.lock",
    "rust-toolchain.toml",
    "generator/Cargo.toml",
    "generator/build.rs",
    "generator/examples/embed.rs",
    "generator/src/lib.rs",
    "generator/src/main.rs",
    "traits/Cargo.toml",
    "traits/src/lib.rs",
}
BINARY = {"LICENSE", "licenses/rust/COPYRIGHT-library.html", "licenses/rust/MIT.txt"}


def _members(path: Path, root: str, executable: str | None) -> dict[str, bytes]:
    # Bound the entire tar, including extended headers, and verify the gzip trailer.
    with path.open("rb") as stream:
        compressed = stream.read(MAX_BYTES + 1)
    gzip = zlib.decompressobj(16 + zlib.MAX_WBITS)
    raw = gzip.decompress(compressed, MAX_BYTES)
    if len(compressed) > MAX_BYTES or not gzip.eof or gzip.unused_data:
        raise ValueError("invalid or oversized distribution gzip stream")

    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for member in archive:
            directory, _, name = member.name.partition("/")
            if (
                directory != root
                or len(name) > 512
                or not re.fullmatch(r"\w[\w.+-]*(?:/\w[\w.+-]*)*", name, re.ASCII)
                or name in files
                or len(files) >= MAX_MEMBERS
                or member.type != tarfile.REGTYPE
                or member.pax_headers.keys() - {"path"}
                or member.mode != (0o755 if name == executable else 0o644)
                or not 0 < member.size <= len(raw) - member.offset_data
            ):
                raise ValueError("invalid distribution archive member")
            files[name] = raw[member.offset_data : member.offset_data + member.size]
        # tarfile can stop at a damaged header or the first zero block.
        tail = raw[archive.offset :]
        if len(tail) < 2 * tarfile.BLOCKSIZE or len(tail) % tarfile.BLOCKSIZE or any(tail):
            raise ValueError("invalid distribution tar ending")
    for name in files:
        if any(str(parent) in files for parent in PurePosixPath(name).parents):
            raise ValueError("distribution file also used as a directory")
    return files


def check_archive(path: Path, base: str, suffix: str, uploads: dict[str, Path]) -> None:
    package, version = base.rsplit("-", 1)
    source = suffix == "src"
    models = "traits/models" if source else "models"
    copies = {
        f"{models}/{name}": file for name, file in uploads.items() if name.endswith(".smithy")
    }
    if not copies:
        raise ValueError("expected staged distribution models")
    cli = f"bin/{package}"
    try:
        files = _members(path, f"{base}-{suffix}", None if source else cli)
        required = SOURCE if source else BINARY
        allowed = SOURCE_TREES if source else ("licenses/",)
        if source:
            if not all(any(name.startswith(tree) for name in files) for tree in allowed):
                raise ValueError("incomplete distribution source tree")
            for crate, name in (("generator", package), ("traits", f"{package}-traits")):
                cargo = files[f"{crate}/Cargo.toml"]
                if len(cargo) > MAX_METADATA:
                    raise ValueError("oversized distribution crate manifest")
                info = tomllib.loads(cargo.decode())["package"]
                if (
                    not isinstance(info, dict)
                    or info.get("name") != name
                    or info.get("version") != version
                ):
                    raise ValueError("incorrect distribution crate name or version")
        else:
            copies[cli] = uploads[f"{package}-{suffix}"]
        if not required <= files.keys() or any(
            not name.startswith(allowed) for name in files.keys() - required - copies.keys()
        ):
            raise ValueError("unexpected or missing distribution files")
        for name, upload in copies.items():
            with upload.open("rb") as stream:
                if stream.read(len(files[name]) + 1) != files[name]:
                    raise ValueError("distribution member differs from staged upload")
    except (KeyError, OSError, OverflowError, RecursionError, tarfile.TarError, zlib.error) as e:
        raise ValueError("invalid or incomplete distribution archive") from e
