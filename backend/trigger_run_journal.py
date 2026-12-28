"""Minimal persistent journal for recovering an active Trigger run.

The journal is deliberately low-write: begin/recovery/final state transitions only.
Scheduler heartbeat/progress is kept in memory and never written here.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
import uuid


SCHEMA_VERSION = 1
ACTIVE_STATUS = "active"
FINAL_STATUSES = frozenset({"completed", "stopped", "failed"})


class TriggerRunJournalInvalid(RuntimeError):
    """Recovery journal exists but cannot be trusted or decoded."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def current_boot_id() -> str | None:
    """Return the Linux boot ID when available.

    A missing boot ID is intentionally represented as None. Automatic runtime
    recovery requires an exact, non-empty boot-ID match and therefore fails
    closed on unsupported/unreadable systems.
    """
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text(
            encoding="ascii"
        ).strip()
    except (OSError, UnicodeError):
        return None
    return value or None


class TriggerRunJournal:
    def __init__(self, path: Path, *, boot_id_fn=current_boot_id):
        self.path = Path(path)
        self._boot_id_fn = boot_id_fn
        self._lock = threading.RLock()

    @property
    def boot_id(self) -> str | None:
        return self._boot_id_fn()

    def _empty(self) -> dict:
        return {"schema_version": SCHEMA_VERSION, "rigs": {}}

    def _invalid(self, reason: str, exc: Exception | None = None):
        error = TriggerRunJournalInvalid(
            f"{self.path}: {reason}"
        )
        if exc is not None:
            raise error from exc
        raise error

    def _read_unlocked(self) -> dict:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return self._empty()
        except (OSError, UnicodeError) as exc:
            self._invalid(
                f"recovery journal is unreadable ({type(exc).__name__}: {exc})",
                exc,
            )

        try:
            raw = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            self._invalid(
                f"recovery journal contains invalid JSON ({exc})",
                exc,
            )

        if not isinstance(raw, dict):
            self._invalid("recovery journal root must be an object")
        if raw.get("schema_version") != SCHEMA_VERSION:
            self._invalid(
                "unsupported or missing recovery journal schema_version"
            )
        rigs = raw.get("rigs")
        if not isinstance(rigs, dict):
            self._invalid("recovery journal rigs must be an object")

        for key, entry in rigs.items():
            if not isinstance(key, str) or key not in {"1", "2", "3", "4"}:
                self._invalid(
                    f"recovery journal contains invalid RIG key: {key!r}"
                )
            if not isinstance(entry, dict):
                self._invalid(
                    f"recovery journal RIG {key} entry must be an object"
                )

            rig_id = entry.get("rig_id")
            if (
                not isinstance(rig_id, int)
                or isinstance(rig_id, bool)
                or rig_id != int(key)
            ):
                self._invalid(
                    f"recovery journal RIG {key} has invalid rig_id"
                )

            status = entry.get("status")
            if status not in ({ACTIVE_STATUS} | FINAL_STATUSES):
                self._invalid(
                    f"recovery journal RIG {key} has invalid status"
                )

            run_id = entry.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                self._invalid(
                    f"recovery journal RIG {key} has invalid run_id"
                )

            snapshot_id = entry.get("snapshot_id")
            if snapshot_id is not None and (
                not isinstance(snapshot_id, str) or not snapshot_id
            ):
                self._invalid(
                    f"recovery journal RIG {key} has invalid snapshot_id"
                )

            for counter_name in (
                "runtime_recovery_count",
                "child_recovery_count",
                "reboot_recovery_count",
            ):
                value = entry.get(counter_name, 0)
                if (
                    not isinstance(value, int)
                    or isinstance(value, bool)
                    or value < 0
                ):
                    self._invalid(
                        f"recovery journal RIG {key} has invalid "
                        f"{counter_name}"
                    )

        return raw

    def _write_unlocked(self, payload: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        encoded = json.dumps(
            payload,
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
        )
        try:
            with tmp.open("w", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())

            os.replace(tmp, self.path)

            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            directory_fd = os.open(self.path.parent, flags)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass

    def snapshot(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._read_unlocked())

    def begin_run(
        self,
        *,
        rig_id: int,
        mode: str,
        selected: dict | None,
        speed: float = 1.0,
        totality_only: bool = False,
        input_fingerprints: dict | None = None,
        run_id: str | None = None,
        snapshot_id: str | None = None,
        clock_anchor: dict | None = None,
    ) -> dict:
        now = utc_now_iso()
        resolved_run_id = uuid.uuid4().hex if run_id is None else str(run_id)
        if not resolved_run_id:
            raise ValueError("run_id must not be empty")
        entry = {
            "run_id": resolved_run_id,
            "rig_id": int(rig_id),
            "status": ACTIVE_STATUS,
            "boot_id": self.boot_id,
            "mode": str(mode),
            "speed": float(speed),
            "totality_only": bool(totality_only),
            "selected": copy.deepcopy(selected or {}),
            "input_fingerprints": copy.deepcopy(input_fingerprints or {}),
            "snapshot_id": None if snapshot_id is None else str(snapshot_id),
            "clock_anchor": copy.deepcopy(clock_anchor),
            "started_utc": now,
            "updated_utc": now,
            "runtime_recovery_count": 0,
            "child_recovery_count": 0,
        }
        with self._lock:
            payload = self._read_unlocked()
            payload["rigs"][str(int(rig_id))] = entry
            self._write_unlocked(payload)
        return copy.deepcopy(entry)

    def _entries_with_status(self, status: str) -> tuple[dict, ...]:
        with self._lock:
            payload = self._read_unlocked()
            entries = []
            for value in payload["rigs"].values():
                if isinstance(value, dict) and value.get("status") == status:
                    entries.append(copy.deepcopy(value))
        return tuple(
            sorted(entries, key=lambda item: int(item.get("rig_id", 0)))
        )

    def active_entries(self) -> tuple[dict, ...]:
        return self._entries_with_status(ACTIVE_STATUS)

    def failed_entries(self) -> tuple[dict, ...]:
        return self._entries_with_status("failed")

    def _mutate_active(self, rig_id: int, run_id: str, fn) -> dict | None:
        with self._lock:
            payload = self._read_unlocked()
            key = str(int(rig_id))
            entry = payload["rigs"].get(key)
            if (
                not isinstance(entry, dict)
                or entry.get("status") != ACTIVE_STATUS
                or entry.get("run_id") != run_id
            ):
                return None
            fn(entry)
            entry["updated_utc"] = utc_now_iso()
            self._write_unlocked(payload)
            return copy.deepcopy(entry)

    def claim_runtime_recovery(
        self,
        *,
        rig_id: int,
        run_id: str,
        max_recoveries: int | None = None,
    ) -> dict | None:
        def mutate(entry):
            count = int(entry.get("runtime_recovery_count", 0) or 0)
            if max_recoveries is not None and count >= int(max_recoveries):
                raise RuntimeError("runtime recovery already consumed")
            entry["runtime_recovery_count"] = count + 1

        try:
            return self._mutate_active(rig_id, run_id, mutate)
        except RuntimeError:
            return None

    def claim_reboot_recovery(self, *, rig_id: int, run_id: str,
                              previous_boot: str, previous_anchor: dict,
                              new_anchor: dict) -> dict | None:
        """Atomically replace the boot-specific clock and claim this same run."""
        def mutate(entry):
            boot = self.boot_id
            if (not boot or not previous_boot or boot == previous_boot
                    or entry.get("boot_id") != previous_boot
                    or entry.get("clock_anchor") != previous_anchor
                    or new_anchor.get("boot_id") != boot):
                raise RuntimeError("reboot recovery identity changed")
            entry["boot_id"] = boot
            entry["clock_anchor"] = copy.deepcopy(new_anchor)
            entry["runtime_recovery_count"] = entry.get("runtime_recovery_count", 0) + 1
            entry["reboot_recovery_count"] = entry.get("reboot_recovery_count", 0) + 1

        try:
            return self._mutate_active(rig_id, run_id, mutate)
        except RuntimeError:
            return None

    def note_child_recovery(
        self,
        *,
        rig_id: int,
        run_id: str,
        max_recoveries: int | None = None,
    ) -> dict | None:
        def mutate(entry):
            count = int(entry.get("child_recovery_count", 0) or 0)
            if max_recoveries is not None and count >= int(max_recoveries):
                raise RuntimeError("child recovery already consumed")
            entry["child_recovery_count"] = count + 1

        try:
            return self._mutate_active(rig_id, run_id, mutate)
        except RuntimeError:
            return None

    def note_totality_override(self, *, rig_id: int, run_id: str) -> dict | None:
        """Persist the operator's mode before delivering the override command.

        Keep the original frozen inputs and identity; future recovery must
        enter emergency capture directly, never the scheduled phase engine.
        """
        def mutate(entry):
            if entry.get("mode") not in {"real", "totality_override"}:
                raise ValueError("non-real run cannot persist an emergency override")
            entry["mode"] = "totality_override"
            entry["totality_only"] = True
        return self._mutate_active(rig_id, run_id, mutate)

    def note_stop_intent(self, *, rig_id: int, run_id: str) -> dict | None:
        """Prevent automatic recovery if runtime crashes during graceful STOP."""
        def mutate(entry):
            entry["status"] = "stopped"
            entry["finished_utc"] = utc_now_iso()
            entry["detail"] = "Operator STOP requested; termination pending"
        return self._mutate_active(rig_id, run_id, mutate)

    def finish(
        self,
        *,
        rig_id: int,
        run_id: str | None,
        status: str,
        failure_code: str | None = None,
        detail: str | None = None,
        exit_code=None,
        active_only: bool = False,
    ) -> dict | None:
        if status not in FINAL_STATUSES:
            raise ValueError(f"invalid final trigger status: {status}")
        with self._lock:
            payload = self._read_unlocked()
            key = str(int(rig_id))
            entry = payload["rigs"].get(key)
            if not isinstance(entry, dict):
                return None
            if run_id is not None and entry.get("run_id") != run_id:
                return None
            if active_only and entry.get("status") != ACTIVE_STATUS:
                return None
            entry["status"] = status
            entry["updated_utc"] = utc_now_iso()
            entry["finished_utc"] = entry["updated_utc"]
            if failure_code is not None:
                entry["failure_code"] = str(failure_code)
            if detail is not None:
                entry["detail"] = str(detail)
            if exit_code is not None:
                entry["exit_code"] = exit_code
            self._write_unlocked(payload)
            return copy.deepcopy(entry)
