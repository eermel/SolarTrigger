"""Explicit tabletop C1-C4 dry-run on the autonomous Trigger; no mount motion."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
import uuid

from backend.dryrun_circumstances import generate_debug_now
from backend.runtime_paths import GENERATED_DIR
from backend.runtime_rpc import RuntimeClient


def read_ready_sony(client, rig_id, *, sleep=time.sleep):
    """Retry only a transient, read-only status collision, never a capture."""
    for attempt in range(5):
        rows = client.call("sony.status")["cameras"]
        info = next((row.get("info") or {} for row in rows if row["rig_id"] == rig_id), {})
        if info.get("diagnostic_ready") is True:
            return info
        if (info.get("sony") or {}).get("state") != "BUSY" or attempt == 4:
            return info
        sleep(.20)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rig", type=int, default=1, choices=range(1, 5))
    parser.add_argument("--photo", default="photo_default.json")
    parser.add_argument("--exposure-opt")
    parser.add_argument("--yes", action="store_true", help="Confirm real RAW captures")
    args = parser.parse_args()
    if not args.yes:
        parser.error("--yes is required: camera will take real photographs")
    choices = sorted(path.name for path in (GENERATED_DIR / "exposure_opt").glob("*.json"))
    if args.exposure_opt is None:
        if len(choices) != 1:
            parser.error("Choose --exposure-opt from: " + ", ".join(choices))
        args.exposure_opt = choices[0]
    for name in (args.photo, args.exposure_opt):
        if Path(name).name != name or Path(name).suffix != ".json":
            parser.error("Use a JSON filename, not a path")
    now = datetime.now(timezone.utc)
    if now.date() != (now + timedelta(minutes=30)).date():
        parser.error("Run outside the final 30 minutes of the UTC day")
    client = RuntimeClient("/run/solartrigger/runtime.sock")
    if client.call("trigger.any_active_or_starting"):
        parser.error("A Trigger is already running")
    info = read_ready_sony(client, args.rig)
    if info.get("diagnostic_ready") is not True:
        view = info.get("sony") or {}
        parser.error("Selected RIG has no ready Sony Wi-Fi camera "
                     f"(state={view.get('state', 'UNKNOWN')}, reason={view.get('error') or '-'})")
    scenario = generate_debug_now(now)
    target = GENERATED_DIR / "circumstances" / ("debug_sony_" + uuid.uuid4().hex + ".json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(scenario, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"scenario": target.name, "rig": args.rig, "C1": scenario["C1"],
                      "C2": scenario["C2"], "C3": scenario["C3"], "C4": scenario["C4"],
                      "TEND": scenario["TEND"]}), flush=True)
    # Runtime validates GPS, frozen inputs and the physical Sony reference.
    # No normal-mode lease or production qualification can be granted here.
    started = client.call("trigger.start", {"rig_id": args.rig, "dry_run": True,
        "selected": {"circumstances_file": target.name, "photo_file": args.photo,
                     "exposure_opt_file": args.exposure_opt}}, timeout=60)
    if started is not True:
        raise RuntimeError("Trigger dry-run was not started")
    print("SONY_DRY_RUN_STARTED; observe Trigger logs; no production qualification", flush=True)


if __name__ == "__main__":
    main()
