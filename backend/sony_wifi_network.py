"""Read-only local hotspot telemetry for Sony Wi-Fi cameras.

A reachable SDK session does not prove which SSID a camera uses. Only a
station association reported by our local hostapd instance identifies that
SSID. A missing station on this AP does not prove a global Wi-Fi disconnect.
No sudo, shell, active network scans or changes to network configuration.
"""
from __future__ import annotations

import ipaddress
import json
import re
import subprocess

from backend.sony_sdk_client import normalize_mac

_INTERFACE = re.compile(r"[A-Za-z0-9_.-]{1,15}\Z")


def _run(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=1.5, check=False)
        if result.returncode == 0 and len(result.stdout) <= 1024 * 1024:
            return result.stdout
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _pairs(text):
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def _ap_ssid(text, interface):
    if text is None:
        return None
    fields = _pairs(text)
    if fields.get("state") != "ENABLED":
        return None
    matches = [fields.get("ssid[" + key[4:]) for key, value in fields.items()
               if re.fullmatch(r"bss\[\d+\]", key) and value == interface]
    if len(matches) == 1 and matches[0]:
        return matches[0]
    # Some hostapd versions emit a single unindexed SSID.
    if not any(k.startswith("bss[") for k in fields):
        return fields.get("ssid") or None
    return None


def _station(text, mac):
    if text is None:
        return "unknown", None
    lines = text.strip().splitlines()
    if lines == ["FAIL"]:
        return "not_associated", None
    if not lines:
        return "unknown", None
    try:
        if normalize_mac(lines[0].strip()) != mac:
            return "unknown", None
    except ValueError:
        return "unknown", None
    flags = _pairs(text).get("flags")
    if flags is None:
        return "unknown", None
    if "[ASSOC]" not in flags:
        return "not_associated", None
    return "associated", "[AUTHORIZED]" in flags


def _neighbor_addresses(text, interface, mac):
    if text is None:
        return None, None
    try:
        records = json.loads(text)
    except (ValueError, RecursionError):
        return None, None
    if not isinstance(records, list):
        return None, None
    reachable, known = set(), set()
    for row in records:
        if not isinstance(row, dict) or row.get("dev", interface) != interface:
            continue
        try:
            if normalize_mac(row.get("lladdr")) != mac:
                continue
            addr = ipaddress.IPv4Address(row["dst"])
            if addr.is_unspecified or addr.is_multicast or addr.is_loopback:
                continue
            raw_state = row.get("state", [])
            states = {raw_state} if isinstance(raw_state, str) else set(raw_state)
        except (ValueError, KeyError, TypeError):
            continue
        if states & {"FAILED", "INCOMPLETE"}:
            continue
        if "REACHABLE" in states:
            reachable.add(str(addr))
        if states & {"REACHABLE", "STALE", "DELAY", "PROBE"}:
            known.add(str(addr))
    # Do not choose arbitrarily when several addresses match the same MAC.
    current = next(iter(reachable)) if len(reachable) == 1 else None
    last = next(iter(known)) if len(known) == 1 else None
    return current, last


def probe_hotspot(mac_addresses, *, interface="wlan0", runner=_run):
    """Return current association evidence, never infer SSID from camera IP.

    IP from the kernel neighbor cache is reported separately from stale data.
    A camera without a verified reachable neighbor can still be connected.
    The caller must not run this inside the scheduler/capture critical path.
    """
    if not isinstance(interface, str) or not _INTERFACE.fullmatch(interface) or interface.startswith("-"):
        raise ValueError("Invalid hotspot interface")
    macs = list(dict.fromkeys(normalize_mac(mac) for mac in mac_addresses))
    if not 1 <= len(macs) <= 4:
        raise ValueError("Expected one to four Sony MAC addresses")
    result = {mac: {"interface": interface, "local_association": "unknown", "authorized": None,
                    "ssid": None, "ip_address": None, "last_known_ip": None,
                    "ip_source": None} for mac in macs}
    prefix = ["hostapd_cli", "-i", interface]
    ssid = _ap_ssid(runner(prefix + ["status"]), interface)
    if ssid is None:
        return result
    for mac in macs:
        state, authorized = _station(runner(prefix + ["sta", mac.lower()]), mac)
        result[mac].update(local_association=state, authorized=authorized,
                           ssid=ssid if state == "associated" else None)
    if any(v["authorized"] is True for v in result.values()):
        neighbors = runner(["ip", "-j", "-4", "neigh", "show", "dev", interface])
        for mac, view in result.items():
            if view["authorized"] is True:
                current, last = _neighbor_addresses(neighbors, interface, mac)
                view.update(ip_address=current, last_known_ip=last,
                            ip_source="reachable_neighbor" if current else "neighbor_cache" if last else None)
    return result
