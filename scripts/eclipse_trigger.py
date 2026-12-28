#!/usr/bin/env python3
"""Real-time, phase-driven eclipse trigger.

The trigger is phase-driven. It schedules phase capture operations directly,
while one camera plugin owns each complete camera capture operation.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from math import ceil, isfinite
from pathlib import Path
import signal
import threading
import time
import uuid

from backend import audio_service
from backend.executable_exposure_plan import expand_executable_shutters
from backend.phase_trigger import (
    PHASE_DIAMOND_C2,
    PHASE_DIAMOND_C3,
    PhaseRuntime,
    PhaseSchedule,
    PhaseWindow,
    build_phase_schedule,
)
from backend.preview_materializer import apply_atmos_if_enabled, normalize_intent_plan
from backend.camera_profiles import discover_profiles
from backend.rig_runtime import load_rig_configuration
from backend.timeline import build_timeline
from backend.trigger_runtime import RuntimeClock, CLOCK_ANCHOR_ENV
from backend.trigger_capture_health import CaptureHealth
from backend.eclipse_audio import phase_alerts as _phase_alerts
from backend.trigger_heartbeat import (
    DEFAULT_STAGE_TIMEOUTS_S,
    HeartbeatEmitter,
)
from plugins.camera.base import CaptureResult
from scripts.camera_ipc_client import CameraIpcClient, CameraIpcError
from scripts.fanout_camera_adapter import CameraCaptureInterrupted, CameraCaptureStopped, FanoutCameraAdapter
from services.camera_service import CaptureIntent, PreparedCapture


ROOT = Path(__file__).resolve().parent.parent
SOUNDS_DIR = ROOT / "Sounds"
AUDIO_LOCK = "/tmp/solartrigger-global-audio.lock"
EMERGENCY_PHOTO_CONFIG = (
    ROOT / "configs" / "emergency" / "photo_totality.json"
)


def log(message: str) -> None:
    try:
        print(message, flush=True)
    except (BrokenPipeError, BlockingIOError, OSError):
        # Observability is best-effort. Never terminate the photographic
        # scheduler merely because its parent-side stdout reader disappeared.
        pass


def load_json(path: str, label: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError(f"{label} must contain a JSON object")
    return value


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SolarTrigger phase runtime")
    parser.add_argument("--file", help="Eclipse circumstances JSON")
    parser.add_argument("--camera", required=True, help="Photo Setup JSON")
    parser.add_argument("--exposure-opt", help="Exposure Optimization JSON")
    parser.add_argument("--rig-config", help="Frozen RIG configuration JSON")
    parser.add_argument("--simulate", action="store_true")
    parser.add_argument("--speed", type=float, default=60.0)
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Use today's UTC date with the original circumstances times",
    )
    parser.add_argument(
        "--totality-only",
        action="store_true",
        help="Emergency immediate Totality loop; no eclipse timing required",
    )
    args = parser.parse_args()
    if not args.totality_only and not args.file:
        parser.error("--file is required unless --totality-only is used")
    if not args.totality_only and not args.exposure_opt:
        parser.error("--exposure-opt is required unless --totality-only is used")
    if args.simulate and not (1.0 <= args.speed <= 1000.0):
        parser.error("--speed must be between 1 and 1000 in simulation mode")
    return args


def exposure_rig(exposure_opt: dict, rig_id: int) -> dict:
    if exposure_opt.get("config_type") != "exposure_optimization":
        raise ValueError("invalid Exposure Optimization configuration")
    for field in (
        "atmospheric_attenuation_enabled",
        "atmospheric_attenuation_replace_exposures",
    ):
        value = exposure_opt.get(field, False)
        if not isinstance(value, bool):
            raise ValueError(f"{field} must be boolean")
    item = next((candidate for candidate in exposure_opt.get("rigs", ())
                 if isinstance(candidate, dict) and candidate.get("rig_id") == rig_id), None)
    if item is None:
        raise ValueError(f"Exposure Optimization has no RIG {rig_id}")
    return item


def today_circumstances(source: dict, today: datetime) -> dict:
    result = deepcopy(source)
    date = today.date().isoformat()
    result["_date"] = date
    result["_date_utc"] = date
    return result


def _aware_utc(value: datetime) -> datetime:
    """Attach the UTC contract used by camera IPC to runtime timestamps."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _speed_seconds(value: str) -> float:
    text = str(value).strip()
    if "/" in text:
        numerator, denominator = text.split("/", 1)
        return float(numerator) / float(denominator)
    return float(text)


CAPTURE_WATCHDOG_MARGIN_S = 30.0


def _capture_watchdog_timeout_s(
    prepared: PreparedCapture,
    *,
    wait_s: float = 0.0,
) -> float:
    """Budget one synchronous prepared capture without masking real hangs."""
    floor_s = float(DEFAULT_STAGE_TIMEOUTS_S["capture.begin"])
    estimate = getattr(prepared, "estimated_total_s", None)
    known_wait_s = max(0.0, float(wait_s))
    watchdog = getattr(prepared, "watchdog_timeout_s", None)
    if isinstance(watchdog, (int, float)) and 0 < watchdog < float("inf"):
        floor_s = max(floor_s, watchdog + 20.0 + known_wait_s)
    if (
        isinstance(estimate, bool)
        or not isinstance(estimate, (int, float))
        or not isfinite(float(estimate))
        or float(estimate) < 0.0
    ):
        return max(
            floor_s,
            known_wait_s + CAPTURE_WATCHDOG_MARGIN_S,
        )
    return max(
        floor_s,
        known_wait_s
        + float(estimate)
        + CAPTURE_WATCHDOG_MARGIN_S,
    )


