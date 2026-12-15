#!/usr/bin/env python3
"""Experimental Sony SDK diagnostic tool. Run with `python -m tools.sony_sdk_probe`."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from getpass import getpass
import json
from pathlib import Path
import sys
import time

from backend.sony_camera_registry import DEFAULT_DIRECTORY, SonyCameraRegistry, SonyRegistryError
from backend.sony_sdk_client import DEFAULT_BINARY, SonyBridgeError, SonySdkClient, normalize_mac
from backend.sony_session_supervisor import SonySessionSupervisor
from backend.sony_wifi_network import probe_hotspot


def watch_sessions(registry, args):
    """Persistent diagnostic sessions, independent per camera; JSONL output."""
    macs = [normalize_mac(mac) for mac in args.macs]
    if not 1 <= len(macs) <= 4 or len(set(macs)) != len(macs):
        raise SonyRegistryError("INVALID_CAMERA_SELECTION")
    if not 1 <= args.seconds <= 86400 or not 1 <= args.poll <= 60:
        raise SonyRegistryError("INVALID_WATCH_DURATION")
    if args.capture_after is not None and not args.yes:
        raise SonyRegistryError("CAPTURE_CONFIRMATION_REQUIRED")
    profiles = {mac: registry.get(mac) for mac in macs}
    if any(p is None for p in profiles.values()):
        raise SonyRegistryError("NOT_REGISTERED")
    owners = [SonySessionSupervisor(registry, mac, poll_s=args.poll) for mac in macs]
    rc = 0
    try:
        for owner in owners:
            owner.start()
        end = time.monotonic() + args.seconds
        network, next_network = {}, 0.0
        while True:
            now = time.monotonic()
            if not args.mock and not args.no_network and now >= next_network:
                network = probe_hotspot(macs, interface=args.interface)
                next_network = time.monotonic() + 5.0
            views = [{"profile": profiles[o.mac], **o.snapshot(), "network": network.get(o.mac)} for o in owners]
            print(json.dumps({"event": "health", "cameras": views}, ensure_ascii=False), flush=True)
            if time.monotonic() >= end:
                break
            time.sleep(min(args.poll, max(0.0, end - time.monotonic())))
        if args.capture_after is not None:
            # This is an explicit new test capture, not a replay. Retain the
            # same SDK sessions so that recovery is actually exercised.
            if any(o.snapshot()["state"] != "READY" for o in owners):
                raise SonyRegistryError("CAMERA_NOT_READY")
            with ThreadPoolExecutor(max_workers=len(owners)) as pool:
                jobs = [(o, pool.submit(o.capture, args.capture_after, acquire_timeout_s=10.0)) for o in owners]
                for owner, job in jobs:
                    try:
                        result = job.result()
                        if result.get("ok") is not True:
                            rc = 1
                        print(json.dumps({"event": "capture", "mac_address": owner.mac, "result": result}), flush=True)
                    except SonyBridgeError as error:
                        rc = 1
                        print(json.dumps({"event": "capture", "mac_address": owner.mac, "error": error.code}), flush=True)
    finally:
        # Stop concurrently so one unhealthy camera cannot serialize shutdown.
        with ThreadPoolExecutor(max_workers=len(owners)) as pool:
            jobs = [pool.submit(o.stop, 15.0) for o in owners]
            for owner, job in zip(owners, jobs):
                if not job.result():
                    rc = 1
                    print(json.dumps({"event": "stop_timeout", "mac_address": owner.mac}), flush=True)
    return rc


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
    watch = sub.add_parser("watch", help="Maintain one to four persistent SDK sessions")
    watch.add_argument("macs", nargs="+")
    watch.add_argument("--seconds", type=int, default=120)
    watch.add_argument("--poll", type=float, default=2.0)
    watch.add_argument("--interface", default="wlan0")
    watch.add_argument("--no-network", action="store_true", help="Skip local hotspot telemetry")
    watch.add_argument("--capture-after", type=int, choices=(1, 3, 5, 9))
    watch.add_argument("--yes", action="store_true", help="Approve optional new diagnostic capture")
    args = parser.parse_args(argv)
    binary = DEFAULT_BINARY if not args.mock else DEFAULT_BINARY.parents[1] / "build-mock/sony-sdk-bridge"
    factory = partial(SonySdkClient, binary, allow_mock=args.mock)
    try:
        registry = SonyCameraRegistry(args.state_dir, factory)
        if args.command == "watch":
            return watch_sessions(registry, args)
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
