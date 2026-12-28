"""In-memory heartbeat channel between eclipse_trigger.py and TriggerService."""

from __future__ import annotations

import os
from math import isfinite
import subprocess
import threading
import time


HEARTBEAT_ENV = "SOLARTRIGGER_HEARTBEAT_FD"
DEFAULT_HEARTBEAT_TIMEOUT_S = 180.0
STOP_SHUTDOWN_GRACE_S = 5.0
# A scheduler blocked in a synchronous camera IPC call is allowed the full
# hardware budget while its lease has outstanding work. When that work has
# finished (or never reached the server), prolonged silence is not legitimate.
IPC_IDLE_GRACE_S = 5.0
IPC_WAIT_STAGES = frozenset({
    "phase.setup.begin", "capture.prepare.begin", "capture.begin",
})

# Scheduler states that should never remain silent for the generic 180 s
# fallback. Camera operations keep a larger budget because the IPC layer
# legitimately permits long captures.
DEFAULT_STAGE_TIMEOUTS_S = {
    "startup": 30.0,
    "control.ready": 30.0,
    "emergency.begin": 30.0,
    "ipc.ready": 20.0,
    "runtime.begin": 20.0,
    "wait": 20.0,
    "phase.setup.begin": 40.0,
    "phase.ready": 20.0,
    "phase.setup.error": 20.0,
    "capture.prepare.begin": 40.0,
    "capture.begin": 125.0,
    "capture.error": 20.0,
    "capture.end": 20.0,
    "runtime.end": 20.0,
    "runtime.error": 20.0,
    "shutdown": 40.0,
}


class HeartbeatEmitter:
    """Best-effort child-side heartbeat writer.

    Heartbeat observability must never be able to stop the scheduler.
    """

    def __init__(self, fd: int | None):
        self.fd = fd

    @classmethod
    def from_environment(cls, env=None):
        source = os.environ if env is None else env
        raw = source.get(HEARTBEAT_ENV)
        try:
            fd = int(raw) if raw is not None else None
        except (TypeError, ValueError):
            fd = None
        return cls(fd)

    def pulse(self, stage: str, *, timeout_s: float | None = None) -> None:
        if self.fd is None:
            return
        try:
            text = (
                str(stage).replace("\n", " ").replace("\t", " ").strip()
                or "tick"
            )
            if timeout_s is not None:
                value = float(timeout_s)
                if isfinite(value) and value > 0.0:
                    text = f"{text}\t{value:.3f}"
            os.write(self.fd, (text + "\n").encode("utf-8", errors="replace"))
        except (BlockingIOError, BrokenPipeError, OSError):
            # Parent supervision/heartbeat failure must not affect capture.
            # Close the unusable writer as well; otherwise a saturated
            # non-blocking pipe would remain leaked for the lifetime of the
            # scheduler child.
            fd, self.fd = self.fd, None
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def close(self) -> None:
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