def _pulse_capture_begin(
    heartbeat_fn,
    prepared: PreparedCapture,
    *,
    wait_s: float = 0.0,
) -> None:
    timeout_s = _capture_watchdog_timeout_s(prepared, wait_s=wait_s)
    try:
        heartbeat_fn("capture.begin", timeout_s=timeout_s)
    except TypeError:
        # Compatibility for tests/standalone callers that provide the legacy
        # one-argument observational callback.
        heartbeat_fn("capture.begin")


def _camera_prepare_lead_s(rig_snapshot: dict) -> float:
    """Read the characterized SET reservation without touching hardware."""
    devices = rig_snapshot.get("devices")
    camera = devices.get("camera") if isinstance(devices, dict) else None
    backend = camera.get("backend") if isinstance(camera, dict) else None
    if backend == "sony_sdk":
        from backend.sony_wifi_profile import load_candidate, timing_model
        from backend.sony_wifi_execution import OPERATIONAL_SET_MARGIN_MS
        from backend.sony_worker_binding import sony_binding_mac
        model = timing_model(load_candidate(sony_binding_mac(camera), camera["model"]))
        # A small local dispatch reservation is separate from the measured SET.
        return (max(model["prepare_lead_ms"], model["set_overhead_ms"]) + OPERATIONAL_SET_MARGIN_MS) / 1000.0 + 0.1
    if not isinstance(backend, str) or not backend.startswith("profile-"):
        return 0.0

    profile = discover_profiles().get(backend)
    if not isinstance(profile, dict):
        return 0.0

    contract = profile.get("timing_contract")
    if isinstance(contract, dict) and contract.get("version") == 3:
        measured = contract.get("prepare_lead_ms")
        if type(measured) in (int, float) and isfinite(float(measured)):
            return max(0.0, float(measured) / 1000.0)
        set_ms = float(contract.get("set_overhead_ms", 0) or 0)
        set_count = 4 if profile.get("brackets") else 3
        return max(0.0, set_count * set_ms / 1000.0)

    # Legacy profile fallback: total_ms includes setup + atomic PHOTO.
    leads = []
    planning = profile.get("planning_timing", {})
    if (
        type(planning.get("single_ms")) in (int, float)
        and type(planning.get("single_atomic_ms")) in (int, float)
    ):
        leads.append(
            max(
                0.0,
                float(planning["single_ms"])
                - float(planning["single_atomic_ms"]),
            )
        )
    for spec in profile.get("brackets", {}).values():
        if (
            type(spec.get("total_ms")) in (int, float)
            and type(spec.get("atomic_ms")) in (int, float)
        ):
            leads.append(
                max(0.0, float(spec["total_ms"]) - float(spec["atomic_ms"]))
            )
    return max(leads, default=0.0) / 1000.0


def _phase_label(window: PhaseWindow) -> str:
    return {
        "partial": "Partial",
        "diamond_ring": "Diamond ring",
        "totality": "Totality",
    }[window.photo_phase]


class SimulationCamera:
    def __init__(self, clock: RuntimeClock, rig_snapshot: dict) -> None:
        self.clock = clock
        self.rig_snapshot = rig_snapshot

    def initialize(self, **settings) -> None:
        log(f"INFO camera=simulation initialize={settings}")

    def apply_phase_settings(self, **settings) -> None:
        log(f"INFO camera=simulation reconcile={settings}")

    def prepare_capture(self, intent: CaptureIntent) -> PreparedCapture:
        plan = normalize_intent_plan(intent)
        speeds = expand_executable_shutters(self.rig_snapshot, plan)
        exposures = [_speed_seconds(value) for value in speeds]
        return PreparedCapture(
            token=(intent, speeds), estimated_total_s=sum(exposures),
            exposures_s=exposures, planned_count=len(speeds),
            plugin_name="simulation",
        )

    def trigger_prepared(self, prepared, deadline=None) -> CaptureResult:
        del deadline
        self.clock.sleep(float(prepared.estimated_total_s or 0.0))
        return CaptureResult(frames=prepared.planned_count, planned=prepared.planned_count)

    def close(self) -> None:
        return None



def _log_audio(message: str) -> None:
    """Identify global audio diagnostics independently of their host RIG."""
    # Keep the existing playback event unchanged: the supervisor mirrors it
    # to browsers. Other messages are diagnostic-only, never playback events.
    if message.startswith("TRIGGER_AUDIO "):
        log(message)
    else:
        log(f"TRIGGER_AUDIO_LOG {message}")


def _play_audio_alert(filename: str) -> None:
    """Play one scheduled WAV without ever jeopardizing the trigger runtime."""
    path = SOUNDS_DIR / filename

    if not path.is_file():
        _log_audio(
            "WARNING audio file missing: "
            f"{path} — trigger continues without this announcement"
        )
        return

    try:
        audio_service.play(filename)
    except Exception as exc:
        _log_audio(
            "WARNING audio playback failed: "
            f"{filename}: {exc} — trigger continues"
        )


def _play_audio_sequence(filenames) -> None:
    """Play simultaneous announcements serially in their declared order."""
    for filename in filenames:
        _play_audio_alert(filename)


