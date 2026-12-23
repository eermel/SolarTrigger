#!/usr/bin/env python3
"""Build a release-local Sony bridge from project sources and a local SDK.

Called by the Pi installer and the release updater before sealing/activation.
No network downloads, no mock fallback, no writes to the previous release.
The official SDK is an explicit, root-managed prerequisite, not ZIP payload.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

SDK_ROOT = Path("/opt/solartrigger/sony-sdk/SimpleCli")
SOURCE = Path("native/sony_sdk")
OUTPUT = SOURCE / "build-native"
BRIDGE = "sony-sdk-bridge"

# A fixed list prevents copying a checkout's CMake caches, SDK or binaries.
SOURCE_FILES = (
    "CMakeLists.txt",
    "src/bridge.cpp",
    "src/controller.cpp",
    "src/controller.hpp",
    "src/gen_properties.py",
    "src/lab.cpp",
    "src/lab.hpp",
    "src/main.cpp",
    "src/mock.cpp",
    "src/sony.cpp",
    "tests/test_lab.cpp",
)


def _trusted_sdk(sdk: Path) -> None:
    for path in (*reversed(sdk.parents), sdk, *sdk.rglob("*")):
        metadata = path.lstat()
        if (
            metadata.st_uid != 0
            or metadata.st_mode & 0o022
            or not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode))
        ):
            raise RuntimeError(f"Unsafe SDK path (must be root-owned, no links or group/other writes): {path}")
    if not (sdk / "app/CRSDK/CameraRemote_SDK.h").is_file():
        raise RuntimeError("Sony SDK headers missing (expected app/CRSDK/CameraRemote_SDK.h)")
    if not (sdk / "external/crsdk/libCr_Core.so").is_file():
        raise RuntimeError("Sony SDK library missing (expected external/crsdk/libCr_Core.so)")


def _run(*args: str, env: dict | None = None) -> None:
    subprocess.run(args, check=True, env=env)


def _build(source: Path, sdk: Path, work: Path, bundle: Path) -> None:
    # Build outside the release. The install target strips the temporary
    # build RPATH and keeps $ORIGIN for the release-local SDK libraries.
    build = work / "cmake"
    _run("cmake", "-S", str(source), "-B", str(build),
         "-DCMAKE_BUILD_TYPE=Release", "-DLAB_MOCK=OFF",
         "-DBUILD_TESTING=OFF", f"-DSONY_SDK_ROOT={sdk}",
         f"-DCMAKE_INSTALL_PREFIX={bundle}")
    _run("cmake", "--build", str(build), "--target", BRIDGE, "--parallel", "1")
    _run("cmake", "--install", str(build))
    # SDK libraries and their adapter subdirectories must stay beside the
    # bridge. They are local licensed files, never distributed in a ZIP.
    libraries = sdk / "external/crsdk"
    if (libraries / BRIDGE).exists():
        raise RuntimeError("SDK library directory unexpectedly contains the bridge executable")
    shutil.copytree(libraries, bundle, dirs_exist_ok=True)


def _probe(bundle: Path, work: Path, release: Path) -> None:
    # Use the same no-camera hello handshake as production. An isolated HOME
    # prevents sharing the running runtime's Sony locks or registration data.
    home = work / "probe-home"
    home.mkdir(mode=0o700)
    env = dict(os.environ, HOME=str(home))
    env.pop("LD_LIBRARY_PATH", None)
    env.pop("LD_PRELOAD", None)
    _run(sys.executable, "-I", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); "
         "from backend.sony_sdk_client import SonySdkClient; "
         "client = SonySdkClient(sys.argv[2]); client.close()",
         str(release), str(bundle / BRIDGE), env=env)


def _record_bundle(release: Path) -> None:
    manifest_path = release / "RELEASE_MANIFEST.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest["files"]
    for path in sorted((release / OUTPUT).rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise RuntimeError(f"Unexpected Sony runtime artifact: {path}")
        if path.is_dir():
            continue
        name = path.relative_to(release).as_posix()
        if name in files:
            raise RuntimeError(f"Sony runtime would replace declared payload: {name}")
        data = path.read_bytes()
        files[name] = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "mode": f"{stat.S_IMODE(path.stat().st_mode):04o}",
        }
    # The update archive has already been checked. Add only the locally
    # generated runtime files; never recompute the original source hashes.
    temp = manifest_path.with_suffix(".json.new")
    try:
        with temp.open("x", encoding="utf-8") as file:
            json.dump(manifest, file, indent=2, sort_keys=True)
            file.write("\n")
        temp.replace(manifest_path)
    finally:
        temp.unlink(missing_ok=True)


def prepare_runtime(source_root: Path, release: Path, sdk: Path = SDK_ROOT,
                    *, require: bool = False) -> bool:
    source_root = source_root.resolve()
    release = release.resolve()
    # Do not silently downgrade an installation that already has Sony Wi-Fi.
    if not sdk.exists() and not sdk.is_symlink():
        if require:
            raise RuntimeError(f"Sony Wi-Fi is installed but its local SDK is missing: {sdk}")
        print(f"Sony SDK not installed at {sdk}; USB cameras and browser Wi-Fi remain available.", flush=True)
        return False
    _trusted_sdk(sdk)
    for name in SOURCE_FILES:
        path = source_root / SOURCE / name
        if not path.is_file() or path.is_symlink():
            raise RuntimeError(f"Missing Sony source: {name}")
    destination = release / OUTPUT
    if destination.exists() or destination.is_symlink():
        raise RuntimeError("Sony bridge destination already exists; refusing to overwrite it")

    with tempfile.TemporaryDirectory(prefix="solartrigger-sony-") as tmp:
        work = Path(tmp)
        # Snapshot only known sources into a private work directory.
        source = work / "src"
        for name in SOURCE_FILES:
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_root / SOURCE / name, target)
        bundle = work / "runtime"
        _build(source, sdk, work, bundle)
        bridge = bundle / BRIDGE
        if not bridge.is_file() or bridge.is_symlink() or not os.access(bridge, os.X_OK):
            raise RuntimeError("Native Sony bridge was not built")
        _probe(bundle, work, release)
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copytree(bundle, destination)
            _record_bundle(release)
        except BaseException:
            shutil.rmtree(destination, ignore_errors=True)
            raise
    print("Sony native bridge compiled and native hello verified; camera registration/characterization still required.", flush=True)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_root", type=Path)
    parser.add_argument("release", type=Path)
    parser.add_argument("--require", action="store_true")
    args = parser.parse_args()
    prepare_runtime(args.source_root, args.release, require=args.require)


if __name__ == "__main__":
    main()
