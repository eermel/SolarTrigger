#!/usr/bin/env python3
"""Install an operator-supplied Sony SDK ZIP into the root-managed SDK store.

The Sony licence must be accepted separately. A separately invoked unprivileged
download can retrieve the pinned ARM64 archive from the project mirror.
Installation itself is offline, with no vendor code execution and no changes
to an installed SolarTrigger release.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
from pathlib import Path, PurePosixPath
import platform
import posixpath
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import zipfile

SDK_ROOT = Path("/opt/solartrigger/sony-sdk/SimpleCli")
ARM_ARCHIVE = "CrSDK_v2.02.00_20260610a_Linux64ARMv8.zip"
ARM_MIRROR = f"https://maison.erwanermel.com/solartrigger/{ARM_ARCHIVE}"
# SHA-256 of the archive used for the successful Pi 3 ARM64 build.
# This is a reference digest, not a vendor signature.
ARM_SHA256 = "556a80b237af4010da85e1f6280e8f57286d3cdbec498388624b3e43f50904f5"
ARCH_MACHINES = {"aarch64": 183, "arm64": 183, "x86_64": 62, "amd64": 62}
SDK_DIRS = ("app/CRSDK", "external/crsdk")
MAX_ARCHIVE = 1024 * 1024 * 1024
MAX_SDK = 512 * 1024 * 1024


def _architecture() -> str:
    architecture = platform.machine().lower()
    if platform.system() != "Linux" or architecture not in ARCH_MACHINES or struct.calcsize("P") != 8:
        raise RuntimeError("Sony Wi-Fi requires a matching 64-bit Linux SDK (ARM64 or x86-64)")
    return architecture


def _expected_digest(archive: Path, sha256: str | None, architecture: str) -> str:
    if archive.name == ARM_ARCHIVE and architecture in {"aarch64", "arm64"}:
        if sha256 is not None and sha256.lower() != ARM_SHA256:
            raise RuntimeError("Checksum differs from the recorded ARM64 archive digest")
        return ARM_SHA256
    if not sha256 or not re.fullmatch(r"[a-fA-F0-9]{64}", sha256):
        raise RuntimeError("Provide the trusted archive's SHA-256 (64 hexadecimal digits)")
    return sha256.lower()


def download_arm64_archive(destination: Path) -> None:
    """Download only the pinned project ARM64 archive, without root privileges."""
    if _architecture() not in {"aarch64", "arm64"}:
        raise RuntimeError("The project mirror provides only the pinned ARM64 SDK")
    if destination.name != ARM_ARCHIVE:
        raise RuntimeError(f"Download destination must be named {ARM_ARCHIVE}")
    if destination.exists() or destination.is_symlink():
        raise RuntimeError(f"SDK archive already exists; refusing to overwrite: {destination}")

    # Stay on the specified mirror without credentials, redirects or user
    # wgetrc settings. The normal TLS validation is attempted first.
    with tempfile.TemporaryDirectory(prefix=".sony-download-", dir=destination.parent) as tmp:
        part = Path(tmp) / "sdk.zip.part"
        command = [
            "/usr/bin/wget", "--no-config", "--no-netrc", "--max-redirect=0",
            "--timeout=30", "--tries=3", "-O", str(part),
        ]
        result = subprocess.run([*command, ARM_MIRROR], timeout=1800, check=False)
        if result.returncode == 5:  # Wget SSL verification error.
            # The operator explicitly accepted this mirror and checksum.
            # Only this single, fixed download may bypass TLS authentication.
            print("Mirror TLS verification failed; retrying only the pinned archive with mandatory SHA-256 verification.", flush=True)
            subprocess.run([*command, "--no-check-certificate", ARM_MIRROR],
                           timeout=1800, check=True)
        else:
            result.check_returncode()

        if part.stat().st_size > MAX_ARCHIVE:
            raise RuntimeError("SDK archive exceeds size limit")
        with part.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != ARM_SHA256:
            raise RuntimeError("Downloaded Sony SDK archive SHA-256 mismatch; refusing installation")

        # Publish only verified bytes, atomically and without overwriting even
        # if another process created the destination during the download.
        os.link(part, destination)
    print(f"Sony SDK download SHA-256 verified: {destination}", flush=True)


def _snapshot(archive: Path, destination: Path, expected: str) -> None:
    # Validate exactly the bytes to be extracted, not a mutable source file.
    digest = hashlib.sha256()
    size = 0
    with os.fdopen(os.open(archive, os.O_RDONLY | os.O_NONBLOCK), "rb") as source, destination.open("xb") as target:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise RuntimeError("SDK archive must be a regular file")
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_ARCHIVE:
                raise RuntimeError("SDK archive exceeds size limit")
            digest.update(chunk)
            target.write(chunk)
    if digest.hexdigest() != expected:
        raise RuntimeError("Sony SDK archive SHA-256 mismatch; refusing installation")


def _member_name(info: zipfile.ZipInfo) -> str:
    name = info.filename.rstrip("/")
    parts = name.split("/")
    if not name or "\\" in name or ":" in name or any(part in {"", ".", ".."} for part in parts):
        raise RuntimeError(f"Unsafe ZIP member: {info.filename!r}")
    return name


def _selected(name: str) -> bool:
    return any(name == prefix or name.startswith(prefix + "/") for prefix in SDK_DIRS)


def _extract_sdk(archive: Path, work: Path, destination: Path) -> None:
    inner = work / "SimpleCli.zip"
    with zipfile.ZipFile(archive) as outer:
        entries = [info for info in outer.infolist() if _member_name(info) == "SimpleCli.zip"]
        if (len(entries) != 1 or entries[0].is_dir() or entries[0].file_size > MAX_ARCHIVE
                or stat.S_IFMT(entries[0].external_attr >> 16) not in {0, stat.S_IFREG}):
            raise RuntimeError("Expected exactly one SimpleCli.zip in the official Sony SDK ZIP")
        with outer.open(entries[0]) as source, inner.open("xb") as target:
            shutil.copyfileobj(source, target)
    destination.mkdir(mode=0o755)
    with zipfile.ZipFile(inner) as sdk:
        files: dict[str, zipfile.ZipInfo] = {}
        links: dict[str, str] = {}
        seen: set[str] = set()
        size = 0
        for info in sdk.infolist():
            name = _member_name(info)
            if not _selected(name):
                continue
            if name in seen:
                raise RuntimeError(f"Duplicate SDK ZIP member: {name}")
            seen.add(name)
            kind = stat.S_IFMT(info.external_attr >> 16)
            if info.is_dir():
                if kind not in {0, stat.S_IFDIR}:
                    raise RuntimeError(f"Invalid SDK directory: {name}")
                continue
            size += info.file_size
            if size > MAX_SDK:
                raise RuntimeError("Extracted SDK exceeds size limit")
            if kind == stat.S_IFLNK:
                # Vendor library links are materialized as regular files;
                # no archive-created symlink is ever followed by the OS.
                if info.file_size > 4096:
                    raise RuntimeError(f"Invalid SDK symlink: {name}")
                target = sdk.read(info).decode("utf-8")
                if not target or target.startswith("/") or "\\" in target or ":" in target:
                    raise RuntimeError(f"Unsafe SDK symlink: {name}")
                resolved = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
                if not _selected(resolved):
                    raise RuntimeError(f"SDK symlink escapes selected directories: {name}")
                links[name] = resolved
            elif kind in {0, stat.S_IFREG}:
                files[name] = info
            else:
                raise RuntimeError(f"Unsupported SDK ZIP member: {name}")

        def resolve(name: str) -> str:
            visited: set[str] = set()
            while name in links:
                if name in visited:
                    raise RuntimeError("Cyclic SDK symlink")
                visited.add(name)
                name = links[name]
            if name not in files:
                raise RuntimeError(f"SDK symlink target is not a regular file: {name}")
            return name

        resolved_files = {name: files[resolve(name)] for name in files.keys() | links.keys()}
        if sum(info.file_size for info in resolved_files.values()) > MAX_SDK:
            raise RuntimeError("Materialized SDK exceeds size limit")
        for name, info in sorted(resolved_files.items()):
            # Parent/child collisions fail, and no symlinks exist on disk.
            target = destination / PurePosixPath(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with sdk.open(info) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(0o644)


def _validate_layout(sdk: Path, architecture: str) -> None:
    for name in ("app/CRSDK/CameraRemote_SDK.h", "app/CRSDK/CrDeviceProperty.h",
                 "external/crsdk/libCr_Core.so"):
        if not (sdk / name).is_file():
            raise RuntimeError(f"Missing Sony SDK file: {name}")
    with (sdk / "external/crsdk/libCr_Core.so").open("rb") as library:
        header = library.read(20)
    if (len(header) != 20 or header[:6] != b"\x7fELF\x02\x01"
            or struct.unpack_from("<HH", header, 16) != (3, ARCH_MACHINES[architecture])):
        raise RuntimeError(f"Sony SDK library does not match the 64-bit host architecture: {architecture}")


def _trusted_directory(path: Path) -> None:
    metadata = path.lstat()
    if (metadata.st_uid != 0 or metadata.st_mode & 0o022
            or not stat.S_ISDIR(metadata.st_mode)):
        raise RuntimeError(f"Unsafe SDK directory (must be root-owned, no links or group/other writes): {path}")


def _create_store(parent: Path) -> None:
    for directory in (*reversed(parent.parents), parent):
        directory.mkdir(mode=0o755, exist_ok=True)
        _trusted_directory(directory)


def verify_existing(sdk: Path, architecture: str) -> None:
    for path in (*reversed(sdk.parents), sdk, *sdk.rglob("*")):
        metadata = path.lstat()
        if (metadata.st_uid != 0 or metadata.st_mode & 0o022
                or not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode))):
            raise RuntimeError(f"Unsafe preinstalled SDK path: {path}")
    _validate_layout(sdk, architecture)


def install_sdk(archive: Path, sha256: str | None, sdk: Path = SDK_ROOT) -> None:
    architecture = _architecture()
    expected = _expected_digest(archive, sha256, architecture)
    _create_store(sdk.parent)
    # Serialize installers using the trusted parent directory inode. Publish
    # only a complete validated SDK by atomic rename on the same filesystem.
    parent_fd = os.open(sdk.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        if sdk.exists() or sdk.is_symlink():
            raise RuntimeError(f"SDK already installed at {sdk}; refusing to replace it")
        with tempfile.TemporaryDirectory(prefix=".sdk-install-", dir=sdk.parent) as tmp:
            work = Path(tmp)
            local_archive = work / "archive.zip"
            _snapshot(archive, local_archive, expected)
            staged = work / "SimpleCli"
            _extract_sdk(local_archive, work, staged)
            _validate_layout(staged, architecture)
            # Normalize permissions even when invoked with a restrictive umask.
            for directory in (staged, *(p for p in staged.rglob("*") if p.is_dir())):
                directory.chmod(0o755)
            verify_existing(staged, architecture)
            staged.rename(sdk)
    finally:
        os.close(parent_fd)
    print(f"Sony SDK archive verified and installed at {sdk}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", nargs="?", type=Path)
    parser.add_argument("--sha256")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="verify the already-installed SDK")
    mode.add_argument("--download-arm64", action="store_true",
                      help="download the pinned ARM64 mirror archive as an ordinary user")
    args = parser.parse_args()
    if args.download_arm64:
        if os.geteuid() == 0:
            parser.error("download must run as an unprivileged user")
        if args.archive is None or args.sha256 is not None:
            parser.error("--download-arm64 requires the destination archive and uses a fixed checksum")
    elif os.geteuid() != 0:
        parser.error("SDK installation/check must run as root (sudo)")
    try:
        if args.download_arm64:
            download_arm64_archive(args.archive)
        elif args.check:
            if args.archive or args.sha256:
                parser.error("--check cannot be combined with archive or checksum")
            verify_existing(SDK_ROOT, _architecture())
            print(f"Existing Sony SDK verified at {SDK_ROOT}", flush=True)
        else:
            if args.archive is None:
                parser.error("provide the separately licensed Sony SDK archive")
            install_sdk(args.archive, args.sha256)
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Sony SDK preparation failed: {exc}\n")


if __name__ == "__main__":
    main()