def _audio_scheduler(alerts, clock, stopped) -> None:
    """One global timing announcer across all per-RIG processes."""
    with open(AUDIO_LOCK, "a+", encoding="utf-8") as lock:
        while not stopped.is_set():
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                stopped.wait(0.25)
        else:
            return
        audio_service.init(log_fn=_log_audio, driver="alsa")
        audio_service.set_sounds_dir(SOUNDS_DIR)
        pending = [item for item in alerts if item[0] >= clock.now()]
        _log_audio(f"INFO global_audio announcements={len(pending)}")
        while pending and not stopped.is_set():
            due = [
                candidate
                for candidate in pending
                if candidate[0] <= clock.now()
            ]

            if due:
                for item in due:
                    pending.remove(item)

                # Group announcements sharing the exact same eclipse instant.
                # One thread handles each group so pygame receives them in a
                # deterministic sequence rather than through racing threads.
                grouped = []

                for instant, filename in due:
                    if grouped and grouped[-1][0] == instant:
                        grouped[-1][1].append(filename)
                    else:
                        grouped.append((instant, [filename]))

                for _instant, filenames in grouped:
                    thread = threading.Thread(
                        target=_play_audio_sequence,
                        args=(filenames,),
                        daemon=True,
                        name=f"audio-{filenames[0]}",
                    )
                    audio_service.register_thread(thread)
                    thread.start()

            stopped.wait(0.1)



class EmergencyTotalityRequested(RuntimeError):
    """Internal control-flow signal: abandon eclipse timing and capture now."""


EMERGENCY_TARGET_SENTINEL_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


