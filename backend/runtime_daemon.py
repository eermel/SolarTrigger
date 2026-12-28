"""Autonomous SolarTrigger execution runtime.

This process is intentionally independent from Flask/Gunicorn. It owns the
camera workers, Camera IPC server and TriggerService so a portal restart cannot
interrupt an in-flight eclipse sequence.
"""

from __future__ import annotations

import argparse
from collections import OrderedDict, deque
from datetime import datetime, timezone
import json
import hmac
import secrets
import logging
import os
from pathlib import Path
import signal
import socket
import socketserver
import stat
import threading
import time
from typing import Any
import uuid

from backend import audio_service
from backend.eclipse_audio import EclipseAudioSupervisor
from backend.camera_ipc_server import CameraIpcServer
from backend.camera_worker_runtime import CameraWorkerRuntime
from backend.generic_worker import BusyDeviceError
from backend.rig_runtime import load_rig_configuration
from backend.runtime_paths import (
    CONFIGS_DIR,
    GENERATED_DIR,
    STATE_FILE,
    TODAY_ECLIPSE_FILE,
    ensure_var_layout,
)
from backend.runtime_rpc import (
    DEFAULT_RUNTIME_SOCKET,
    _from_wire,
    _to_wire,
)
from backend.state_store import StateStore
from backend.trigger_service import TriggerService, TriggerValidationError
from backend.reboot_recovery_clock import acquire_reboot_clock
from backend.trigger_operator import TriggerOperator
from backend.runtime_watchdog import RuntimeWatchdog
from backend.runtime_health import HostHealth, RuntimeHealthMonitor
from backend.trigger_run_journal import (
    TriggerRunJournal,
    TriggerRunJournalInvalid,
)


LOG = logging.getLogger("solartrigger-runtime")
_MAX_REQUEST_BYTES = 16 * 1024 * 1024
_RPC_IO_TIMEOUT_S = 30.0
_MAX_RPC_CONNECTIONS = 32
_RPC_SHUTDOWN_DRAIN_S = 5.0
_RPC_RESULT_CACHE_SIZE = 2048
_RPC_RESULT_TTL_S = 15 * 60.0

# Only operator-facing diagnostic/start-preflight calls are proxied through
# the portal. The real-time trigger uses CameraIpcServer directly through an
# explicit lease.
_ALLOWED_WORKER_METHODS = frozenset({
    "probe_info",
    "read_info",
    "test_photo_fast",
    "sync_datetime",
    "get_battery_level",
    "preflight",
})


class RuntimeLogJournal:
    """Bounded, sequenced log journal owned by the autonomous runtime."""

    def __init__(self, size: int = 2000):
        self._entries = deque(maxlen=max(1, int(size)))
        self._lock = threading.RLock()
        self._next_seq = 1

    def append(self, text, level="info", source="runtime", rig_id=None) -> dict:
        with self._lock:
            entry = {
                "seq": self._next_seq,
                "text": str(text),
                "level": str(level),
                "source": str(source),
                "timestamp": datetime.now(timezone.utc).strftime("%H:%M:%S"),
            }
            if rig_id is not None:
                entry["rig_id"] = int(rig_id)
            self._entries.append(entry)
            self._next_seq += 1
            return dict(entry)

    def read(self, after_seq: int = 0, limit: int = 500) -> dict:
        try:
            after_seq = int(after_seq)
            limit = int(limit)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid runtime log cursor") from exc
        if after_seq < 0:
            raise ValueError("runtime log cursor must be >= 0")
        if not 1 <= limit <= 2000:
            raise ValueError("runtime log limit must be between 1 and 2000")

        with self._lock:
            entries = list(self._entries)
            latest_seq = self._next_seq - 1
            oldest_seq = entries[0]["seq"] if entries else self._next_seq
            gap = bool(entries and after_seq and after_seq < oldest_seq - 1)
            selected = [
                dict(entry)
                for entry in entries
                if entry["seq"] > after_seq
            ][:limit]
        return {
            "entries": selected,
            "latest_seq": latest_seq,
            "oldest_seq": oldest_seq,
            "gap": gap,
        }


