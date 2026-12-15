"""Exercise the *real* per-RIG process-worker path on a development checkout.

This is not the scheduler or a second production service. No mock switch:
production worker construction always uses the native SDK and private registry.
Do not run while another camera owner or a live plan is active.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import json
import time

from backend.camera_worker_runtime import CameraWorkerRuntime
from backend.sony_camera_registry import SonyCameraRegistry
from backend.sony_sdk_client import normalize_mac


def shutter_code(text):
    try:
        value = Fraction(text)
        if not (0 < value.numerator <= 65535 and 0 < value.denominator <= 65535):
            raise ValueError
        return (value.numerator << 16) | value.denominator
    except (ValueError, ZeroDivisionError, TypeError):
        raise argparse.ArgumentTypeError("Use an exact positive SDK shutter fraction, e.g. 1/125") from None


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("macs", nargs="+")
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument("--poll", type=float, default=2.0)
    parser.add_argument("--capture-after", type=int, choices=(1, 3, 5, 9))
    parser.add_argument("--shutter", type=shutter_code, default=None,
                        help="Exact center shutter fraction, required with capture")
    parser.add_argument("--yes", action="store_true", help="Approve RAW/ISO100/MF/card/drive/shutter changes and capture")
    args = parser.parse_args(argv)
    try:
        macs = [normalize_mac(mac) for mac in args.macs]
    except ValueError:
        parser.error("Invalid Sony MAC address")
    if not 1 <= len(macs) <= 4 or len(set(macs)) != len(macs):
        parser.error("Select one to four unique registered MACs")
    if not 1 <= args.seconds <= 86400 or not 1 <= args.poll <= 60:
        parser.error("Invalid observation duration or poll interval")
    if args.capture_after is not None and (not args.yes or args.shutter is None):
        parser.error("Capture requires --shutter and --yes")
    if args.capture_after is None and (args.shutter is not None or args.yes):
        parser.error("--shutter and --yes require --capture-after")
    runtime = CameraWorkerRuntime(log_fn=lambda _message: None)
    rc = 0
    try:
        registry = SonyCameraRegistry()
        profiles = [registry.get(mac) for mac in macs]
        if any(profile is None for profile in profiles):
            emit("error", code="NOT_REGISTERED")
            return 1
        runtime.reconcile({"rigs": [
            {"rig_id": rig, "enabled": False, "devices": {"camera": profile}}
            for rig, profile in enumerate(profiles, 1)
        ]})
        workers = [runtime.get_for_rig(rig) for rig in range(1, len(macs) + 1)]
        end = time.monotonic() + args.seconds
        with ThreadPoolExecutor(max_workers=len(workers)) as pool:
            def read(worker):
                try:
                    return {"rig_id": worker.rig_id, "worker_generation": worker.generation,
                            **worker.read_info()}
                except Exception:
                    return {"rig_id": worker.rig_id, "error": "WORKER_UNAVAILABLE"}
            while True:
                views = list(pool.map(read, workers))
                emit("health", cameras=views)
                if time.monotonic() >= end:
                    break
                time.sleep(min(args.poll, max(0.0, end - time.monotonic())))
            if args.capture_after is not None:
                jobs = [(worker, pool.submit(worker.prepare_sony_diagnostic, args.capture_after, args.shutter))
                        for worker, view in zip(workers, views) if view.get("connected") is True]
                if len(jobs) != len(workers):
                    rc = 1
                prepared = []
                for worker, job in jobs:
                    try:
                        prepared.append((worker, job.result()))
                        emit("prepared", rig_id=worker.rig_id)
                    except Exception:
                        rc = 1
                        emit("prepare_error", rig_id=worker.rig_id, code="PREPARATION_REJECTED")
                # Explicit test admission window; not a measured timing budget.
                deadline_ns = time.monotonic_ns() + 10_000_000_000
                fires = [(worker, pool.submit(worker.fire_sony_diagnostic, token, deadline_ns=deadline_ns))
                         for worker, token in prepared]
                for worker, job in fires:
                    try:
                        result = job.result()
                        if result.get("ok") is not True:
                            rc = 1
                        emit("capture", rig_id=worker.rig_id, result=result)
                    except Exception:
                        rc = 1
                        emit("capture_error", rig_id=worker.rig_id, code="CAPTURE_NOT_CONFIRMED")
    except (Exception, KeyboardInterrupt):
        rc = 1
        emit("error", code="DIAGNOSTIC_FAILED_OR_CANCELLED")
    finally:
        try:
            runtime.shutdown()
        except Exception:
            rc = 1
            emit("error", code="WORKER_SHUTDOWN_FAILED")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