def run_emergency_totality(
    camera,
    emergency_photo_setup: dict,
    rig_snapshot: dict,
    stopped: threading.Event,
    *,
    camera_already_initialized: bool = False,
    log_fn=log,
    heartbeat_fn=lambda _stage: None,
    capture_health=None,
    setup_timeout_s: float | None = None,
    recovery_clock: RuntimeClock | None = None,
    recovery_deadline: datetime | None = None,
) -> dict[str, int]:
    """Run the last-resort Totality sequence without wall-clock dependencies.

    This path deliberately does not consume circumstances, GPS, UTC clock,
    RuntimeClock, PhaseRuntime, C2/C3, or any mount/focuser service.  Only
    monotonic time may be used for an optional local duration/interval.
    ``duration_s=null`` and ``interval_s=0`` therefore mean repeated capture
    groups as fast as the camera can complete them until STOP/SIGTERM.
    """
    phases = emergency_photo_setup.get("phases")
    config = phases.get("totality") if isinstance(phases, dict) else None
    if not isinstance(config, dict):
        raise ValueError("Emergency Totality configuration is missing phases.totality")
    if config.get("enabled") is False:
        raise ValueError("Emergency Totality configuration is disabled")

    interval_s = float(config.get("interval_s", 0) or 0)
    if not isfinite(interval_s) or interval_s < 0:
        raise ValueError(
            "Emergency Totality interval_s must be finite and >= 0"
        )
    raw_duration = config.get("duration_s")
    duration_s = None if raw_duration is None else float(raw_duration)
    if (
        duration_s is not None
        and (not isfinite(duration_s) or duration_s <= 0)
    ):
        raise ValueError(
            "Emergency Totality duration_s must be finite, > 0 or null"
        )

    aperture = config.get("aperture", "f/8")
    iso = str(config.get("iso", "100"))
    log_fn("TRIGGER_PHASE_BORDER")
    log_fn("TRIGGER_PHASE totality_override")
    log_fn("TRIGGER_PHASE_BORDER")
    log_fn(
        "TRIGGER_CONFIG Emergency Totality: CAMERA ONLY, ASAP, "
        "wall-clock/GPS/circumstances bypassed"
    )

    # Camera setup is best effort in the last-resort path.  The first PHOTO is
    # never withheld merely because a SET failed: the camera's current state may
    # still be usable.  However, a failed setup or PHOTO makes the next cycle
    # retry a *full* initialization so a respawned process/direct writer is not
    # left permanently unprimed for the rest of totality.
    def setup_begin():
        if setup_timeout_s is None:
            heartbeat_fn("phase.setup.begin")
        else:
            heartbeat_fn("phase.setup.begin", timeout_s=setup_timeout_s)

    # An automatic emergency recovery after a reboot is not a new
    # operator override: its original absolute C3 cutoff is mandatory.
    recovery_end = None
    if recovery_deadline is not None:
        if recovery_clock is None:
            raise ValueError("bounded emergency recovery requires an execution clock")
        recovery_end = time.monotonic() + recovery_clock.remaining(
            recovery_deadline.astimezone(timezone.utc).replace(tzinfo=None)
        )
        if time.monotonic() >= recovery_end:
            return {"photos": 0, "errors": 0}

    heartbeat_fn("emergency.begin")
    camera_configured = False
    setup_begin()
    try:
        if camera_already_initialized:
            camera.apply_phase_settings(aperture=aperture, iso=iso)
        else:
            camera.initialize(aperture=aperture, iso=iso)
        camera_configured = True
        heartbeat_fn("phase.ready")
    except Exception as exc:
        heartbeat_fn("phase.setup.error")
        log_fn(
            "WARNING Emergency Totality camera settings failed; "
            f"capture will still be attempted: {type(exc).__name__}: {exc}"
        )
    retry_full_initialize = False

    plan = normalize_intent_plan({
        "speeds": config.get("speeds"),
        "shutter_min": config.get("shutter_min"),
        "shutter_max": config.get("shutter_max"),
        "step_ev": config.get("step_ev", 1.0),
    })
    _regular, fastest, slowest, step_ev, speeds = plan
    planned_speeds = expand_executable_shutters(rig_snapshot, plan)

    stats = {"photos": 0, "errors": 0}
    started_monotonic = time.monotonic()
    end_monotonic = (
        None
        if duration_s is None
        else started_monotonic + duration_s
    )
    if recovery_end is not None:
        end_monotonic = recovery_end if end_monotonic is None else min(end_monotonic, recovery_end)
    next_capture_monotonic = started_monotonic

    while not stopped.is_set():
        now_monotonic = time.monotonic()
        if end_monotonic is not None and now_monotonic >= end_monotonic:
            break

        if now_monotonic < next_capture_monotonic:
            wait_s = next_capture_monotonic - now_monotonic
            if end_monotonic is not None:
                wait_s = min(wait_s, end_monotonic - now_monotonic)
            if wait_s > 0:
                heartbeat_fn("wait")
                stopped.wait(min(wait_s, 0.25))
            continue

        # Do not immediately repeat a failed initial SET before the first
        # emergency PHOTO.  After that first attempt, or after any later PHOTO
        # failure, retry initialization before every following capture until it
        # succeeds.  Even a failed retry never suppresses the PHOTO attempt.
        if retry_full_initialize:
            setup_begin()
            try:
                camera.initialize(aperture=aperture, iso=iso)
                camera_configured = True
                retry_full_initialize = False
                heartbeat_fn("phase.ready")
                log_fn(
                    "TRIGGER_CONFIG Emergency Totality camera reinitialized "
                    f"aperture={aperture} ISO={iso}"
                )
            except Exception as exc:
                camera_configured = False
                heartbeat_fn("phase.setup.error")
                log_fn(
                    "WARNING Emergency Totality camera reinitialization failed; "
                    f"capture will still be attempted: {type(exc).__name__}: {exc}"
                )

        if stopped.is_set() or (end_monotonic is not None and time.monotonic() >= end_monotonic):
            break
        cycle_started_monotonic = time.monotonic()
        intent = CaptureIntent(
            shutter_min=None if speeds is not None else slowest,
            shutter_max=None if speeds is not None else fastest,
            step_ev=None if speeds is not None else step_ev,
            speeds=speeds,
            phase="totality",
            # CaptureIntent currently requires a datetime for protocol
            # compatibility.  A fixed constant is used deliberately: it is
            # metadata only and cannot couple emergency capture to wall time.
            target_time=EMERGENCY_TARGET_SENTINEL_UTC,
            deadline=recovery_deadline,
            overflow_policy="truncate" if recovery_deadline is not None else None,
            origin="emergency_totality",
            request_id=uuid.uuid4().hex,
        )

        try:
            heartbeat_fn("capture.prepare.begin")
            prepared = camera.prepare_capture(intent)
            if stopped.is_set() or (recovery_end is not None and time.monotonic() >= recovery_end):
                discard = getattr(camera, "discard_prepared", None)
                if callable(discard):
                    discard(prepared)
                break
            _pulse_capture_begin(heartbeat_fn, prepared)
            result = camera.trigger_prepared(prepared, deadline=recovery_deadline)
            heartbeat_fn("capture.end")
            frames = max(0, int(getattr(result, "frames", 0) or 0))
            planned = getattr(result, "planned", None)
            stats["photos"] += frames
            interrupted = getattr(result, "detail", "") == "interrupted"
            partial_failure = getattr(result, "detail", "") == "partial_failure"
            cutoff_truncation = recovery_deadline is not None and getattr(result, "detail", "") == "deadline"
            if capture_health is not None and (not interrupted or frames):
                capture_health.capture(frames, frames if interrupted else planned,
                                       **({"fault": True} if partial_failure else {"deadline": True} if cutoff_truncation else {}))
            if partial_failure or (not interrupted and not cutoff_truncation and planned is not None and frames != planned):
                stats["errors"] += 1
                log_fn(
                    'ERROR phase="Totality" stage=photo '
                    f"captured={frames}/{planned}"
                    + (" reason=group_failure" if partial_failure else "")
                )
            exposure_text = ("" if partial_failure or getattr(prepared, "long_first", False) else
                             "".join(f"[{value}]" for value in planned_speeds[:frames]))
            if frames or not partial_failure:
                log_fn(
                    "TRIGGER_PHOTO totality "
                    f'phase="Totality" PHOTO frames={frames}'
                    + (f" {exposure_text}" if exposure_text else "")
                )
            if not camera_configured or (partial_failure and getattr(result, "recovery_required", True)):
                retry_full_initialize = True
            if frames == 0:
                # Refused (not released) groups must not hammer the worker.
                stopped.wait(0.5)
        except CameraCaptureStopped:
            stopped.set()
            break
        except Exception as exc:
            heartbeat_fn("capture.error")
            stats["errors"] += 1
            if capture_health is not None:
                capture_health.error(exc, missed=1)
            camera_configured = False
            retry_full_initialize = True
            log_fn(
                "ERROR phase=totality_override stage=photo "
                f"error={type(exc).__name__}: {exc}"
            )
            # Avoid an IPC failure storm, while keeping the retry independent
            # of CLOCK_REALTIME and eclipse timing.  The next cycle performs a
            # full camera.initialize() before attempting another PHOTO.
            stopped.wait(0.1)

        if interval_s > 0:
            next_capture_monotonic = cycle_started_monotonic + interval_s
        else:
            # No deliberate delay: next bracket begins as soon as the camera
            # and IPC return from the previous one.
            next_capture_monotonic = time.monotonic()

    return stats