class RuntimeEventJournal:
    """Bounded, sequenced Socket.IO event journal owned by the runtime."""

    def __init__(self, size: int = 2000):
        self._entries = deque(maxlen=max(1, int(size)))
        self._lock = threading.RLock()
        self._next_seq = 1

    def append(self, event: str, payload: dict) -> dict:
        if not isinstance(event, str) or not event:
            raise ValueError("runtime event name is required")
        if not isinstance(payload, dict):
            raise ValueError("runtime event payload must be an object")
        with self._lock:
            entry = {
                "seq": self._next_seq,
                "event": event,
                "payload": dict(payload),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            self._entries.append(entry)
            self._next_seq += 1
            return dict(entry)

    def read(self, after_seq: int = 0, limit: int = 500) -> dict:
        try:
            after_seq = int(after_seq)
            limit = int(limit)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid runtime event cursor") from exc
        if after_seq < 0:
            raise ValueError("runtime event cursor must be >= 0")
        if not 1 <= limit <= 2000:
            raise ValueError("runtime event limit must be between 1 and 2000")

        with self._lock:
            entries = list(self._entries)
            latest_seq = self._next_seq - 1
            oldest_seq = entries[0]["seq"] if entries else self._next_seq
            gap = bool(entries and after_seq and after_seq < oldest_seq - 1)
            selected = [
                dict(entry)
                for entry in entries
                if entry["seq"] > after_seq
            ][:limit]
        return {
            "entries": selected,
            "latest_seq": latest_seq,
            "oldest_seq": oldest_seq,
            "gap": gap,
        }


class RuntimeController:
    """Own all hardware/runtime objects and dispatch a narrow RPC surface."""

    def __init__(
        self,
        project_root: Path | None = None,
        *,
        restore_recovery: bool = True,
        runtime_socket_path: str | os.PathLike[str] | None = None,
    ):
        self.project_root = (
            Path(project_root).resolve()
            if project_root is not None
            else Path(__file__).resolve().parents[1]
        )
        ensure_var_layout(self.project_root / "var")

        self.state_file = self.project_root / "var" / "state" / "state.json"
        self.started_utc = datetime.now(timezone.utc)
        self.runtime_id = uuid.uuid4().hex
        self.log_journal = RuntimeLogJournal()
        self.event_journal = RuntimeEventJournal()
        self.state = StateStore(self.state_file)
        persisted_gps = self.state.snapshot("gps") or {}
        # Remember the persisted GPS synchronization generation before clearing
        # boot-sensitive runtime state.  A new synchronization performed by the
        # portal must publish a different sync_time.  Comparing generations is
        # robust even when GPS corrects CLOCK_REALTIME backwards after boot.
        self._boot_gps_sync_marker = persisted_gps.get("sync_time")
        # A real runtime-service start corresponds to a new execution owner
        # (including machine boot). Never inherit a persisted "GPS synced"
        # assertion from a previous runtime instance.
        self.state.reset_boot_sensitive()
        self.run_journal = TriggerRunJournal(
            self.project_root / "var" / "state" / "trigger_state.json"
        )

        camera_ipc_dir = os.environ.get("SOLARTRIGGER_CAMERA_IPC_DIR")
        if not camera_ipc_dir:
            runtime_socket = (
                str(runtime_socket_path)
                if runtime_socket_path is not None
                else os.environ.get("SOLARTRIGGER_RUNTIME_SOCKET")
            )
            if runtime_socket:
                camera_ipc_dir = str(
                    Path(runtime_socket).parent / "camera-ipc"
                )

        ipc_factory = None
        if camera_ipc_dir:
            camera_ipc_path = Path(camera_ipc_dir)
            camera_ipc_path.mkdir(mode=0o750, parents=True, exist_ok=True)

            def ipc_factory(runtime, *, clock=None, log_fn=print):
                return CameraIpcServer(
                    runtime,
                    clock=clock,
                    endpoint_dir=camera_ipc_path,
                    socket_mode=0o660,
                    log_fn=log_fn,
                )

        self.camera_runtime = CameraWorkerRuntime(
            log_fn=self._runtime_log,
            ipc_server_factory=ipc_factory,
        )
        from backend.sony_characterization_job import SonyCharacterizationJob
        self.sony_characterization = SonyCharacterizationJob(self.camera_runtime)
        self.sony_characterization.set_notify_fn(lambda: self._runtime_emit('sony_characterization_changed', {}))
        self._failure_audio_lock = threading.Lock()
        # Separate nonblocking admission from the playback lock. A failure
        # alarm already queued or playing covers simultaneous RIG failures.
        self._failure_alarm_active = threading.Lock()
        self._audio_initialized = False
        self.eclipse_audio = EclipseAudioSupervisor(self._play_scheduled_audio, self._runtime_audio_log)
        self.trigger = TriggerService(
            self.state,
            self.project_root / "scripts" / "eclipse_trigger.py",
            self.project_root / "var" / "generated" / "todayeclipse.json",
            self.project_root / "var" / "generated",
            log_fn=self._runtime_log,
            emit_fn=self._runtime_emit,
            product_configs_dir=self.project_root / "configs",
            camera_runtime=self.camera_runtime,
            rig_config_loader=load_rig_configuration,
            run_journal=self.run_journal,
            failure_alert_fn=self._trigger_failure_alert,
            audio_supervisor=self.eclipse_audio,
        )
        self.trigger_operator = TriggerOperator(self.trigger, self._runtime_log)
        self._shutdown_lock = threading.Lock()
        self._shutdown = False
        # Sessions created through portal RPC are diagnostic/validation leases.
        # TriggerService opens its own local leases and is never included here.
        self._portal_camera_sessions: set[str] = set()
        self._portal_camera_sessions_lock = threading.RLock()
        if restore_recovery:
            self._restore_trigger_journal_state()

    def announce_ready(self):
        """Play one best-effort local tone once the runtime is operational.

        A recovered in-flight Trigger takes precedence over the boot tone: never
        inject an unrelated sound into an eclipse sequence after a service
        restart.  Audio failure is observability-only and cannot make startup
        fail.
        """
        if self.trigger.any_active_or_starting():
            self._runtime_log(
                "Runtime ready tone skipped because a Trigger is active.",
                "info",
                "audio",
            )
            return False

        def _play():
            try:
                with self._failure_audio_lock:
                    self._ensure_runtime_audio()
                    audio_service.play("boot_ready.wav")
            except Exception as exc:
                self._runtime_log(
                    "Runtime ready tone failed: "
                    f"{type(exc).__name__}: {exc}",
                    "warning",
                    "audio",
                )

        threading.Thread(
            target=_play,
            name="runtime-ready-tone",
            daemon=True,
        ).start()
        return True

    def _runtime_audio_log(self, message):
        if message.startswith("TRIGGER_AUDIO "):
            self._runtime_emit("audio_play", {"filename": message[len("TRIGGER_AUDIO "):],
                                              "source": "trigger", "rig_id": None})
        self._runtime_log(message, "warning" if message.startswith(("WARNING", "ERROR")) else "info", "audio")

    def _ensure_runtime_audio(self):
        # Caller holds the audio-only lock. Capture and scheduler threads never
        # acquire this lock, even if the sound device hangs.
        if not getattr(self, "_audio_initialized", False):
            audio_service.init(self._runtime_audio_log, driver="alsa")
            audio_service.set_sounds_dir(self.project_root / "Sounds")
            self._audio_initialized = bool(audio_service.SOUNDS_ENABLED)

    def _play_scheduled_audio(self, filename, stopped):
        with self._failure_audio_lock:
            if stopped.is_set():
                return
            self._ensure_runtime_audio()
            audio_service.play(filename, cancelled=stopped)

    def _trigger_failure_alert(self, rig_id, code, detail):
        """Coalesce concurrent failure alarms without blocking camera work."""
        if not self._failure_alarm_active.acquire(blocking=False):
            return False

        def _play():
            try:
                for _ in range(3):
                    with self._failure_audio_lock:
                        self._ensure_runtime_audio()
                        audio_service.play("contact.wav")
            except Exception as exc:
                self._runtime_audio_log(f"WARNING failure audio: {exc}")
            finally:
                self._failure_alarm_active.release()

        try:
            threading.Thread(
                target=_play,
                name="trigger-failure-audio",
                daemon=True,
            ).start()
        except BaseException:
            self._failure_alarm_active.release()
            raise
        return True

    def _publish_recovery_journal_invalid(self, exc):
        detail = (
            "trigger recovery journal is invalid or unreadable; "
            f"automatic recovery is disabled: {exc}"
        )
        self._runtime_log(
            detail,
            "critical",
            "trigger",
        )
        for rig_id in range(1, 5):
            self.trigger.publish_external_failure(
                rig_id,
                "RECOVERY_JOURNAL_INVALID",
                detail,
            )

    def _restore_trigger_journal_state(self):
        try:
            failed_entries = self.run_journal.failed_entries()
        except TriggerRunJournalInvalid as exc:
            self._publish_recovery_journal_invalid(exc)
            return

        for entry in failed_entries:
            try:
                rig_id = int(entry.get("rig_id", 0) or 0)
            except (TypeError, ValueError):
                continue
            if not 1 <= rig_id <= 4:
                continue
            code = entry.get("failure_code") or "TRIGGER_FAILED"
            detail = entry.get("detail") or "previous trigger run failed"
            self.trigger.publish_external_failure(
                rig_id,
                code,
                detail,
                exit_code=entry.get("exit_code"),
            )

        self._recover_active_trigger_runs()

    def _recover_active_trigger_runs(self):
        # Same-boot restarts reuse the original monotonic clock. A new
        # boot needs fresh UTC evidence and an atomic new anchor.
        current_boot = self.run_journal.boot_id
        try:
            active_entries = self.run_journal.active_entries()
        except TriggerRunJournalInvalid as exc:
            self._publish_recovery_journal_invalid(exc)
            return

        proof = None
        proof_attempted = False
        cancelled = getattr(self, "_startup_recovery_cancelled", None)

        def fail(entry, code, detail):
            rig_id = entry["rig_id"]
            finished = self.run_journal.finish(
                rig_id=rig_id, run_id=entry["run_id"], status="failed",
                failure_code=code, detail=detail, active_only=True,
            )
            if finished is not None:
                self.trigger.publish_external_failure(rig_id, code, detail)
            else:
                # The admission path may already have finalized START_FAILED.
                # Publish that exact failure, never an old STOP or newer run.
                existing = self.run_journal.snapshot()["rigs"].get(str(rig_id), {})
                if existing.get("run_id") == entry["run_id"] and existing.get("status") == "failed":
                    self.trigger.publish_external_failure(
                        rig_id, existing.get("failure_code") or code,
                        existing.get("detail") or detail,
                    )

        # Recover same-boot rigs first so GPS acquisition for another RIG
        # cannot delay a still-valid monotonic clock.
        for entry in sorted(active_entries, key=lambda e: e.get("boot_id") != current_boot):
            rig_id = int(entry.get("rig_id", 0) or 0)
            run_id = entry.get("run_id")
            if not 1 <= rig_id <= 4 or not isinstance(run_id, str):
                continue
            if cancelled is not None and cancelled():
                self.run_journal.note_stop_intent(rig_id=rig_id, run_id=run_id)
                continue
            cross_boot = entry.get("boot_id") != current_boot or not current_boot
            if cross_boot and (
                not current_boot or not entry.get("boot_id")
                or not isinstance(entry.get("clock_anchor"), dict)
                or entry["clock_anchor"].get("boot_id") != entry["boot_id"]
                or not entry.get("snapshot_id") or not entry.get("input_fingerprints")
            ):
                fail(entry, "RUNTIME_REBOOT_DURING_RUN",
                     "No verifiable original boot, clock or frozen schedule; reboot recovery forbidden.")
                continue
            if entry.get("mode") not in {"real", "totality_override"}:
                fail(entry, "RECOVERY_MODE_UNSAFE", "Non-real trigger modes are never automatically recovered.")
                continue
            try:
                if cross_boot:
                    if not proof_attempted:
                        proof_attempted = True
                        self._runtime_log("Reboot recovery: waiting for fresh local GPS UTC.", "warning", "trigger")
                        proof = acquire_reboot_clock(**({"cancelled": cancelled} if cancelled is not None else {}))
                    if cancelled is not None and cancelled():
                        self.run_journal.note_stop_intent(rig_id=rig_id, run_id=run_id)
                        continue
                    if proof is None:
                        raise TriggerValidationError(
                            "No fresh GPS UTC within the recovery acquisition budget.",
                            "RECOVERY_CLOCK_UNVERIFIED",
                        )
                    anchor = self.trigger.prepare_reboot_recovery(entry, proof)
                    claimed = self.run_journal.claim_reboot_recovery(
                        rig_id=rig_id, run_id=run_id,
                        previous_boot=entry["boot_id"],
                        previous_anchor=entry["clock_anchor"], new_anchor=anchor,
                    )
                else:
                    claimed = self.run_journal.claim_runtime_recovery(rig_id=rig_id, run_id=run_id)
                if claimed is None:
                    continue
                if cancelled is not None and cancelled():
                    self.run_journal.note_stop_intent(rig_id=rig_id, run_id=run_id)
                    continue
                self._runtime_log(
                    f"RIG {rig_id}: {'new-boot GPS' if cross_boot else 'same-boot'} runtime recovery claimed.",
                    "warning", "trigger", rig_id=rig_id,
                )
                result = self.trigger.recover_persisted_run(claimed)
                if result not in (True, "started"):
                    raise RuntimeError("trigger recovery refused start")
            except Exception as exc:
                detail = f"runtime recovery failed: {type(exc).__name__}: {exc}"
                fail(entry, getattr(exc, "code", "RUNTIME_RECOVERY_FAILED"), detail)

    def _runtime_log(self, text, level="info", source="runtime", rig_id=None):
        self.log_journal.append(text, level, source, rig_id)
        numeric = {
            "debug": logging.DEBUG,
            "info": logging.INFO,
            "success": logging.INFO,
            "warning": logging.WARNING,
            "error": logging.ERROR,
            "critical": logging.CRITICAL,
        }.get(str(level).lower(), logging.INFO)
        prefix = f"[{source}]"
        if rig_id is not None:
            prefix += f"[RIG {rig_id}]"
        LOG.log(numeric, "%s %s", prefix, text)

    def _runtime_emit(self, event, payload):
        """Record UI events without making capture depend on the portal."""
        try:
            self.event_journal.append(str(event), dict(payload or {}))
        except Exception:
            LOG.exception("Unable to journal runtime event %r", event)

    def _refresh_persisted_state(self) -> None:
        """Refresh portal-owned persisted inputs without touching live Trigger state.

        GPS synchronization is boot-sensitive. StateStore persists the last GPS
        record for diagnostics, but a new autonomous runtime must not trust a
        "synced" flag written by an earlier runtime/boot.  Detect a synchronization
        generation change instead of comparing wall-clock timestamps, because
        correcting the Pi clock backwards is a valid GPS operation.
        """
        fresh = StateStore(self.state_file)
        for key in StateStore.PERSISTED_KEYS:
            if key == "trigger":
                continue
            value = fresh.get(key)
            if value is None:
                continue

            if key == "gps" and isinstance(value, dict):
                raw_sync_time = value.get("sync_time")
                boot_marker = getattr(
                    self,
                    "_boot_gps_sync_marker",
                    None,
                )
                current_runtime_sync = bool(
                    value.get("synced")
                    and isinstance(raw_sync_time, str)
                    and raw_sync_time.strip()
                    and raw_sync_time != boot_marker
                )

                if not current_runtime_sync:
                    previous = self.state.snapshot("gps") or {}
                    value["synced"] = bool(previous.get("synced"))
                    value["sync_time"] = previous.get("sync_time")
                    value["gps_sync_running"] = False

            self.state.set(key, value, persist=False)

    def _trigger_snapshot(self) -> dict:
        trigger = self.state.snapshot("trigger") or {}
        rigs = trigger.setdefault("rigs", {})
        any_active = False

        active_inputs_fn = getattr(self.trigger, "active_inputs_snapshot", None)
        active_inputs = active_inputs_fn() if callable(active_inputs_fn) else {}

        for rig_id in range(1, 5):
            key = str(rig_id)
            rig_state = rigs.setdefault(
                key,
                {
                    "running": False,
                    "phase": "idle",
                    "mode": None,
                    "speed": None,
                },
            )
            rig_state["inputs"] = active_inputs.get(key, {})
            active = self.trigger.is_active_or_starting(rig_id)
            operator = getattr(self, "trigger_operator", None)
            if operator is not None:
                reservation = operator.reservation_phase(rig_id)
                if reservation:
                    active = True
                    rig_state.update(running=True, phase=reservation)
            if active:
                any_active = True
                # The private starting window precedes state publication.
                if not rig_state.get("running"):
                    rig_state["running"] = True
                    if rig_state.get("phase") in (None, "idle"):
                        rig_state["phase"] = "starting"

        trigger["running"] = any_active
        if not any_active and trigger.get("phase") not in (None, "idle"):
            trigger["phase"] = "idle"
        return trigger

    def _worker(self, rig_id: Any):
        if (
            not isinstance(rig_id, int)
            or isinstance(rig_id, bool)
            or not 1 <= rig_id <= 4
        ):
            raise ValueError("rig_id must be an integer from 1 to 4")
        worker = self.camera_runtime.get_for_rig(rig_id)
        if worker is None:
            raise RuntimeError(f"camera worker unavailable for RIG {rig_id}")
        return worker

    def dispatch(self, operation: str, payload: dict):
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")

        if operation == "ping":
            return {
                "status": "ok",
                "pid": os.getpid(),
                "trigger": self._trigger_snapshot(),
            }

        if operation == "trigger.status":
            # A portal may restart independently from this runtime. Refresh
            # persisted operator-owned state here so a GPS sync performed
            # during this runtime lifetime is restored after Gunicorn restart.
            # _refresh_persisted_state() preserves live Trigger state and
            # rejects GPS sync timestamps from an older runtime/boot.
            self._refresh_persisted_state()
            return {
                "pid": os.getpid(),
                "trigger": self._trigger_snapshot(),
                "gps": self.state.snapshot("gps"),
            }

        if operation == "logs.read":
            result = self.log_journal.read(
                payload.get("after_seq", 0),
                payload.get("limit", 500),
            )
            result["runtime_id"] = self.runtime_id
            return result

        if operation == "events.read":
            result = self.event_journal.read(
                payload.get("after_seq", 0),
                payload.get("limit", 500),
            )
            result["runtime_id"] = self.runtime_id
            return result

        if operation == "relay.read":
            limit = payload.get("limit", 500)
            return {
                "runtime_id": self.runtime_id,
                "logs": self.log_journal.read(
                    payload.get("log_after_seq", 0),
                    limit,
                ),
                "events": self.event_journal.read(
                    payload.get("event_after_seq", 0),
                    limit,
                ),
            }

        operator = getattr(self, "trigger_operator", None)
        if operation.startswith("trigger.operator."):
            if operator is None:
                raise RuntimeError("Trigger operator unavailable")
            action = operation.rsplit(".", 1)[1]
            if action == "status":
                self._refresh_persisted_state()
                return {**operator.snapshot(), "trigger": self._trigger_snapshot(),
                        "gps": self.state.snapshot("gps")}
            if action == "apply":
                return operator.apply(payload)
            if action == "reserve":
                self._refresh_persisted_state()
                return operator.reserve(payload)
            if action == "reserve_override":
                return operator.reserve_override(payload)
            if action == "check":
                return operator.check(payload)
            if action == "commit":
                self._refresh_persisted_state()
                return operator.commit(payload)
            if action == "release":
                return operator.release(payload)
            if action == "clean":
                return operator.clean()
            if action == "stop_all":
                return operator.stop_all()
            raise ValueError("Invalid Trigger operator action")

        if operation == "trigger.is_active_or_starting":
            return (operator or self.trigger).is_active_or_starting(payload.get("rig_id"))

        if operation == "trigger.any_active_or_starting":
            return (operator or self.trigger).any_active_or_starting()

        if operation == "trigger.start":
            self._refresh_persisted_state()
            rig_id = payload.get("rig_id", 1)
            def run(cancelled=None):
                return self.trigger.start(
                    rig_id=rig_id,
                    simulate=payload.get("simulate", False),
                    speed=payload.get("speed", 60.0),
                    dry_run=payload.get("dry_run", False),
                    selected=payload.get("selected"),
                    **({"_admission_cancelled": cancelled} if cancelled is not None else {}),
                )
            return operator.legacy_start(rig_id, run) if operator else run()

        if operation == "trigger.totality_only":
            self._refresh_persisted_state()
            rig_id = payload.get("rig_id", 1)
            def run(cancelled=None):
                return self.trigger.start_totality_only(rig_id=rig_id,
                    **({"_admission_cancelled": cancelled} if cancelled is not None else {}))
            return operator.legacy_start(rig_id, run) if operator else run()

        if operation == "trigger.override_totality":
            return self.trigger.override_totality(
                rig_id=payload.get("rig_id", 1)
            )

        if operation == "trigger.stop":
            force = payload.get("force", False)
            if not isinstance(force, bool):
                raise ValueError("force must be boolean")
            return (operator or self.trigger).stop(
                rig_id=payload.get("rig_id", 1),
                force=force,
            )

        if operation == "camera.community.references":
            # The runtime can read owner-only characterization files. Only
            # sanitized review data crosses RPC; no device operations here.
            if set(payload) not in ({"action"}, {"action", "id"}):
                raise ValueError("Invalid community request")
            if ((operator or self.trigger).any_active_or_starting()
                    or self.sony_characterization.snapshot().get("running")):
                raise RuntimeError("Camera community requires idle runtime")
            action = payload.get("action")
            if action == "idle":
                return True
            from backend.camera_community import catalog, catalog_entries
            docs = catalog()
            if action == "list":
                return catalog_entries(docs)
            if action == "get" and isinstance(payload.get("id"), str):
                return docs.get(payload["id"])
            raise ValueError("Invalid community action")

        if operation.startswith('camera.sony_characterization.'):
            action = operation.rsplit('.', 1)[-1]
            job = self.sony_characterization
            if action == 'status' and not payload:
                return {**job.snapshot(), 'candidates': self.camera_runtime.sony_characterization_candidates()}
            if action == 'start' and set(payload) in ({'locator', 'replace_existing'}, {'locator', 'replace_existing', 'validate_reference'}):
                if not isinstance(payload['locator'], str) or type(payload['replace_existing']) is not bool or type(payload.get('validate_reference', False)) is not bool or (payload['replace_existing'] and payload.get('validate_reference')):
                    raise ValueError('Invalid characterization request')
                def start():
                    from backend.system_maintenance import maintenance_helper_running
                    if maintenance_helper_running():
                        raise RuntimeError('System maintenance active')
                    job.start(payload['locator'], replace_existing=payload['replace_existing'],
                              validate_reference=payload.get('validate_reference', False))
                (operator or self.trigger).run_camera_diagnostic(start)
                return {'status': 'started'}
            if action == 'answer' and set(payload) == {'question_id', 'answer'}:
                job.respond(payload['question_id'], payload['answer'])
                return {'status': 'accepted'}
            if action == 'cancel' and set(payload) == {'job_id'}:
                with job.condition:
                    if not job.running or job.job_id != payload['job_id']:
                        raise ValueError('Stale characterization job')
                    job.cancel()
                return {'status': 'cancelling'}
            raise ValueError('Invalid characterization operation')

        if operation in {"sony.list", "sony.status", "sony.discover", "sony.register", "sony.delete"}:
            from backend.sony_registry_operations import operate
            from backend.sony_camera_registry import SonyRegistryError
            from backend.sony_sdk_client import SonyBridgeError
            from backend.runtime_interlock import TriggerActiveError
            try:
                return operate(operation.split(".", 1)[1], payload,
                               trigger_busy=lambda: ((operator or self.trigger).any_active_or_starting() or self.camera_runtime.sony_characterization_running()),
                               config_loader=load_rig_configuration, runtime=self.camera_runtime)
            except (SonyRegistryError, SonyBridgeError, TriggerActiveError):
                raise
            except ValueError:
                raise ValueError("Invalid Sony request") from None
            except Exception:
                raise SonyRegistryError("SONY_OPERATION_FAILED") from None

        if operation == "camera.sony_optics_refresh":
            from backend.lens_discovery import refresh_sony_optics
            from backend.sony_registry_operations import _persist_rig_config
            if set(payload) != {"rig_id", "mac_address"}:
                raise ValueError("Invalid optics request")
            return refresh_sony_optics(
                self.camera_runtime, payload["rig_id"], payload["mac_address"],
                load_config=load_rig_configuration, save_config=_persist_rig_config,
                trigger_busy=(operator or self.trigger).any_active_or_starting,
                commit_guard=(operator or self.trigger).run_camera_diagnostic,
            )

        if operation == "camera.sony_optics_refresh_all":
            from backend.lens_discovery import refresh_auto_sony_optics
            from backend.sony_registry_operations import _persist_rig_config
            if payload:
                raise ValueError("Invalid optics refresh request")
            return refresh_auto_sony_optics(
                self.camera_runtime, load_config=load_rig_configuration,
                save_config=_persist_rig_config, trigger_busy=(operator or self.trigger).any_active_or_starting,
                commit_guard=(operator or self.trigger).run_camera_diagnostic,
            )

        if operation == "camera.usb_optics_refresh":
            from backend.lens_discovery import refresh_usb_optics
            from backend.sony_registry_operations import _persist_rig_config
            if set(payload) not in ({"rig_id"}, {"rig_id", "select_auto"}) or type(payload.get("select_auto", True)) is not bool:
                raise ValueError("Invalid optics request")
            return refresh_usb_optics(
                self.camera_runtime, payload["rig_id"], select_auto=payload.get("select_auto", True), load_config=load_rig_configuration,
                save_config=_persist_rig_config, trigger_busy=(operator or self.trigger).any_active_or_starting,
                commit_guard=(operator or self.trigger).run_camera_diagnostic,
            )

        if operation == "mount.provision_unowned":
            from backend.device_inventory import provision_unowned_indi_mounts
            paths = payload.get("excluded_serial_paths")
            if set(payload) != {"excluded_serial_paths"} or not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
                raise ValueError("Invalid INDI provisioning request")
            return (operator or self.trigger).run_camera_diagnostic(
                lambda: provision_unowned_indi_mounts(load_rig_configuration(), paths))

        if operation == "camera.reconcile":
            config = payload.get("config")
            if not isinstance(config, dict):
                raise ValueError("camera.reconcile requires a configuration object")
            self.camera_runtime.reconcile_registered(config)
            return None

        if operation == "camera.release_idle_workers":
            self.camera_runtime.release_idle_workers()
            return None

        if operation == "camera.worker_exists":
            rig_id = payload.get("rig_id")
            if (
                not isinstance(rig_id, int)
                or isinstance(rig_id, bool)
                or not 1 <= rig_id <= 4
            ):
                return False
            return self.camera_runtime.get_for_rig(rig_id) is not None

        if operation == "camera.usb_maintenance":
            if set(payload) != {"rig_id", "binding"}:
                raise ValueError("Invalid USB maintenance request")
            return (operator or self.trigger).run_camera_diagnostic(lambda: self.camera_runtime.usb_maintenance(
                payload["rig_id"], payload["binding"], config_loader=load_rig_configuration,
                trigger_busy=(operator or self.trigger).any_active_or_starting,
            ))

        if operation == "camera.sony_maintenance":
            if set(payload) != {"rig_id", "mac_address", "action"} or payload["action"] not in ("apply", "sync"):
                raise ValueError("Invalid Sony maintenance request")
            return (operator or self.trigger).run_camera_diagnostic(lambda: self.camera_runtime.sony_maintenance(
                payload["rig_id"], payload["mac_address"], payload["action"],
                gps=lambda: self.state.snapshot("gps") or {}, config_loader=load_rig_configuration,
                trigger_busy=(operator or self.trigger).any_active_or_starting,
            ))

        if operation == "camera.sony_test_photo":
            if set(payload) != {"rig_id", "mac_address", "speed"}:
                raise ValueError("Invalid Sony diagnostic request")
            if not isinstance(payload["speed"], str):
                raise ValueError("Invalid exposure speed")
            return (operator or self.trigger).run_camera_diagnostic(lambda: self.camera_runtime.sony_test_photo(
                payload["rig_id"], payload["mac_address"], payload["speed"],
                trigger_busy=(operator or self.trigger).any_active_or_starting,
            ))

        if operation == "camera.worker_call":
            method = payload.get("method")
            if method not in _ALLOWED_WORKER_METHODS:
                raise ValueError(f"camera worker method is not exposed: {method}")
            worker = self._worker(payload.get("rig_id"))
            if method == "test_photo_fast" and self.camera_runtime.is_sony_wifi_rig(payload.get("rig_id")):
                raise ValueError("Sony diagnostics require identity-bound admission")
            args = payload.get("args") or []
            kwargs = payload.get("kwargs") or {}
            if not isinstance(args, list) or not isinstance(kwargs, dict):
                raise ValueError("invalid camera worker arguments")
            if (method in {'test_photo_fast', 'sync_datetime', 'preflight'}
                    or (method == 'probe_info' and self.camera_runtime.is_sony_wifi_rig(payload.get("rig_id")))):
                return self.camera_runtime.run_portal_camera_mutation(
                    lambda: getattr(worker, method)(*args, **kwargs),
                    rig_id=payload["rig_id"], worker=worker)
            return getattr(worker, method)(*args, **kwargs)

        if operation == "camera.policy_config":
            return self.camera_runtime.get_policy_config_for_rig(
                payload.get("rig_id")
            )

        if operation == "camera.active_rig_ids":
            return list(self.camera_runtime.active_camera_rig_ids())

        if operation == "camera.open_ipc_session":
            rig_ids = payload.get("rig_ids")
            session = self.camera_runtime.open_ipc_session(rig_ids)
            with self._portal_camera_sessions_lock:
                self._portal_camera_sessions.add(session.session_id)
            return {
                "socket_path": session.socket_path,
                "session_id": session.session_id,
            }

        if operation == "camera.close_ipc_session":
            session_id = str(payload.get("session_id") or "")
            self.camera_runtime.close_ipc_session(session_id)
            with self._portal_camera_sessions_lock:
                self._portal_camera_sessions.discard(session_id)
            return None

        if operation == "camera.revoke_portal_sessions":
            with self._portal_camera_sessions_lock:
                session_ids = tuple(self._portal_camera_sessions)
            errors = []
            for session_id in session_ids:
                try:
                    self.camera_runtime.close_ipc_session(session_id)
                except Exception as exc:
                    errors.append(f"{session_id}: {exc}")
                finally:
                    with self._portal_camera_sessions_lock:
                        self._portal_camera_sessions.discard(session_id)
            if errors:
                raise RuntimeError(
                    "unable to revoke all portal camera sessions: "
                    + " | ".join(errors)
                )
            return len(session_ids)

        raise ValueError(f"unknown runtime operation: {operation}")

    def shutdown(self) -> None:
        """Gracefully stop Trigger children before releasing camera ownership.

        Shutdown is serialized and retryable.  A partial cleanup must never
        mark the controller permanently shut down, otherwise surviving Trigger
        or camera owners could no longer be cleaned up by a later retry.
        """

        with self._shutdown_lock:
            if self._shutdown:
                return

            stop_audio = getattr(self.trigger, "stop_global_audio", None)
            if callable(stop_audio):
                stop_audio()
            stop_errors: dict[int, str] = {}
            stop_threads: dict[int, threading.Thread] = {}

            def stop_rig(rig_id: int) -> None:
                try:
                    self.trigger.stop(rig_id=rig_id, force=True)
                except BaseException as exc:
                    stop_errors[rig_id] = (
                        f"{type(exc).__name__}: {exc}"
                    )

            for rig_id in range(1, 5):
                if not self.trigger.is_active_or_starting(rig_id):
                    continue
                try:
                    thread = threading.Thread(
                        target=stop_rig,
                        args=(rig_id,),
                        name=f"runtime-stop-rig-{rig_id}",
                        daemon=True,
                    )
                    thread.start()
                except BaseException as exc:
                    stop_errors[rig_id] = (
                        "shutdown worker failed to start: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    continue
                stop_threads[rig_id] = thread

            for thread in stop_threads.values():
                thread.join(timeout=5.0)

            failures = [
                f"RIG {rig_id}: FORCE STOP worker failed to start: {detail}"
                for rig_id, detail in stop_errors.items()
                if rig_id not in stop_threads
            ]
            for rig_id, thread in stop_threads.items():
                if thread.is_alive():
                    failures.append(
                        f"RIG {rig_id}: FORCE STOP did not return within 5 s"
                    )
                    continue
                if rig_id in stop_errors:
                    failures.append(
                        f"RIG {rig_id}: FORCE STOP failed: "
                        f"{stop_errors[rig_id]}"
                    )
                    continue
                try:
                    if self.trigger.is_active_or_starting(rig_id):
                        failures.append(
                            f"RIG {rig_id}: Trigger still owns runtime state "
                            "after FORCE STOP"
                        )
                except BaseException as exc:
                    failures.append(
                        f"RIG {rig_id}: unable to verify Trigger shutdown: "
                        f"{type(exc).__name__}: {exc}"
                    )

            if failures:
                raise RuntimeError(
                    "runtime shutdown could not release Trigger ownership ("
                    + "; ".join(failures)
                    + ")"
                )

            if callable(stop_audio):
                stop_audio()

            # CameraWorkerRuntime.shutdown() is itself retryable and preserves
            # references to any child which survives bounded termination.
            characterization = getattr(self, "sony_characterization", None)
            if characterization is not None:
                characterization.shutdown()
            self.camera_runtime.shutdown()
            self._shutdown = True


def _runtime_rpc_error_response(exc: BaseException, *, request_id=None) -> dict:
    code = getattr(exc, "code", None)
    response = {
        "ok": False,
        "error": {
            "type": type(exc).__name__,
            "message": str(exc),
            "code": code,
        },
    }
    if request_id is not None:
        response["request_id"] = str(request_id)
    return response


class _RuntimeRequestHandler(socketserver.StreamRequestHandler):
    def setup(self):
        self.request.settimeout(self.server.io_timeout_s)
        super().setup()

    def handle(self):
        try:
            line = self.rfile.readline(_MAX_REQUEST_BYTES + 1)
        except socket.timeout:
            return

        if not line:
            return
        if len(line) > _MAX_REQUEST_BYTES:
            self._write_error(
                ValueError("runtime request exceeds size limit")
            )
            return

        request_id = None
        try:
            request = json.loads(line.decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("runtime request must be an object")
            request_id = request.get("request_id")
            operation = request.get("operation")
            if not isinstance(operation, str) or not operation:
                raise ValueError("runtime operation is required")
            payload = _from_wire(request.get("payload") or {})
            response = self.server.execute_rpc(
                request_id,
                operation,
                payload,
            )
        except BaseException as exc:
            LOG.exception("RPC operation failed")
            response = _runtime_rpc_error_response(
                exc,
                request_id=request_id,
            )

        encoded = (
            json.dumps(response, separators=(",", ":"), ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
        try:
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
            pass

    def _write_error(self, exc: BaseException):
        encoded = (
            json.dumps(
                _runtime_rpc_error_response(exc),
                separators=(",", ":"),
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        try:
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
            pass


class RuntimeUnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = _MAX_RPC_CONNECTIONS

    @staticmethod
    def _prepare_socket_path(path: Path) -> None:
        """Remove only a stale socket owned by this runtime UID.

        Never unlink a live endpoint, symlink, regular file, or socket owned by
        another UID. A second runtime must fail closed instead of making the
        first runtime unreachable while it may still own trigger/camera state.
        """

        try:
            original = path.lstat()
        except FileNotFoundError:
            return

        if stat.S_ISLNK(original.st_mode) or not stat.S_ISSOCK(original.st_mode):
            raise RuntimeError(
                f"unsafe runtime endpoint at {path}: existing path is not a socket"
            )
        if original.st_uid != os.getuid():
            raise RuntimeError(
                f"unsafe runtime endpoint at {path}: socket is owned by another UID"
            )

        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.1)
            probe.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            # The endpoint looked stale when probed. Re-check inode/ownership
            # immediately before unlinking so a concurrent replacement cannot
            # be deleted by this process.
            try:
                current = path.lstat()
            except FileNotFoundError:
                return
            if (
                current.st_dev != original.st_dev
                or current.st_ino != original.st_ino
                or stat.S_ISLNK(current.st_mode)
                or not stat.S_ISSOCK(current.st_mode)
                or current.st_uid != os.getuid()
            ):
                raise RuntimeError(
                    f"runtime endpoint changed while checking staleness: {path}"
                )
            path.unlink()
        except socket.timeout as exc:
            raise RuntimeError(
                f"runtime endpoint probe timed out; refusing to replace {path}"
            ) from exc
        except OSError as exc:
            raise RuntimeError(
                f"unable to verify existing runtime endpoint {path}: {exc}"
            ) from exc
        else:
            raise RuntimeError(
                f"runtime endpoint is already active: {path}"
            )
        finally:
            probe.close()

    def __init__(
        self,
        socket_path: str,
        controller: RuntimeController | None,
        *,
        max_connections: int = _MAX_RPC_CONNECTIONS,
        io_timeout_s: float = _RPC_IO_TIMEOUT_S,
    ):
        self.controller = controller
        self.io_timeout_s = max(0.001, float(io_timeout_s))
        self._connection_slots = threading.BoundedSemaphore(
            max(1, int(max_connections))
        )
        self._request_state = threading.Condition()
        self._closing = False
        self._active_requests: set[socket.socket] = set()
        self._rpc_result_condition = threading.Condition()
        self._rpc_results = OrderedDict()
        path = Path(socket_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._prepare_socket_path(path)

        super().__init__(str(path), _RuntimeRequestHandler)
        self.socket_path = path
        bound = path.lstat()
        self._socket_identity = (
            bound.st_dev,
            bound.st_ino,
            bound.st_uid,
        )
        try:
            os.chmod(path, 0o660)
            socket_group = os.environ.get("SOLARTRIGGER_RUNTIME_SOCKET_GROUP")
            if socket_group:
                import grp
                try:
                    gid = grp.getgrnam(socket_group).gr_gid
                except KeyError as exc:
                    raise RuntimeError(
                        f"runtime socket group does not exist: {socket_group}"
                    ) from exc
                os.chown(path, -1, gid)
        except BaseException:
            self.server_close()
            raise

    _signature_key = secrets.token_bytes(32)

    @staticmethod
    def _rpc_signature(operation: str, payload: dict) -> str:
        encoded = json.dumps(
            {
                "operation": operation,
                "payload": _to_wire(payload),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hmac.digest(RuntimeUnixServer._signature_key, encoded, "sha256").hex()

    def _prune_rpc_results_locked(self) -> None:
        now = time.monotonic()
        stale = [
            request_id
            for request_id, entry in self._rpc_results.items()
            if entry.get("state") == "done"
            and now - float(entry.get("finished", now)) > _RPC_RESULT_TTL_S
        ]
        for request_id in stale:
            self._rpc_results.pop(request_id, None)

        if len(self._rpc_results) <= _RPC_RESULT_CACHE_SIZE:
            return

        for request_id in tuple(self._rpc_results):
            if len(self._rpc_results) <= _RPC_RESULT_CACHE_SIZE:
                break
            entry = self._rpc_results.get(request_id) or {}
            if entry.get("state") == "done":
                self._rpc_results.pop(request_id, None)

    def execute_rpc(self, request_id, operation: str, payload: dict) -> dict:
        """Execute each identified RPC at most once per runtime generation."""

        # Backward-compatible path for a raw legacy client.  Current
        # RuntimeClient always supplies request_id and receives replay safety.
        if request_id is None:
            controller = self.controller
            if controller is None:
                raise RuntimeError("runtime controller is not initialized")
            try:
                result = controller.dispatch(operation, payload)
                return {
                    "ok": True,
                    "result": _to_wire(result),
                }
            except BaseException as exc:
                return _runtime_rpc_error_response(exc)

        if (
            not isinstance(request_id, str)
            or not request_id
            or len(request_id) > 128
            or any(
                not (char.isalnum() or char in "-_.:")
                for char in request_id
            )
        ):
            raise ValueError("invalid runtime request_id")

        signature = self._rpc_signature(operation, payload)
        deadline = time.monotonic() + max(1.0, self.io_timeout_s)

        with self._rpc_result_condition:
            self._prune_rpc_results_locked()
            entry = self._rpc_results.get(request_id)
            if entry is not None:
                if entry.get("signature") != signature:
                    raise ValueError(
                        "runtime request_id was reused for a different request"
                    )
                while entry.get("state") == "running":
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        exc = RuntimeError(
                            "matching runtime request is still executing"
                        )
                        exc.code = "RPC_REQUEST_IN_PROGRESS"
                        return _runtime_rpc_error_response(
                            exc,
                            request_id=request_id,
                        )
                    self._rpc_result_condition.wait(remaining)
                    entry = self._rpc_results.get(request_id)
                    if entry is None:
                        raise RuntimeError(
                            "runtime request cache lost an in-flight request"
                        )
                response = entry.get("response")
                if not isinstance(response, dict):
                    raise RuntimeError(
                        "runtime request cache has invalid response state"
                    )
                self._rpc_results.move_to_end(request_id)
                return dict(response)

            self._rpc_results[request_id] = {
                "state": "running",
                "signature": signature,
                "started": time.monotonic(),
            }

        controller = self.controller
        if controller is None:
            response = _runtime_rpc_error_response(
                RuntimeError("runtime controller is not initialized"),
                request_id=request_id,
            )
        else:
            try:
                result = controller.dispatch(operation, payload)
                response = {
                    "request_id": request_id,
                    "ok": True,
                    "result": _to_wire(result),
                }
            except BaseException as exc:
                LOG.exception(
                    "RPC operation failed request_id=%s operation=%s",
                    request_id,
                    operation,
                )
                response = _runtime_rpc_error_response(
                    exc,
                    request_id=request_id,
                )

        with self._rpc_result_condition:
            self._rpc_results[request_id] = {
                "state": "done",
                "signature": signature,
                "response": dict(response),
                "finished": time.monotonic(),
            }
            self._rpc_results.move_to_end(request_id)
            self._prune_rpc_results_locked()
            self._rpc_result_condition.notify_all()

        return response

    def begin_shutdown(self) -> None:
        """Reject new RPCs and wake clients already waiting on socket I/O."""

        with self._request_state:
            self._closing = True
            active = tuple(self._active_requests)

        for request in active:
            try:
                request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def request_serve_forever_exit(self) -> None:
        """Ask serve_forever() to return without blocking the signal thread.

        socketserver.BaseServer.shutdown() must run from a different thread
        because it waits for serve_forever() to acknowledge the request. Signal
        handlers execute in the main thread here, so set BaseServer's shutdown
        request directly after closing admission; serve_forever() observes it
        on its next poll iteration and the normal finally block performs the
        bounded drain and controller cleanup.
        """

        self.begin_shutdown()
        self._BaseServer__shutdown_request = True

    def wait_for_idle(self, timeout: float = _RPC_SHUTDOWN_DRAIN_S) -> bool:
        """Wait boundedly for admitted request handlers to leave dispatch."""

        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._request_state:
            while self._active_requests:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return False
                self._request_state.wait(remaining)
            return True

    def service_actions(self):
        # Executed by serve_forever, not by an independent feeder thread.
        watchdog = getattr(self, "watchdog", None)
        if watchdog is not None:
            watchdog.tick()

    def process_request(self, request, client_address):
        if not self._connection_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return

        with self._request_state:
            if self._closing:
                self._connection_slots.release()
                self.shutdown_request(request)
                return
            self._active_requests.add(request)

        try:
            super().process_request(request, client_address)
        except BaseException:
            with self._request_state:
                # An idle notification must mean both dispatch and the
                # connection slot have been released.
                self._connection_slots.release()
                self._active_requests.discard(request)
                self._request_state.notify_all()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._request_state:
                # An idle notification must mean both dispatch and the
                # connection slot have been released.
                self._connection_slots.release()
                self._active_requests.discard(request)
                self._request_state.notify_all()

    def server_close(self):
        self.begin_shutdown()
        try:
            super().server_close()
        finally:
            identity = getattr(self, "_socket_identity", None)
            self._socket_identity = None
            if identity is None:
                return
            try:
                current = self.socket_path.lstat()
            except FileNotFoundError:
                return
            if (
                stat.S_ISSOCK(current.st_mode)
                and (
                    current.st_dev,
                    current.st_ino,
                    current.st_uid,
                ) == identity
            ):
                self.socket_path.unlink()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SolarTrigger standalone runtime")
    parser.add_argument(
        "--socket",
        default=os.environ.get(
            "SOLARTRIGGER_RUNTIME_SOCKET",
            DEFAULT_RUNTIME_SOCKET,
        ),
    )
    parser.add_argument(
        "--root",
        default=os.environ.get("SOLARTRIGGER_ROOT"),
    )
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    root = Path(args.root).resolve() if args.root else None

    # Claim the public runtime endpoint before any recovery or camera ownership.
    server = RuntimeUnixServer(args.socket, None)
    controller = None
    health = None
    watchdog = RuntimeWatchdog()
    server.watchdog = watchdog
    try:
        controller = RuntimeController(
            root,
            restore_recovery=False,
            runtime_socket_path=args.socket,
        )
        server.controller = controller
        startup_cancelled = False

        def request_shutdown(signum, frame):
            nonlocal startup_cancelled
            startup_cancelled = True
            LOG.warning("Runtime shutdown requested by signal %s", signum)
            server.request_serve_forever_exit()

        signal.signal(signal.SIGTERM, request_shutdown)
        signal.signal(signal.SIGINT, request_shutdown)
        controller._startup_recovery_cancelled = lambda: startup_cancelled
        controller._restore_trigger_journal_state()
        if startup_cancelled:
            return 0
        try:
            from backend.sony_worker_binding import is_sony_sdk
            config = load_rig_configuration()
            if (not controller.trigger.any_active_or_starting()
                    and any(is_sony_sdk((r.get("devices") or {}).get("camera")) for r in config.get("rigs", []))):
                controller.camera_runtime.reconcile(config)
        except Exception:
            LOG.warning("Sony startup reconciliation failed")

        if startup_cancelled:
            return 0

        LOG.info(
            "Standalone runtime ready pid=%s socket=%s",
            os.getpid(),
            args.socket,
        )
        controller.announce_ready()
        try:
            health = RuntimeHealthMonitor(HostHealth(controller.project_root / "var"))
            health.start()
        except Exception:
            LOG.exception("HOST_HEALTH monitor unavailable; runtime continues")
        watchdog.ready()
        server.serve_forever(poll_interval=0.2)
    finally:
        if health is not None:
            health.stop()
        server.begin_shutdown()
        server.server_close()
        drained = server.wait_for_idle(_RPC_SHUTDOWN_DRAIN_S)
        if controller is not None:
            if not drained:
                LOG.critical(
                    "Runtime RPC handlers did not drain within %.1f s; "
                    "skipping concurrent controller cleanup and exiting "
                    "fail-closed.",
                    _RPC_SHUTDOWN_DRAIN_S,
                )
                raise RuntimeError(
                    "runtime RPC handlers did not drain before shutdown"
                )
            controller.shutdown()
        LOG.info("Standalone runtime stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
