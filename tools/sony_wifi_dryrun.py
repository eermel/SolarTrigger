"""Explicit tabletop C1-C4 dry-run on the autonomous Trigger; no mount motion."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
import uuid

from backend.dryrun_circumstances import (
    generate_debug_now, DEBUG_TSTART_DELAY_S, DEBUG_C1_AFTER_TSTART_S,
    DEBUG_C2_AFTER_C1_S, DEBUG_C3_AFTER_C2_S, DEBUG_C4_AFTER_C3_S,
    DEBUG_TEND_AFTER_C4_S,
)
from backend.runtime_paths import GENERATED_DIR
from backend.runtime_rpc import RuntimeClient, RuntimeOutcomeUnknownError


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


def build_test_scenario(now, rigs, extension_minutes):
    """One same-day scenario for all RIGs, with bounded startup headroom."""
    # The existing per-RIG START has a 60-second timeout. Reserve enough
    # TSTART headroom for sequential admission of all selected RIGs.
    start_delay = max(DEBUG_TSTART_DELAY_S, 60 * len(rigs) + 60)
    extension_s = extension_minutes * 60
    duration = (start_delay + DEBUG_C1_AFTER_TSTART_S + DEBUG_C2_AFTER_C1_S
                + DEBUG_C3_AFTER_C2_S + DEBUG_C4_AFTER_C3_S
                + DEBUG_TEND_AFTER_C4_S + 2 * extension_s)
    if now.date() != (now + timedelta(seconds=max(1800, duration+60))).date():
        raise ValueError("Scenario and cleanup margin must fit the current UTC day")
    return generate_debug_now(now, start_delay_s=start_delay,
                              partial_extension_s=extension_s)


def start_selected_rigs(client, rigs, selected, *, start_deadline, now=lambda: datetime.now(timezone.utc)):
    """Sequential admission, no replay after an uncertain START outcome.

    A partial start never reports campaign success. Already admitted RIGs
    remain under runtime ownership; the operator can gracefully stop them.
    """
    started = []
    for rig_id in rigs:
        if now() + timedelta(seconds=60) >= start_deadline:
            raise RuntimeError(f"Too late to admit RIG {rig_id}; already started: {started}")
        try:
            result = client.call("trigger.start", {"rig_id": rig_id, "dry_run": True,
                "selected": selected}, timeout=60)
        except RuntimeOutcomeUnknownError as exc:
            raise RuntimeError(f"RIG {rig_id} START outcome unknown; already confirmed: {started}. "
                               "Inspect Trigger status; do not retry START.") from exc
        except Exception as exc:
            raise RuntimeError(f"RIG {rig_id} START failed; already confirmed: {started}") from exc
        if result is not True:
            raise RuntimeError(f"RIG {rig_id} START rejected; already confirmed: {started}")
        started.append(rig_id)
        print(f"SONY_DRY_RUN_RIG_STARTED rig={rig_id}", flush=True)
    return started


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rig", type=int, action="append", choices=range(1, 5),
                        help="RIG to test; repeat for concurrent RIGs (default: 1)")
    parser.add_argument("--extend-partial-minutes", type=int, default=0,
                        help="Extra minutes on EACH partial phase; total duration increases twice this")
    parser.add_argument("--photo", default="photo_default.json")
    parser.add_argument("--exposure-opt")
    parser.add_argument("--yes", action="store_true", help="Confirm real RAW captures")
    args = parser.parse_args()
    if not args.yes:
        parser.error("--yes is required: camera will take real photographs")
    rigs = args.rig or [1]
    if len(set(rigs)) != len(rigs):
        parser.error("Select each RIG only once")
    if not 0 <= args.extend_partial_minutes <= 360:
        parser.error("--extend-partial-minutes must be between 0 and 360")
    choices = sorted(path.name for path in (GENERATED_DIR / "exposure_opt").glob("*.json"))
    if args.exposure_opt is None:
        if len(choices) != 1:
            parser.error("Choose --exposure-opt from: " + ", ".join(choices))
        args.exposure_opt = choices[0]
    for name in (args.photo, args.exposure_opt):
        if Path(name).name != name or Path(name).suffix != ".json":
            parser.error("Use a JSON filename, not a path")
    client = RuntimeClient("/run/solartrigger/runtime.sock")
    if client.call("trigger.any_active_or_starting"):
        parser.error("A Trigger is already running")
    for rig_id in rigs:
        info = read_ready_sony(client, rig_id)
        if info.get("diagnostic_ready") is not True:
            view = info.get("sony") or {}
            parser.error(f"RIG {rig_id} has no ready Sony Wi-Fi camera "
                         f"(state={view.get('state', 'UNKNOWN')}, reason={view.get('error') or '-'})")
    now = datetime.now(timezone.utc)
    try:
        scenario = build_test_scenario(now, rigs, args.extend_partial_minutes)
    except ValueError as exc:
        parser.error(str(exc))
    target = GENERATED_DIR / "circumstances" / ("debug_sony_" + uuid.uuid4().hex + ".json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(scenario, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"scenario": target.name, "rig": rigs[0], "rigs": rigs,
                      "extra_partial_minutes_each": args.extend_partial_minutes,
                      **{key: scenario[key] for key in ("TSTART", "C1", "C2", "C3", "C4", "TEND")}}),
          flush=True)
    # Runtime validates each RIG, GPS, frozen inputs and physical Sony reference.
    # No normal-mode lease or production qualification can be granted here.
    deadline = datetime.combine(now.date(), datetime.strptime(scenario["TSTART"], "%H:%M:%S.%f").time(),
                                tzinfo=timezone.utc)
    start_selected_rigs(client, rigs,
        {"circumstances_file": target.name, "photo_file": args.photo,
         "exposure_opt_file": args.exposure_opt}, start_deadline=deadline)
    print("SONY_DRY_RUN_STARTED; observe Trigger logs; no production qualification", flush=True)


if __name__ == "__main__":
    main()