def main() -> int:
    heartbeat = HeartbeatEmitter.from_environment()
    heartbeat.pulse("startup")
    stopped = threading.Event()
    override = threading.Event()

    signal.signal(signal.SIGTERM, lambda _sig, _frame: stopped.set())
    signal.signal(signal.SIGINT, lambda _sig, _frame: stopped.set())
    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, lambda _sig, _frame: override.set())
    heartbeat.pulse("control.ready")
    capture_health = CaptureHealth(log)
    capture_health.publish()
    args = parse_args()
    if args.simulate and args.dry_run:
        raise ValueError("simulation and dry-run are mutually exclusive")
    if args.totality_only and (args.simulate or args.dry_run):
        raise ValueError("totality-only cannot be combined with simulation or dry-run")

    clock = None
    recovery_deadline = None
    anchor = os.environ.get(CLOCK_ANCHOR_ENV)
    if args.totality_only and anchor:
        bounded_anchor = json.loads(anchor)
        from backend.reboot_recovery_clock import parse_utc
        recovery_deadline = parse_utc(bounded_anchor["reboot_emergency_deadline_utc"])
        clock = RuntimeClock.from_anchor(bounded_anchor)
    elif not args.totality_only:
        clock = RuntimeClock()
        if anchor and not args.simulate:
            clock.restore_anchor(json.loads(anchor))
        else:
            clock.configure(args.simulate, args.speed)

    photo_setup = load_json(args.camera, "Photo Setup")
    if args.totality_only and photo_setup.get("config_type") == "emergency_totality_photo_setup":
        emergency_photo_setup = photo_setup
    else:
        emergency_photo_setup = load_json(
            os.environ.get("SOLARTRIGGER_EMERGENCY_PHOTO", str(EMERGENCY_PHOTO_CONFIG)),
            "Emergency Totality Photo Setup",
        )
    exposure_opt = (
        {}
        if args.totality_only
        else load_json(args.exposure_opt, "Exposure Optimization")
    )
    rig_id = int(os.environ.get("SET_TRIGGER_RIG_ID", "1"))

    phase_stats = {
        "partial_before": {"photos": 0, "errors": 0},
        "diamond_ring_c2": {"photos": 0, "errors": 0},
        "totality": {"photos": 0, "errors": 0},
        "diamond_ring_c3": {"photos": 0, "errors": 0},
        "partial_after": {"photos": 0, "errors": 0},
    }

    rig_exposure = (
        {}
        if args.totality_only
        else exposure_rig(exposure_opt, rig_id)
    )

    circumstances = {}
    if args.totality_only:
        # Last-resort mode has deliberately no eclipse schedule and does not
        # read wall-clock time.  Capture begins after camera IPC is acquired.
        schedule = None
        timeline = {}
    else:
        circumstances = load_json(args.file, "circumstances")
        if args.dry_run:
            circumstances = today_circumstances(
                circumstances,
                clock.now().replace(tzinfo=timezone.utc),
            )
        timeline = build_timeline(
            circumstances,
            fallback_date=clock.now().date(),
        )
        schedule = build_phase_schedule(
            timeline,
            photo_setup,
            honor_timeline_bounds=circumstances.get("_debug_scenario") is True,
        )
        timeline = dict(timeline)
        timeline.update(
            TSTART=schedule.tstart,
            TMAX=schedule.tmax,
            TEND=schedule.tend,
        )
        if args.simulate:
            clock.start_simulation(schedule.tstart - timedelta(seconds=30))

    try:
        rig_config = (
            load_json(args.rig_config, "RIG configuration")
            if args.rig_config
            else load_rig_configuration()
        )
    except Exception as exc:
        log(f"WARNING rig configuration unavailable: {exc}")
        rig_config = {"rigs": []}
    rig_snapshot = next((deepcopy(item) for item in rig_config.get("rigs", ())
                         if isinstance(item, dict) and item.get("rig_id") == rig_id),
                        {"rig_id": rig_id, "photo": {}})
    from backend.sony_worker_binding import is_sony_sdk
    sony_scheduled = not args.simulate and is_sony_sdk((rig_snapshot.get("devices") or {}).get("camera"))
    rig_snapshot.setdefault("photo", {}).update(rig_exposure.get("photo") or {})
    atmos_enabled = exposure_opt.get(
        "atmospheric_attenuation_enabled",
        False,
    )
    atmos_replace = exposure_opt.get(
        "atmospheric_attenuation_replace_exposures",
        False,
    )
    if not isinstance(atmos_enabled, bool):
        raise ValueError(
            "atmospheric_attenuation_enabled must be boolean"
        )
    if not isinstance(atmos_replace, bool):
        raise ValueError(
            "atmospheric_attenuation_replace_exposures must be boolean"
        )
    rig_snapshot["photo"]["atmos_enabled"] = atmos_enabled
    rig_snapshot["photo"]["atmos_replace_enabled"] = (
        atmos_enabled and atmos_replace
    )
    eclipse_context = {
        "timeline": {name: timeline[name] for name in ("C1", "C2", "TMAX", "C3", "C4")
                     if timeline.get(name) is not None},
        "altitudes": {name: circumstances.get(name) for name in (
            "C1_alt_deg", "C2_alt_deg", "TMAX_alt_deg", "C3_alt_deg", "C4_alt_deg")},
        "location": circumstances.get("_circumstances_location"),
    }

    camera = None
    audio_thread = None
    # Managed children are camera-only. Preserve direct CLI compatibility
    # when launched without an autonomous runtime.
    audio_managed = os.environ.get("SOLARTRIGGER_AUDIO_MANAGED") == "1"
    if not audio_managed and not args.totality_only and rig_id == 1:
        audio_thread = threading.Thread(
            target=_audio_scheduler,
            args=(_phase_alerts(schedule, timeline), clock, stopped),
            daemon=True, name="global-timing-announcer",
        )
        audio_thread.start()

    try:
        if args.simulate:
            camera = SimulationCamera(clock, rig_snapshot)
        else:
            socket_path = os.environ.get("SET_CAMERA_IPC_SOCKET")
            session = os.environ.get("SET_CAMERA_IPC_SESSION")
            if not socket_path or not session:
                raise RuntimeError("camera IPC session is required")
            client = CameraIpcClient(socket_path, session, log_fn=log, clock=clock)
            ping_delays_s = (0.25, 0.50)
            for attempt in range(1, 4):
                try:
                    client.ping()
                    heartbeat.pulse("ipc.ready")
                    break
                except CameraIpcError as exc:
                    if attempt >= 3:
                        log(
                            "TRIGGER_FATAL error=CAMERA_IPC_UNREACHABLE "
                            f"code={exc.code} operation={exc.operation} "
                            f"message={exc.message}"
                        )
                        return 2
                    log(
                        "WARNING camera IPC ping failed "
                        f"attempt={attempt}/3 code={exc.code} "
                        f"operation={exc.operation}: {exc.message}"
                    )
                    time.sleep(ping_delays_s[attempt - 1])
            camera = FanoutCameraAdapter(client, log_fn=log,
                                         **({"initialize_timeout_s": 140.0} if sony_scheduled else {}))

        def phase_config(window: PhaseWindow) -> dict:
            if window.name == "totality_override":
                return emergency_photo_setup["phases"]["totality"]
            return photo_setup["phases"][window.photo_phase]

        camera_initialized = False

        def photo_log_level(window: PhaseWindow, instant: datetime) -> str:
            c1 = timeline.get("C1")
            c2 = timeline.get("C2")
            c3 = timeline.get("C3")
            c4 = timeline.get("C4")

            if window.name == "diamond_ring_c2":
                return (
                    "purple"
                    if c2 is None or instant < c2
                    else "totality"
                )

            if window.name == "diamond_ring_c3":
                return (
                    "totality"
                    if c3 is not None and instant < c3
                    else "purple"
                )

            if window.photo_phase == "totality":
                return "totality"
            if window.name == "partial_before":
                return "warning" if c1 is not None and instant < c1 else "orange"
            if window.name == "partial_after":
                return "warning" if c4 is not None and instant >= c4 else "orange"
            return "orange"

        def initialize_phase(window: PhaseWindow) -> None:
            nonlocal camera_initialized
            heartbeat.pulse("phase.setup.begin", **({"timeout_s": 150.0} if sony_scheduled else {}))
            config = phase_config(window)
            aperture = config.get("aperture", "f/8")
            iso = str(config.get("iso", "100"))
            log("TRIGGER_PHASE_BORDER")
            log(f"TRIGGER_PHASE {window.name}")
            log("TRIGGER_PHASE_BORDER")
            log(
                "TRIGGER_CONFIG "
                f"Camera phase initialization: aperture={aperture} ISO={iso}"
            )
            if not camera_initialized:
                log(
                    "TRIGGER_CONFIG "
                    f"Camera initialization/preflight: aperture={aperture} ISO={iso}"
                )
                camera.initialize(aperture=aperture, iso=iso,
                                  **({"allow_initialization_pending": True} if sony_scheduled else {}))
                camera_initialized = True
                if sony_scheduled:
                    log("INFO Camera initialized — ready for capture")
            heartbeat.pulse("phase.ready")

        def reconcile_phase(window: PhaseWindow) -> None:
            nonlocal camera_initialized
            heartbeat.pulse("phase.setup.begin", **({"timeout_s": 150.0} if sony_scheduled else {}))
            config = phase_config(window)
            aperture = config.get("aperture", "f/8")
            iso = str(config.get("iso", "100"))
            if not camera_initialized:
                log(
                    "TRIGGER_CONFIG "
                    f"Camera initialization/preflight: aperture={aperture} ISO={iso}"
                )
                camera.initialize(aperture=aperture, iso=iso,
                                  **({"allow_initialization_pending": True} if sony_scheduled else {}))
                camera_initialized = True
                if sony_scheduled:
                    log("INFO Camera initialized — ready for capture")
                heartbeat.pulse("phase.ready")
                return
            try:
                changed = camera.apply_phase_settings(
                    aperture=aperture,
                    iso=iso,
                )
            except Exception:
                if sony_scheduled:
                    camera_initialized = False
                raise
            if changed:
                log(
                    "TRIGGER_CONFIG "
                    f"SET aperture={aperture} ISO={iso}"
                )
            heartbeat.pulse("phase.ready")

        def capture_cycle(
            window: PhaseWindow,
            started: datetime,
            target: datetime | None = None,
        ) -> bool:
            nonlocal camera_initialized
            # `started` is the actual preparation admission time.
            # `target` is the requested physical PHOTO slot.
            photo_instant = target if target is not None else started
            config = phase_config(window)
            plan = normalize_intent_plan({
                "speeds": config.get("speeds"),
                "shutter_min": config.get("shutter_min"),
                "shutter_max": config.get("shutter_max"),
                "step_ev": config.get("step_ev", 1.0),
            })
            atmos_added = False
            if window.photo_phase == "partial":
                plan, atmos_added, atmos_speed = apply_atmos_if_enabled(
                    rig_snapshot, plan, photo_instant, eclipse_context,
                )
                if atmos_added:
                    log(
                        f'INFO phase="{_phase_label(window)}" '
                        f"atmos_exposure={atmos_speed}"
                    )
            _regular, fastest, slowest, step_ev, speeds = plan
            planned_speeds = expand_executable_shutters(rig_snapshot, plan)
            # Every phase boundary is authoritative.  The camera may finish
            # an admitted atomic PHOTO group, but must never start a group
            # whose characterized budget crosses into the next phase.
            deadline = _aware_utc(window.end)
            intent = CaptureIntent(
                shutter_min=None if speeds is not None else slowest,
                shutter_max=None if speeds is not None else fastest,
                step_ev=None if speeds is not None else step_ev,
                speeds=speeds,
                phase=window.photo_phase,
                target_time=_aware_utc(photo_instant),
                deadline=deadline,
                overflow_policy="truncate",
                origin="atmos" if atmos_added else window.photo_phase,
                request_id=uuid.uuid4().hex,
            )
            heartbeat.pulse("capture.prepare.begin")
            try:
                prepared = camera.prepare_capture(intent)
                if stopped.is_set() or override.is_set():
                    discard = getattr(camera, "discard_prepared", None)
                    if callable(discard):
                        discard(prepared)
                    return False
                target_wait_s = max(
                    0.0,
                    (photo_instant - clock.now()).total_seconds(),
                )
                _pulse_capture_begin(
                    heartbeat.pulse,
                    prepared,
                    wait_s=target_wait_s,
                )
                result = camera.trigger_prepared(prepared, deadline=deadline)
            except CameraCaptureInterrupted:
                heartbeat.pulse("capture.end")
                return False
            except CameraCaptureStopped:
                stopped.set()
                return False
            except Exception:
                if sony_scheduled:
                    camera_initialized = False
                heartbeat.pulse("capture.error")
                raise
            heartbeat.pulse("capture.end")
            frames = getattr(result, "frames", 0)
            planned = getattr(result, "planned", None)
            truncated = getattr(result, "detail", "") == "deadline"
            interrupted = getattr(result, "detail", "") == "interrupted"
            partial_failure = getattr(result, "detail", "") == "partial_failure"
            if partial_failure and sony_scheduled and getattr(result, "recovery_required", True):
                camera_initialized = False
            if not interrupted or frames:
                capture_health.capture(frames, frames if interrupted else planned, deadline=truncated,
                                       **({"fault": True} if partial_failure else {}))

            stats_name = (
                "totality"
                if window.name == "totality_override"
                else window.name
            )
            stats = phase_stats.get(stats_name)
            if stats is not None:
                stats["photos"] += max(0, int(frames or 0))
            if interrupted:
                log(f'INFO phase="{_phase_label(window)}" capture interrupted after {frames} frames')
                return False
            if partial_failure or (planned is not None and frames != planned):
                if truncated:
                    log(
                        f'INFO phase="{_phase_label(window)}" stage=photo '
                        f"captured={frames}/{planned} truncated="
                        + (
                            "C3_safety"
                            if window.photo_phase == "totality"
                            else "phase_boundary"
                        )
                    )
                else:
                    if stats is not None:
                        stats["errors"] += 1
                    log(
                        f'ERROR phase="{_phase_label(window)}" stage=photo '
                        f"captured={frames}/{planned}"
                        + (" reason=group_failure" if partial_failure else "")
                    )
            exposure_text = ("" if partial_failure or getattr(prepared, "long_first", False) else
                             "".join(f"[{value}]" for value in planned_speeds[:max(0, int(frames))]))
            photo_text = (
                f'phase="{_phase_label(window)}" PHOTO frames={frames}'
                + (f" {exposure_text}" if exposure_text else "")
            )
            # A deadline refusal is already described by the truncation log.
            # Do not publish a PHOTO event for a group that never fired.
            if frames or not (truncated or partial_failure):
                log(
                    f"TRIGGER_PHOTO {photo_log_level(window, photo_instant)} "
                    f"{photo_text}"
                )
            return not truncated

        def log_next_capture(window: PhaseWindow, target: datetime) -> None:
            now = clock.now()
            level = photo_log_level(window, now)
            remaining_s = max(0, ceil((target - now).total_seconds()))
            log(
                f"TRIGGER_WAIT {level} "
                f"Next photo in {remaining_s} s"
            )

        def wait_until(target: datetime) -> None:
            heartbeat.pulse("wait")
            remaining = (target - clock.now()).total_seconds()
            if remaining > 0:
                stopped.wait(min(0.25, remaining / clock.speed))

        def request_emergency_totality(_current: datetime):
            if override.is_set():
                raise EmergencyTotalityRequested()
            return None

        def runtime_error(message: str) -> None:
            error_phase = None

            if "phase=totality_override " in message:
                error_phase = "totality"
            else:
                for phase_name in phase_stats:
                    if f"phase={phase_name} " in message:
                        error_phase = phase_name
                        break

            if error_phase is not None:
                phase_stats[error_phase]["errors"] += 1

            capture_health.error(message, missed=int("stage=photo " in message))
            log(f"ERROR {message}")

        def runtime_timing(message):
            if message.startswith("SONY_SLOTS_SKIPPED "):
                capture_health.skipped(int(message.split(" count=", 1)[1].split()[0]))
            elif message.startswith("SONY_SLOT_MISSED_DURING_SETTINGS "):
                capture_health.skipped(1)
            log(message)

        camera_prepare_lead_s = (
            0.0
            if args.simulate or args.totality_only
            else _camera_prepare_lead_s(rig_snapshot)
        )
        if camera_prepare_lead_s > 0:
            log(
                "TRIGGER_CONFIG characterized camera preparation lead="
                f"{camera_prepare_lead_s:.3f}s"
            )

        emergency_stats = None
        if args.totality_only or override.is_set():
            emergency_stats = run_emergency_totality(
                camera,
                emergency_photo_setup,
                rig_snapshot,
                stopped,
                camera_already_initialized=camera_initialized,
                log_fn=log,
                heartbeat_fn=heartbeat.pulse,
                capture_health=capture_health,
                setup_timeout_s=150.0 if sony_scheduled else None,
                recovery_clock=clock if recovery_deadline is not None else None,
                recovery_deadline=recovery_deadline,
            )
        else:
            try:
                heartbeat.pulse("runtime.begin")
                # Queue the initial camera configuration while waiting for TSTART.
                # The persistent owner performs it off the scheduling thread;
                # an unavailable camera must not delay the phase clock.
                if sony_scheduled and clock.now() < schedule.tstart:
                    initial = phase_config(schedule.windows[0])
                    try:
                        camera.initialize(aperture=initial.get("aperture", "f/8"),
                                          iso=str(initial.get("iso", "100")),
                                          allow_initialization_pending=True)
                        camera_initialized = True
                        log("INFO Camera initialized — ready for capture")
                    except Exception:
                        # IPC logs the precise pending state or real fault.
                        # Neither case authorizes any capture.
                        log("INFO Camera initialization not yet confirmed; future slots only")
                PhaseRuntime(
                    schedule,
                    now=clock.now,
                    wait_until=wait_until,
                    enter_phase=initialize_phase,
                    reconcile_phase=reconcile_phase,
                    capture=capture_cycle,
                    capture_with_target=capture_cycle,
                    log_error=runtime_error,
                    stopped=stopped.is_set,
                    override_phase=request_emergency_totality,
                    capture_lead_s=(
                        lambda _window, _target: camera_prepare_lead_s
                    ),
                    next_capture_log=log_next_capture,
                    reserve_future_target=sony_scheduled or os.environ.get("SOLARTRIGGER_RESUME_FUTURE") == "1",
                    log_timing=runtime_timing,
                    missed_settings=lambda: capture_health.skipped(1),
                ).run()
                heartbeat.pulse("runtime.end")
            except EmergencyTotalityRequested:
                log(
                    "WARNING Emergency Totality requested: abandoning eclipse "
                    "timing and taking exclusive camera control ASAP"
                )
                emergency_stats = run_emergency_totality(
                    camera,
                    emergency_photo_setup,
                    rig_snapshot,
                    stopped,
                    camera_already_initialized=camera_initialized,
                    log_fn=log,
                    heartbeat_fn=heartbeat.pulse,
                    capture_health=capture_health,
                    setup_timeout_s=150.0 if sony_scheduled else None,
                )
            except Exception as exc:
                heartbeat.pulse("runtime.error")
                log(
                    "FATAL scheduler failure: "
                    f"{type(exc).__name__}: {exc}"
                )
                return 2

        if emergency_stats is not None:
            phase_stats["totality"]["photos"] += emergency_stats["photos"]
            phase_stats["totality"]["errors"] += emergency_stats["errors"]

        # The end announcement is intentionally synchronous and outside the
        # photographic runtime. If it remained in the scheduler at exactly
        # TEND, shutdown could race with the audio thread and truncate or skip
        # sequence_ended.wav. Managed runs announce TEND in the runtime instead.
        if (
            not audio_managed
            and not args.totality_only
            and rig_id == 1
            and not stopped.is_set()
        ):
            _play_audio_alert("human_wav/sequence_ended.wav")

        summary_labels = (
            ("partial_before", "PARTIAL (before totality)"),
            ("diamond_ring_c2", "DIAMOND (before totality)"),
            ("totality", "TOTALITY"),
            ("diamond_ring_c3", "DIAMOND (after totality)"),
            ("partial_after", "PARTIAL (after totality)"),
        )

        scheduled_phases = (
            set()
            if schedule is None
            else {
                (
                    "totality"
                    if window.name == "totality_override"
                    else window.name
                )
                for window in schedule.windows
            }
        )
        if args.totality_only or override.is_set():
            scheduled_phases.add("totality")

        capture_health.publish(final=True)
        log("TRIGGER_SUMMARY_BEGIN")
        for phase_name, label in summary_labels:
            if phase_name not in scheduled_phases:
                continue

            stats = phase_stats[phase_name]
            log(
                "TRIGGER_SUMMARY "
                f'phase="{label}" '
                f'photos={stats["photos"]}'
            )
        log("TRIGGER_SUMMARY_END")

        log("INFO trigger sequence complete")
        return 0
    finally:
        heartbeat.pulse("shutdown")
        stopped.set()
        if audio_thread is not None:
            audio_service.shutdown()
            audio_thread.join(timeout=2.0)
        if camera is not None:
            camera.close()
        heartbeat.close()


if __name__ == "__main__":
    raise SystemExit(main())