class HeartbeatSupervisor:
    """Parent-side reader/watchdog independent from child stdout."""

    def __init__(
        self,
        *,
        read_fd: int,
        proc,
        timeout_s: float = DEFAULT_HEARTBEAT_TIMEOUT_S,
        manual_stop_fn=lambda: False,
        log_fn=lambda _message: None,
        thread_factory=threading.Thread,
        ipc_idle_since_fn=None,
        control_ready_fn=None,
    ):
        self.read_fd = read_fd
        self.proc = proc
        self.timeout_s = max(0.05, float(timeout_s))
        self.manual_stop_fn = manual_stop_fn
        self.log_fn = log_fn
        self.thread_factory = thread_factory
        self.ipc_idle_since_fn = ipc_idle_since_fn
        self.control_ready_fn = control_ready_fn
        self.last_seen = time.monotonic()
        self.last_stage = None
        self.last_stage_timeout_s = None
        self.timed_out = False
        self.emergency_entered = False
        self.stop_escalated = False
        self._stop_deadline = None
        self._stop_capture_budget_seen = False
        self._stop = threading.Event()
        self._pulse_event = threading.Event()
        self._lock = threading.Lock()
        self._reader_thread = None
        self._watchdog_thread = None

    def start(self):
        reader = self.thread_factory(
            target=self._reader,
            name="trigger-heartbeat-reader",
            daemon=True,
        )
        watchdog = self.thread_factory(
            target=self._watchdog,
            name="trigger-heartbeat-watchdog",
            daemon=True,
        )

        # Start the watchdog first because it can be stopped without touching
        # the heartbeat FD.  If the reader then fails to start, rollback can
        # wake/join the watchdog while the caller still owns read_fd and may
        # close it in its outer startup cleanup.
        try:
            watchdog.start()
        except BaseException:
            self._watchdog_thread = None
            self._reader_thread = None
            raise

        self._watchdog_thread = watchdog
        try:
            reader.start()
        except BaseException:
            self._stop.set()
            self._pulse_event.set()
            if watchdog is not threading.current_thread():
                try:
                    watchdog.join(timeout=1.0)
                except BaseException:
                    pass
            self._watchdog_thread = None
            self._reader_thread = None
            raise

        self._reader_thread = reader
        return self

    def _reader(self):
        buffer = b""
        fd = self.read_fd
        try:
            while not self._stop.is_set():
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    raw, buffer = buffer.split(b"\n", 1)
                    pulse = raw.decode("utf-8", errors="replace").strip() or "tick"
                    stage, separator, raw_timeout = pulse.partition("\t")
                    stage = stage.strip() or "tick"
                    custom_timeout_s = None
                    if separator:
                        try:
                            parsed_timeout = float(raw_timeout)
                            if isfinite(parsed_timeout) and parsed_timeout > 0.0:
                                custom_timeout_s = parsed_timeout
                        except (TypeError, ValueError):
                            custom_timeout_s = None
                    with self._lock:
                        self.last_seen = time.monotonic()
                        self.last_stage = stage
                        if stage == "emergency.begin":
                            self.emergency_entered = True
                        if custom_timeout_s is not None:
                            # A capture-specific budget may legitimately exceed
                            # the generic watchdog timeout. It is derived from
                            # the characterized PreparedCapture duration.
                            self.last_stage_timeout_s = custom_timeout_s
                        else:
                            stage_timeout = DEFAULT_STAGE_TIMEOUTS_S.get(stage)
                            self.last_stage_timeout_s = (
                                None
                                if stage_timeout is None
                                else min(self.timeout_s, float(stage_timeout))
                            )
                    self._pulse_event.set()
                    if stage == "control.ready" and self.control_ready_fn is not None:
                        # Called outside the heartbeat mutex: STOP/override
                        # serialize on the TriggerService ownership lock.
                        try:
                            self.control_ready_fn()
                        except Exception as exc:
                            try:
                                self.log_fn(f"Trigger control handshake failed: {exc}")
                            except Exception:
                                pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            self.read_fd = -1

    def _watchdog(self):
        while not self._stop.is_set():
            with self._lock:
                stage_timeout_s = self.last_stage_timeout_s
            effective_timeout_s = (
                self.timeout_s
                if stage_timeout_s is None
                else stage_timeout_s
            )
            poll_interval_s = min(
                1.0,
                max(0.05, effective_timeout_s / 4.0),
            )

            # A newly received stage may have a much shorter timeout than the
            # previous one. Wake immediately on heartbeat input so the watchdog
            # recomputes its polling cadence instead of sleeping according to
            # stale state.
            self._pulse_event.wait(poll_interval_s)
            self._pulse_event.clear()
            if self._stop.is_set():
                return

            try:
                if self.proc.poll() is not None:
                    return
            except Exception:
                return
            try:
                manual_stop = bool(self.manual_stop_fn())
            except Exception:
                manual_stop = False
            # Probe lease metadata outside the heartbeat lock. A new pulse
            # invalidates the probe; unknown/busy never shortens a timeout.
            with self._lock:
                observed_pulse = (self.last_seen, self.last_stage)
            idle_since = None
            if (not manual_stop and self.ipc_idle_since_fn is not None
                    and observed_pulse[1] in IPC_WAIT_STAGES
                    and time.monotonic() - observed_pulse[0] >= IPC_IDLE_GRACE_S):
                try:
                    value = self.ipc_idle_since_fn()
                    if (type(value) in (float, int) and isfinite(value)
                            and 0 <= value <= time.monotonic()):
                        idle_since = float(value)
                except Exception:
                    pass  # fall back to the original hard watchdog budget

            now = time.monotonic()
            idle_timeout = False
            with self._lock:
                age = now - self.last_seen
                stage = self.last_stage
                effective_timeout_s = self.last_stage_timeout_s or self.timeout_s
                if manual_stop:
                    # Freeze a deadline on STOP: later heartbeats cannot keep
                    # a wedged scheduler alive indefinitely. Respect one
                    # capture.begin pulse racing the operator's SIGTERM.
                    if self._stop_deadline is None:
                        self._stop_deadline = max(now, self.last_seen + effective_timeout_s) + STOP_SHUTDOWN_GRACE_S
                        self._stop_capture_budget_seen = stage == "capture.begin"
                    elif stage == "capture.begin" and not self._stop_capture_budget_seen:
                        self._stop_capture_budget_seen = True
                        self._stop_deadline = max(
                            self._stop_deadline,
                            self.last_seen + effective_timeout_s + STOP_SHUTDOWN_GRACE_S,
                        )
                    if now <= self._stop_deadline:
                        continue
                    self.stop_escalated = True
                else:
                    idle_timeout = (
                        idle_since is not None
                        and observed_pulse == (self.last_seen, self.last_stage)
                        and now - max(self.last_seen, idle_since) > IPC_IDLE_GRACE_S
                    )
                    if age <= effective_timeout_s and not idle_timeout:
                        continue
                    self.timed_out = True
            if manual_stop:
                self._kill_child()
                try:
                    self.log_fn("Graceful STOP exceeded the atomic operation budget; forcing scheduler termination.")
                except Exception:
                    pass
                if self.proc.poll() is not None:
                    return
                continue
            if idle_timeout:
                # The scheduler has made no progress after its own IPC lease
                # became idle. Kill only that child, not the camera worker.
                # Recovery still demands authoritative lease revocation/drain.
                self._kill_child()
            else:
                self._terminate_child()
            try:
                detail = (
                    f"IPC idle for {now - max(observed_pulse[0], idle_since):.1f}s "
                    f"> {IPC_IDLE_GRACE_S:.1f}s; hardware budget {effective_timeout_s:.1f}s"
                    if idle_timeout else f"{age:.1f}s > {effective_timeout_s:.1f}s"
                )
                self.log_fn(
                    "Trigger scheduler heartbeat timeout "
                    f"({detail}, last_stage={stage or 'none'})."
                )
            except Exception:
                pass
            # Keep supervising the exact process if the first termination failed.
            if self.proc.poll() is not None:
                return

    def _kill_child(self):
        try:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=2)
        except Exception:
            pass

    def _terminate_child(self):
        try:
            if self.proc.poll() is not None:
                return
            self.proc.terminate()
            self.proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            pass
        try:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=2)
        except Exception:
            pass

    def snapshot(self) -> tuple[str | None, bool]:
        with self._lock:
            return self.last_stage, bool(self.timed_out)

    def stop(self):
        # If the child is already gone, give the reader a bounded chance to
        # consume its final acknowledgement before setting the stop flag.
        # This avoids mistaking a completed emergency for an undelivered
        # override simply because stdout/process exit was observed first.
        reader = self._reader_thread
        if (reader is not None and reader is not threading.current_thread()
                and self.proc.poll() is not None):
            reader.join(timeout=0.25)
        self._stop.set()
        self._pulse_event.set()
        for thread in (self._watchdog_thread, self._reader_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1.0)
