"""Runtime-owned preparation and individual admission for the Trigger console.

No capture scheduling here: the existing TriggerService and phase schedule
remain the only execution path. A reservation spans the existing portal-owned
mount/camera preflight; STOP can cancel that reservation before handoff.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
import time
import uuid

from backend.dryrun_circumstances import generate_debug_now, generate_dryrun_today
from backend.phase_trigger import build_phase_schedule
from backend.timeline import build_timeline
from backend.trigger_service import TriggerValidationError, validate_execution_rig, validate_trigger_gps_state

_FIELDS = ("circumstances_file", "photo_file", "exposure_opt_file")
_MODES = {"debug", "dry-run", "d-day"}


def _utc_iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat()


def display_timeline(eclipse, photo):
    """Expose the actual scheduler bounds and contacts as absolute UTC instants."""
    timeline = build_timeline(eclipse)
    schedule = build_phase_schedule(
        timeline, photo, honor_timeline_bounds=eclipse.get("_debug_scenario") is True
    )
    central = "C2" in timeline and "C3" in timeline
    events = [
        ("TSTART", schedule.tstart),
        ("C1", timeline["C1"]),
    ]
    if central:
        events.extend([
            ("DR BEFORE", schedule.windows[1].start),
            ("C2", timeline["C2"]),
            ("MID", schedule.tmax),
            ("C3", timeline["C3"]),
            ("DR AFTER", schedule.windows[3].end),
        ])
    else:
        events.append(("MID", schedule.tmax))
    events.extend([("C4", timeline["C4"]), ("TEND", schedule.tend)])
    return {
        "type": eclipse.get("_type_global") or eclipse.get("_type"),
        "position_type": eclipse.get("_type") or eclipse.get("_type_global"),
        "totality_s": (timeline["C3"] - timeline["C2"]).total_seconds() if central else None,
        "events": [{"name": name, "utc": _utc_iso(instant)}
                   for name, instant in sorted(events, key=lambda event: event[1])],
        "windows": [
            {"phase": window.photo_phase, "start": _utc_iso(window.start), "end": _utc_iso(window.end)}
            for window in schedule.windows
        ],
        "end": _utc_iso(schedule.tend),
    }


class TriggerOperator:
    def __init__(self, trigger, log_fn, *, now_fn=None):
        self.trigger = trigger
        self.log = log_fn
        self.now = now_fn or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._prepared = None
        self._reservations = {}
        self._stopping_all = False
        self._stop_in_progress = set()
        self._outcomes = {}

    def _active(self, rig_id):
        return self.trigger.is_active_or_starting(rig_id)

    def _expire_reservations(self):
        for rig_id, entry in tuple(self._reservations.items()):
            if not entry.get("committing") and time.monotonic() >= entry["expires"]:
                self._reservations.pop(rig_id)
                self._outcomes[str(rig_id)] = {"phase": "failed", "error": "START reservation expired."}
                self.log("START reservation expired; capture not admitted.", "error", "trigger", rig_id=rig_id)

    def reservation_phase(self, rig_id):
        with self._lock:
            self._expire_reservations()
            entry = self._reservations.get(rig_id)
            return ("stopping" if entry["cancelled"] else "preflight") if entry else None

    def is_active_or_starting(self, rig_id):
        with self._lock:
            self._expire_reservations()
            return rig_id in self._reservations or rig_id in self._stop_in_progress or self._active(rig_id)

    def any_active_or_starting(self):
        with self._lock:
            self._expire_reservations()
            return (bool(self._reservations or self._stop_in_progress)
                    or self._stopping_all or self.trigger.any_active_or_starting())

    def _idle(self):
        if self.any_active_or_starting():
            raise TriggerValidationError("Stop all RIGs before changing the configuration.", "TRIGGER_ALREADY_RUNNING")

    def _resolve(self, selected):
        return self.trigger._resolve_trigger_inputs(1, selected)

    @staticmethod
    def _digests(paths):
        return {key: hashlib.sha256(path.read_bytes()).hexdigest() for key, path in paths.items()}

    def _check_files(self):
        try:
            if self._digests(self._resolve(self._prepared["effective"])) == self._prepared["digests"]:
                return
        except (OSError, TriggerValidationError):
            pass
        raise TriggerValidationError("Applied files have changed. Apply the configuration again.", "TRIGGER_INPUTS_CHANGED")

    def _validate_inputs(self, selected, rig_id=1):
        try:
            return self.trigger.validate_start(
                rig_id=rig_id, require_gps=False, selected=selected,
                strict_circumstances_date=False,
            )
        finally:
            self.trigger._clear_active_inputs(rig_id)

    def _prune_generated(self, *, older_than=None):
        directory = self.trigger.configs_dir / "circumstances"
        protected = (self._prepared or {}).get("effective", {}).get("circumstances_file")
        deleted = []
        # The older DEBUG tool and our new common DEBUG filename are distinct
        # from normal user-selected eclipse files. Never follow symlinks.
        for pattern in ("debug_rig_*.json", "debug_operator_*.json", "debug_sony_*.json",
                        "dryrun_operator_*.json", "trigger_runtime_rig_*.json"):
            for path in directory.glob(pattern):
                if path.name == protected or path.is_symlink() or not path.is_file():
                    continue
                try:
                    if older_than is not None and path.stat().st_mtime >= older_than:
                        continue
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if data.get("_comment") not in ("Temporary DEBUG circumstances",
                                                      "Temporary DRY-RUN TODAY circumstances",
                                                      "Temporary DRY-RUN NOW circumstances"):
                        continue
                    path.unlink()
                    deleted.append(path.name)
                except (OSError, ValueError, AttributeError):
                    # An unreadable/foreign file is not known to be ours.
                    continue
        return deleted

    def apply(self, payload):
        with self._lock, self.trigger._lock:
            self._idle()
            mode = payload.get("mode")
            if not isinstance(mode, str) or mode not in _MODES:
                raise TriggerValidationError("Select DEBUG, DRY-RUN or D-DAY.", "TRIGGER_MODE_INVALID")
            selected = {field: payload.get(field) for field in _FIELDS}
            # DEBUG has no astronomical source; it still needs the two capture
            # input files. Resolve those through the existing service resolver.
            photo_path = self.trigger._resolve_named_config(selected["photo_file"], "photo_cfg", bundled=True)
            exposure_path = self.trigger._resolve_named_config(selected["exposure_opt_file"], "exposure_opt")
            if photo_path is None or exposure_path is None:
                raise TriggerValidationError("Select Photo Setup and Exposure Optimization files.", "TRIGGER_INPUTS_NOT_LOADED")
            now = self.now().astimezone(timezone.utc)
            temp = None
            effective = dict(selected)
            try:
                photo_raw = photo_path.read_bytes()
                photo = json.loads(photo_raw)
                if mode == "debug":
                    generated = generate_debug_now(now)
                    selected["circumstances_file"] = ""
                else:
                    source = self._resolve(selected)["circumstances"]
                    source_raw = source.read_bytes()
                    generated = json.loads(source_raw)
                    if mode == "dry-run":
                        generated = generate_dryrun_today(generated, now)
                if mode != "d-day":
                    prefix = "debug" if mode == "debug" else "dryrun"
                    temp = self.trigger.configs_dir / "circumstances" / f"{prefix}_operator_{uuid.uuid4().hex}.json"
                    temp.parent.mkdir(parents=True, exist_ok=True)
                    temp.write_text(json.dumps(generated, indent=2) + "\n", encoding="utf-8")
                    effective["circumstances_file"] = temp.name
                paths = self._resolve(effective)
                digests = self._digests(paths)
                if mode == "d-day" and digests["circumstances"] != hashlib.sha256(source_raw).hexdigest():
                    raise TriggerValidationError("Eclipse circumstances changed during APPLY.", "TRIGGER_INPUTS_CHANGED")
                if digests["photo"] != hashlib.sha256(photo_raw).hexdigest():
                    raise TriggerValidationError("Photo Setup changed during APPLY.", "TRIGGER_INPUTS_CHANGED")
                self._validate_inputs(effective)
                timeline = display_timeline(generated, photo)
                if self._digests(paths) != digests:
                    raise TriggerValidationError("Files changed during APPLY.", "TRIGGER_INPUTS_CHANGED")
            except Exception as exc:
                if temp is not None:
                    temp.unlink(missing_ok=True)
                if isinstance(exc, TriggerValidationError):
                    raise
                raise TriggerValidationError(f"Invalid Trigger inputs: {exc}", "TRIGGER_INPUTS_INVALID") from exc
            self._prepared = {
                "id": uuid.uuid4().hex, "mode": mode, "selected": selected,
                "effective": effective, "timeline": timeline,
                "applied_at_utc": now.isoformat(), "digests": digests,
                "date": generated.get("_date"),
            }
            self._outcomes.clear()
            stop_audio = getattr(self.trigger, "stop_global_audio", None)
            if callable(stop_audio):
                stop_audio()
            self._prune_generated(older_than=now.timestamp() - 86400)
            self.log(f"Applied {mode.upper()} configuration; no RIG started.", "info", "trigger")
            return self.snapshot()

    def snapshot(self):
        with self._lock:
            self._expire_reservations()
            prepared = deepcopy(self._prepared)
            if prepared:
                prepared.pop("digests")
                try:
                    self._check_files()
                    prepared["valid"] = True
                except TriggerValidationError:
                    prepared["valid"] = False
                prepared["start_allowed"] = False
                if prepared["valid"]:
                    try:
                        validate_trigger_gps_state(self.trigger.state.snapshot("gps") or {})
                        if self.now().date().isoformat() != prepared["date"]:
                            raise TriggerValidationError("Sequence date differs from current UTC date.", "CIRCUMSTANCES_DATE_MISMATCH")
                        if datetime.fromisoformat(prepared["timeline"]["end"]) <= self.now():
                            raise TriggerValidationError("Sequence has ended.", "TRIGGER_INPUTS_EXPIRED")
                        prepared["start_allowed"] = True
                    except TriggerValidationError as exc:
                        prepared["start_block_reason"] = str(exc)
            return {
                "prepared": prepared,
                "reservations": {str(r): "stopping" if v["cancelled"] else "preflight"
                                 for r, v in self._reservations.items()},
                "outcomes": deepcopy(self._outcomes),
                "busy": self.any_active_or_starting(),
            }

    def reserve(self, payload):
        with self._lock, self.trigger._lock:
            validate_trigger_gps_state(self.trigger.state.snapshot("gps") or {})
            self.trigger._guard_camera_characterization()
            self.trigger._guard_system_maintenance()
            rig_id = payload.get("rig_id")
            if type(rig_id) is not int or not 1 <= rig_id <= 4:
                raise TriggerValidationError("Invalid RIG.", "RIG_ID_INVALID")
            if self._stopping_all or self.is_active_or_starting(rig_id):
                raise TriggerValidationError("RIG is already active.", "TRIGGER_ALREADY_RUNNING")
            if not self._prepared or payload.get("applied_id") != self._prepared["id"]:
                raise TriggerValidationError("Apply the configuration first.", "TRIGGER_INPUTS_NOT_LOADED")
            self._check_files()
            identity = self._identity(rig_id)
            # Validate date before touching hardware; existing TriggerService
            # performs the final strict date/GPS checks again at the handoff.
            selected = deepcopy(self._prepared["effective"])
            try:
                self.trigger.validate_start(rig_id=rig_id, selected=selected)
            finally:
                self.trigger._clear_active_inputs(rig_id)
            if datetime.fromisoformat(self._prepared["timeline"]["end"]) <= self.now():
                raise TriggerValidationError("The applied sequence has ended; apply a new configuration.", "TRIGGER_INPUTS_EXPIRED")
            token = payload.get("token")
            if not isinstance(token, str) or len(token) != 32:
                raise TriggerValidationError("Invalid START reservation identity.", "TRIGGER_INPUTS_INVALID")
            self._reservations[rig_id] = {"token": token, "cancelled": False, "selected": selected,
                                          "expires": time.monotonic() + 600, "identity": identity}
            self._outcomes.pop(str(rig_id), None)
            self.log("Hardware preflight requested.", "info", "trigger", rig_id=rig_id)
            return {"token": token, "selected": selected}

    def reserve_override(self, payload):
        """Reserve an emergency handoff without validating GPS or input files."""
        with self._lock, self.trigger._lock:
            self.trigger._guard_camera_characterization()
            self.trigger._guard_system_maintenance()
            self._expire_reservations()
            rig_id = payload.get("rig_id")
            if type(rig_id) is not int or not 1 <= rig_id <= 4:
                raise TriggerValidationError("Invalid RIG.", "RIG_ID_INVALID")
            if self._stopping_all or rig_id in self._reservations or rig_id in self._stop_in_progress:
                raise TriggerValidationError("RIG admission busy.", "TRIGGER_ALREADY_RUNNING")
            token = payload.get("token")
            if not isinstance(token, str) or len(token) != 32:
                raise TriggerValidationError("Invalid override reservation identity.", "TRIGGER_INPUTS_INVALID")
            self._reservations[rig_id] = {"token": token, "cancelled": False,
                                          "expires": time.monotonic() + 600, "override": True}
            self._outcomes.pop(str(rig_id), None)
            self.log("Emergency Totality requested.", "info", "trigger", rig_id=rig_id)
            return {"token": token}

    def _identity(self, rig_id):
        loader = self.trigger.rig_config_loader
        rig = None
        if loader is not None:
            config = loader()
            validate_execution_rig(config, rig_id)
            rig = next(item for item in config["rigs"] if item.get("rig_id") == rig_id)
        gps = self.trigger.state.snapshot("gps") or {}
        return {"rig": deepcopy(rig), "gps": {key: gps.get(key) for key in
                                              ("sync_time", "lat", "lon", "alt", "utc_offset_minutes")}}

    def check(self, payload):
        with self._lock:
            self._expire_reservations()
            rig_id = payload.get("rig_id")
            if type(rig_id) is not int or not 1 <= rig_id <= 4:
                raise TriggerValidationError("Invalid RIG.", "RIG_ID_INVALID")
            entry = self._reservations.get(rig_id)
            if not entry or entry["token"] != payload.get("token") or entry["cancelled"]:
                raise TriggerValidationError("START cancelled or no longer reserved.", "TRIGGER_START_CANCELLED")
            if entry.get("override"):
                return {"status": "ok"}
            self._check_files()
            if entry["identity"] != self._identity(rig_id):
                raise TriggerValidationError("RIG/GPS configuration changed after reservation.", "TRIGGER_PREFLIGHT_STALE")
            return {"status": "ok"}

    def commit(self, payload):
        with self._lock:
            self.check(payload)
            rig_id = payload["rig_id"]
            entry = self._reservations[rig_id]
            if entry.get("committing"):
                raise TriggerValidationError("RIG admission busy.", "TRIGGER_ALREADY_RUNNING")
            override = bool(entry.get("override"))
            if not override:
                if datetime.fromisoformat(self._prepared["timeline"]["end"]) <= self.now():
                    raise TriggerValidationError("The applied sequence has ended.", "TRIGGER_INPUTS_EXPIRED")
                selected = {**entry["selected"], "_expected_input_digests": self._prepared["digests"]}
            entry["committing"] = True

        # STOP can cancel this reservation while hardware admission is slow.
        # The predicate is checked under the Trigger admission lock before
        # publishing starting=True; STOP then sees either cancelled or starting.
        cancelled = lambda: entry["cancelled"]
        try:
            if override:
                action = self.trigger.start_totality_only(rig_id=rig_id, _admission_cancelled=cancelled)
                if not action:
                    raise TriggerValidationError("RIG is already starting.", "TRIGGER_STARTING")
                result = {"status": "started", "rig_id": rig_id, "action": action}
            else:
                if not self.trigger.start(rig_id=rig_id, selected=selected, _admission_cancelled=cancelled):
                    raise TriggerValidationError("RIG is already active.", "TRIGGER_ALREADY_RUNNING")
                result = {"status": "started", "rig_id": rig_id}
            with self._lock:
                if self._reservations.get(rig_id) is entry:
                    self._reservations.pop(rig_id)
            if not override:
                self.log("START accepted.", "success", "trigger", rig_id=rig_id)
            return result
        finally:
            with self._lock:
                entry["committing"] = False

    def release(self, payload):
        with self._lock:
            rig_id = payload.get("rig_id")
            if type(rig_id) is not int or not 1 <= rig_id <= 4:
                return {"status": "ok"}
            entry = self._reservations.get(rig_id)
            if entry and entry["token"] == payload.get("token"):
                if entry.get("committing"):
                    return {"status": "busy"}
                self._reservations.pop(rig_id)
                cancelled = entry["cancelled"]
                command = "OVERRIDE" if entry.get("override") else "START"
                message = f"{command} cancelled before handoff." if cancelled else str(payload.get("error") or f"{command} admission failed.")
                self._outcomes[str(rig_id)] = {"phase": "idle" if cancelled else "failed", "error": message}
                self.log(message, "warning" if cancelled else "error", "trigger", rig_id=rig_id)
            return {"status": "ok"}

    def stop(self, rig_id, force=False):
        if type(rig_id) is not int or not 1 <= rig_id <= 4:
            return {"status": "invalid_rig", "rig_id": rig_id}
        with self._lock:
            entry = self._reservations.get(rig_id)
            if entry:
                entry["cancelled"] = True
            if rig_id in self._stop_in_progress:
                return {"status": "stopping", "rig_id": rig_id, "still_running": True}
            self._stop_in_progress.add(rig_id)
        try:
            result = self.trigger.stop(rig_id=rig_id, force=force)
            if entry:
                return {"status": "stopping", "rig_id": rig_id, "still_running": True}
            return result
        finally:
            with self._lock:
                self._stop_in_progress.discard(rig_id)

    def stop_all(self):
        with self._lock:
            if self._stopping_all:
                return {"status": "stopping", "pending_rigs": [r for r in range(1, 5) if self.is_active_or_starting(r)]}
            self._stopping_all = True
            for entry in self._reservations.values():
                entry["cancelled"] = True
        try:
            def request_stop(rig_id):
                try:
                    return self.stop(rig_id)
                except Exception as exc:
                    self.log(f"STOP failed: {exc}", "error", "trigger", rig_id=rig_id)
                    return {"status": "error", "error": str(exc)}
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="trigger-stop") as pool:
                results = {str(r): value for r, value in zip(range(1, 5), pool.map(request_stop, range(1, 5)))}
            stop_audio = getattr(self.trigger, "stop_global_audio", None)
            if callable(stop_audio):
                stop_audio()
            with self._lock:
                pending = [r for r in range(1, 5) if self.is_active_or_starting(r)]
            return {"status": "stopping" if pending else "stopped", "pending_rigs": pending, "rigs": results}
        finally:
            with self._lock:
                self._stopping_all = False

    def run_camera_diagnostic(self, callback):
        from backend.generic_worker import BusyDeviceError
        from backend.runtime_interlock import TriggerActiveError
        if not self._lock.acquire(blocking=False):
            raise BusyDeviceError("Trigger admission is busy")
        try:
            if self.any_active_or_starting():
                raise TriggerActiveError("Trigger is running or starting")
            return self.trigger.run_camera_diagnostic(callback)
        finally:
            self._lock.release()

    def legacy_start(self, rig_id, callback):
        with self._lock:
            if type(rig_id) is not int or not 1 <= rig_id <= 4:
                raise TriggerValidationError("Invalid RIG.", "RIG_ID_INVALID")
            if self._stopping_all or rig_id in self._reservations or rig_id in self._stop_in_progress:
                raise TriggerValidationError("RIG admission busy.", "TRIGGER_ALREADY_RUNNING")
            self._outcomes.pop(str(rig_id), None)
            entry = {"token": uuid.uuid4().hex, "cancelled": False,
                     "expires": time.monotonic() + 600, "committing": True}
            self._reservations[rig_id] = entry
        try:
            return callback(lambda: entry["cancelled"])
        finally:
            with self._lock:
                if self._reservations.get(rig_id) is entry:
                    self._reservations.pop(rig_id)

    def clean(self):
        with self._lock, self.trigger._lock:
            self._idle()
            files = self._prune_generated()
            return {"status": "ok", "deleted": len(files), "files": files}
