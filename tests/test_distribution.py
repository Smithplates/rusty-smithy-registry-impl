"""Check distribution archives against small, independent staged fixtures."""

import gzip
import io
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from registry_tools import distribution

BASE = "smithplates-0.1.0"
TARGET = "x86_64-unknown-linux-gnu"
CLI = b"\x7fELF\x00fixture"
MODELS = {"one.smithy": b"namespace one", "two.smithy": b"namespace two"}
SOURCE = {
    "LICENSE": b"MIT",
    "Cargo.toml": b'[workspace]\nmembers = ["generator", "traits"]',
    "Cargo.lock": b"version = 4",
    "rust-toolchain.toml": b'[toolchain]\nchannel = "stable"',
    "generator/Cargo.toml": b'[package]\nname = "smithplates"\nversion = "0.1.0"',
    "generator/build.rs": b"fn main() {}",
    "generator/examples/embed.rs": b"fn main() {}",
    "generator/src/lib.rs": b"pub struct Generator;",
    "generator/src/main.rs": b"fn main() {}",
    "generator/templates/" + "long" * 20 + ".askama": b"template",
    "generator/resources/java/base_config.json": b"{}",
    "traits/Cargo.toml": b'[package]\nname = "smithplates-traits"\nversion = "0.1.0"',
    "traits/src/lib.rs": b"pub struct Traits;",
    **{f"traits/models/{name}": data for name, data in MODELS.items()},
}
BINARY = {
    "LICENSE": b"MIT",
    "licenses/rust/COPYRIGHT-library.html": b"copyright",
    "licenses/rust/MIT.txt": b"MIT",
    "bin/smithplates": CLI,
    **{f"models/{name}": data for name, data in MODELS.items()},
}


def pack(
    suffix: str, files: dict[str, bytes], *, extra: tarfile.TarInfo | None = None, mode: int = 0o755
) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in sorted(files.items()):
            entry = tarfile.TarInfo(f"{BASE}-{suffix}/{name}")
            entry.mode = mode if name.startswith("bin/") else 0o644
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
        if extra:
            extra.size = 1
            archive.addfile(extra, io.BytesIO(b"x"))
    return buffer.getvalue()


class DistributionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.uploads = {}
        staged = MODELS | {f"smithplates-{TARGET}": CLI, "rusty-smithy.json": b"{}"}
        for name, data in staged.items():
            path = self.root / name
            path.write_bytes(data)
            self.uploads[name] = path

    def check(self, suffix: str, content: bytes) -> None:
        path = self.root / f"{BASE}-{suffix}.tar.gz"
        path.write_bytes(content)
        distribution.check_archive(path, BASE, suffix, self.uploads)

    def test_both_layouts_and_long_pax_paths(self) -> None:
        for suffix, files in (("src", SOURCE), (TARGET, BINARY)):
            self.check(suffix, pack(suffix, files))
        self.assertEqual(len(list(self.root.iterdir())), len(self.uploads) + 2)

    def test_missing_files_and_undeclared_models(self) -> None:
        for suffix, files, prefix in (("src", SOURCE, "traits/"), (TARGET, BINARY, "")):
            for name in files:
                changed = files.copy()
                del changed[name]
                with self.subTest(suffix=suffix, missing=name), self.assertRaises(ValueError):
                    self.check(suffix, pack(suffix, changed))
            with self.assertRaises(ValueError):
                self.check(suffix, pack(suffix, files | {prefix + "models/new.smithy": b"x"}))

    def test_same_size_changes_and_longer_uploads(self) -> None:
        for suffix, files, name in (
            ("src", SOURCE, "traits/models/one.smithy"),
            (TARGET, BINARY, "models/two.smithy"),
            (TARGET, BINARY, "bin/smithplates"),
        ):
            original = files[name]
            for changed in (b"!" + original[1:], original[:-1]):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "differs"):
                    self.check(suffix, pack(suffix, files | {name: changed}))

    def test_crate_versions_and_cli_permissions(self) -> None:
        for name in ("generator/Cargo.toml", "traits/Cargo.toml"):
            changed = SOURCE | {name: SOURCE[name].replace(b"0.1.0", b"0.1.1")}
            with self.assertRaisesRegex(ValueError, "version"):
                self.check("src", pack("src", changed))
        with self.assertRaises(ValueError):
            self.check(TARGET, pack(TARGET, BINARY, mode=0o644))

    def test_file_cannot_also_be_a_directory_in_either_order(self) -> None:
        for suffix, files, name in (
            ("src", SOURCE, "generator/src/nested"),
            (TARGET, BINARY, "licenses/rust"),
        ):
            with self.subTest(suffix=suffix):
                contents = files | {name + "/file": b"x"}
                with self.assertRaisesRegex(ValueError, "directory"):
                    self.check(suffix, pack(suffix, contents | {name: b"x"}))
                extra = tarfile.TarInfo(f"{BASE}-{suffix}/{name}")
                with self.assertRaisesRegex(ValueError, "directory"):
                    self.check(suffix, pack(suffix, contents, extra=extra))

    def test_wrong_root_duplicate_unsafe_paths_and_links(self) -> None:
        root = f"{BASE}-{TARGET}/"
        for name in (
            "wrong/licenses/new",
            root + "LICENSE",
            root + "licenses/../file",
            root + "licenses//file",
            root + r"licenses/a\b",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.check(TARGET, pack(TARGET, BINARY, extra=tarfile.TarInfo(name)))
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            link = tarfile.TarInfo(root + "licenses/new")
            link.type = kind
            link.linkname = root + "LICENSE"
            with self.assertRaises(ValueError):
                self.check(TARGET, pack(TARGET, BINARY, extra=link))

    def test_corruption_including_trailers(self) -> None:
        packed = pack(TARGET, BINARY)
        raw = gzip.decompress(packed)
        for name, data in {
            "plain tar": raw,
            "wrong format": gzip.compress(b"not a tar"),
            "missing trailer": packed[:-1],
            "bad CRC": packed[:-8] + bytes([packed[-8] ^ 1]) + packed[-7:],
            "second stream": packed + packed,
            "bad tar header": gzip.compress(b"!" + raw[1:]),
            "truncated tar": gzip.compress(raw[:-1]),
            "hidden data": gzip.compress(raw + raw),
        }.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.check(TARGET, data)

    def test_expansion_and_member_limits(self) -> None:
        packed = pack(TARGET, BINARY)
        limits = {"MAX_BYTES": len(gzip.decompress(packed)), "MAX_MEMBERS": len(BINARY)}
        for name, size in limits.items():
            with patch.object(distribution, name, size - 1), self.assertRaises(ValueError):
                self.check(TARGET, packed)
