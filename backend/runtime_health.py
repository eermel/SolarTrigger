"""Read-only host health telemetry, independent of all hardware/RPC leases."""
from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from pathlib import Path

LOG = logging.getLogger("solartrigger-runtime")
MIB = 1024 * 1024


def _memory(path):
    values = {}
    for line in path.read_text().splitlines():
        key, _, content = line.partition(":")
        fields = content.split()
        if fields and fields[0].isdigit():
            values[key] = int(fields[0]) * 1024
    return values


def _cpu(path):
    fields = path.read_text().splitlines()[0].split()
    if fields[0] != "cpu" or len(fields) < 5:
        raise ValueError("invalid /proc/stat")
    # guest time is already included in user/nice; do not double count it.
    ticks = [int(value) for value in fields[1:9]]
    return sum(ticks), sum(ticks[3:5])


class HostHealth:
    def __init__(self, root, *, proc=Path("/proc"), thermal=Path("/sys/class/thermal/thermal_zone0/temp"),
                 which=shutil.which, run=subprocess.run, disk_usage=shutil.disk_usage):
        self.root = Path(root)
        self.proc = Path(proc)
        self.thermal = Path(thermal)
        self.which = which
        self.run = run
        self.disk_usage = disk_usage
        self.previous_cpu = None

    def sample(self):
        data = {}
        # Failure of any one optional sensor must not suppress the others.
        try:
            mem = _memory(self.proc / "meminfo")
            data["ram_available_mib"] = mem["MemAvailable"] / MIB
            data["ram_available_pct"] = 100 * mem["MemAvailable"] / mem["MemTotal"]
            if mem.get("SwapTotal", 0):
                data["swap_used_pct"] = 100 * (1 - mem["SwapFree"] / mem["SwapTotal"])
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            pass
        try:
            cpu = _cpu(self.proc / "stat")
            previous, self.previous_cpu = self.previous_cpu, cpu
            if previous is not None:
                total, idle = cpu[0] - previous[0], cpu[1] - previous[1]
                if total > 0 and 0 <= idle <= total:
                    data["cpu_busy_pct"] = 100 * (total - idle) / total
        except (OSError, ValueError, IndexError):
            self.previous_cpu = None
        try:
            data["temperature_c"] = int(self.thermal.read_text().strip()) / 1000
        except (OSError, ValueError):
            pass
        try:
            disk = self.disk_usage(self.root)
            data["disk_free_mib"] = disk.free / MIB
            data["disk_free_pct"] = 100 * disk.free / disk.total
        except (OSError, ValueError, ZeroDivisionError):
            pass
        try:
            command = self.which("vcgencmd")
            if command:
                result = self.run([command, "get_throttled"], capture_output=True,
                                  text=True, timeout=2, check=True)
                name, _, value = result.stdout.strip().partition("=")
                if name == "throttled":
                    flags = int(value, 16)
                    data["undervoltage"] = bool(flags & 1)
                    data["undervoltage_since_boot"] = bool(flags & (1 << 16))
                    data["throttled"] = bool(flags & 4)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return data


# Entry threshold and recovery threshold (hysteresis). CPU and memory
# pressure must be observed twice before reporting; power/disk/temp warn on
# the first sample. Missing data is unknown, never "healthy".
_LIMITS = {
    "ram_available_mib": (80, 120, False, 2),
    "ram_available_pct": (8, 12, False, 2),
    "swap_used_pct": (90, 75, True, 2),
    "cpu_busy_pct": (95, 85, True, 2),
    "temperature_c": (80, 75, True, 1),
    "disk_free_mib": (256, 512, False, 1),
    "disk_free_pct": (5, 8, False, 1),
    "undervoltage": (1, 0, True, 1),
    "undervoltage_since_boot": (1, 0, True, 1),
    "throttled": (1, 0, True, 1),
}


class RuntimeHealthMonitor:
    def __init__(self, sampler, *, interval_s=30.0, logger=LOG):
        self.sampler = sampler
        self.interval_s = max(10.0, float(interval_s))
        self.logger = logger
        self._stop = threading.Event()
        self._thread = None
        self._active = set()
        self._counts = {}
        self._missing = set()
        self._sample_failed = False

    def observe(self, sample):
        for name, (entry, recovery, high, consecutive) in _LIMITS.items():
            if name not in sample:
                self._counts.pop(name, None)
                if name not in self._missing:
                    self.logger.info("HOST_HEALTH %s unavailable", name)
                    self._missing.add(name)
                continue
            if name in self._missing:
                self._missing.remove(name)
                self.logger.info("HOST_HEALTH %s available", name)
            value = sample[name]
            if name in self._active:
                recovered = value <= recovery if high else value >= recovery
                if recovered:
                    self._active.remove(name)
                    self._counts.pop(name, None)
                    self.logger.info("HOST_HEALTH RECOVERED %s=%s", name, value)
            else:
                bad = value >= entry if high else value <= entry
                count = self._counts.get(name, 0) + 1 if bad else 0
                self._counts[name] = count
                if count >= consecutive:
                    self._active.add(name)
                    self.logger.warning("HOST_HEALTH WARNING %s=%s", name, value)

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.observe(self.sampler.sample())
                self._sample_failed = False
            except Exception:
                if not self._sample_failed:
                    self.logger.exception("HOST_HEALTH sampling failed")
                self._sample_failed = True
            self._stop.wait(self.interval_s)

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="runtime-host-health", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None and self._thread.ident is not None:
            self._thread.join(timeout=3)
