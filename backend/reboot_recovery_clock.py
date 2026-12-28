"""Fresh, bounded UTC proof for trigger recovery after a Linux reboot.

Never use the RTC, a persisted GPS-synced flag or the previous boot's
monotonic values as evidence of the current time.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import socket
import time

from backend.trigger_run_journal import current_boot_id

GPS_RECOVERY_TIMEOUT_S = 30.0


def parse_utc(value):
    if not isinstance(value, str):
        raise ValueError("UTC timestamp missing")
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or result.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be explicit UTC")
    return result


class FreshGpsSamples:
    """Require three advancing, cadence-consistent fixes from one device."""

    def __init__(self):
        self.previous = None
        self.count = 0

    def feed(self, report, received_mono):
        if not isinstance(report, dict) or report.get("class") != "TPV":
            return None
        try:
            device = report.get("device")
            if not isinstance(device, str) or not device or report.get("mode") not in (2, 3):
                raise ValueError("GPS fix unavailable")
            utc = parse_utc(report.get("time"))
        except (ValueError, TypeError, OverflowError):
            self.previous = None
            self.count = 0
            return None
        previous = self.previous
        if previous is not None and previous[:2] == (device, utc):
            # Some receivers emit more than one TPV per fix. Do not count
            # duplicates or let their arrival replace the original sample.
            return None
        self.previous = (device, utc, received_mono)
        if previous is not None:
            old_device, old_utc, old_mono = previous
            dt = (utc - old_utc).total_seconds()
            elapsed = received_mono - old_mono
            # Repeated timestamps, cached bursts and clock jumps are not proof.
            if device == old_device and 0.2 <= dt <= 3.0 and elapsed >= 0.1 and abs(dt - elapsed) <= 0.75:
                self.count += 1
            else:
                self.count = 1
        else:
            self.count = 1
        if self.count >= 3:
            return {"utc": utc.isoformat(), "monotonic_s": received_mono}
        return None


def acquire_reboot_clock(timeout_s=GPS_RECOVERY_TIMEOUT_S, *, cancelled=lambda: False):
    """Read local gpsd only, with one absolute deadline including reconnects."""
    boot = current_boot_id()
    if not boot:
        return None
    deadline = time.monotonic() + timeout_s
    while not cancelled() and time.monotonic() < deadline:
        samples = FreshGpsSamples()
        try:
            with socket.create_connection(("127.0.0.1", 2947), timeout=min(1.0, max(0.001, deadline - time.monotonic()))) as conn:
                conn.settimeout(min(1.0, max(0.001, deadline - time.monotonic())))
                conn.sendall(b'?WATCH={"enable":true,"json":true};\n')
                data = b""
                while not cancelled() and time.monotonic() < deadline:
                    conn.settimeout(min(1.0, max(0.001, deadline - time.monotonic())))
                    try:
                        chunk = conn.recv(8192)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    data += chunk
                    if len(data) > 65536:
                        break
                    while b"\n" in data and not cancelled() and time.monotonic() < deadline:
                        line, data = data.split(b"\n", 1)
                        try:
                            report = json.loads(line)
                        except (ValueError, UnicodeError):
                            continue
                        proof = samples.feed(report, time.monotonic())
                        if proof is not None:
                            return {**proof, "boot_id": boot, "source": "gpsd"}
        except OSError:
            pass
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    return None
