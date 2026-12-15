#!/usr/bin/env python3
"""Experimental Sony SDK diagnostic tool. Run with `python -m tools.sony_sdk_probe`."""
from __future__ import annotations

import argparse
from functools import partial
from getpass import getpass
import json
from pathlib import Path
import sys

from backend.sony_camera_registry import DEFAULT_DIRECTORY, SonyCameraRegistry, SonyRegistryError
from backend.sony_sdk_client import DEFAULT_BINARY, SonyBridgeError, SonySdkClient


def main(argv=None):
    parser = argparse.ArgumentParser(description="Sony Wi-Fi diagnostic bridge; not for live eclipse plans")
    parser.add_argument("--mock", action="store_true", help="Explicitly use simulated cameras")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_DIRECTORY)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("discover")
    sub.add_parser("list")
    registration = sub.add_parser("register")
    registration.add_argument("mac")
    status = sub.add_parser("status")
    status.add_argument("mac")
    capture = sub.add_parser("capture")
    capture.add_argument("mac")
    capture.add_argument("--count", type=int, choices=(1, 3, 5, 9), default=1)
    capture.add_argument("--yes", action="store_true", required=True, help="Approve changing camera settings and writing RAW files")
    args = parser.parse_args(argv)
    binary = DEFAULT_BINARY if not args.mock else DEFAULT_BINARY.parents[1] / "build-mock/sony-sdk-bridge"
    factory = partial(SonySdkClient, binary, allow_mock=args.mock)
    try:
        registry = SonyCameraRegistry(args.state_dir, factory)
        if args.command == "discover":
            result = registry.discover()
        elif args.command == "list":
            result = registry.list()
        elif args.command == "register":
            if not sys.stdin.isatty():
                raise SonyRegistryError("INTERACTIVE_REGISTRATION_REQUIRED")
            print("MENU → Network → Network Option → Access Authen. Info")
            print("Register only a camera you physically control, on your trusted local network.")
            name = input("Camera name: ")
            username = input("Username: ")
            password = getpass("Password: ")
            result = registry.register(args.mac, name, username, password)
        elif args.command == "status":
            with registry.open_registered(args.mac) as client:
                result = {"profile": registry.get(args.mac), "session": client.call("status"), "power": client.call("power")}
        else:
            with registry.open_registered(args.mac) as client:
                result = client.capture(args.count)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if args.command == "capture" and not result["ok"]:
            return 1
        return 0
    except (SonyBridgeError, SonyRegistryError) as error:
        print(f"ERROR: {error.code}", file=sys.stderr)
        return 1
    except (OSError, ValueError, EOFError, KeyboardInterrupt):
        print("ERROR: diagnostic operation failed or cancelled", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
