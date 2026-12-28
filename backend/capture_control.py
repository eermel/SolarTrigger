"""Per-call cooperative capture fencing and process-local group progress.

Only the hardware owner can declare a physical group boundary. A lease fence
requests interruption; it never terminates an already admitted group.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import math
import threading


class CaptureFence(threading.Event):
    """One-way lease fence; callbacks only update a shared cancellation byte."""

    def __init__(self):
        super().__init__()
        self._watch_lock = threading.Lock()
        self._watchers = set()

    def set(self):
        with self._watch_lock:
            super().set()
            for watcher in tuple(self._watchers):
                watcher()

    def watch(self, callback):
        with self._watch_lock:
            self._watchers.add(callback)
            if self.is_set():
                callback()

        def unsubscribe():
            with self._watch_lock:
                self._watchers.discard(callback)
        return unsubscribe


class CaptureControl:
    def __init__(self, interrupted, progress, base_timeout_s=30.0, report_frames=None):
        self.interrupted = interrupted
        self.progress = progress
        self.base_timeout_s = base_timeout_s
        self.index = 0
        self.report_frames = report_frames

    @contextmanager
    def group(self, timeout_s):
        self.index += 1
        index = self.index
        self.progress("begin", index, timeout_s)
        try:
            yield
        finally:
            self.progress("end", index, None)


_current = ContextVar("camera_capture_control", default=None)


@contextmanager
def capture_control_scope(control):
    token = _current.set(control)
    try:
        yield
    finally:
        _current.reset(token)


def capture_interrupted():
    control = _current.get()
    return control is not None and control.interrupted()


def profile_group_timeout_s(duration_s, *, base_timeout_s=30.0, wait_s=0.0):
    """A safety timeout, not a change to the characterized scheduling law."""
    if duration_s is None or not math.isfinite(duration_s) or duration_s < 0:
        budget = base_timeout_s
    else:
        budget = max(5.0, 1.5 * duration_s + 2.0)
    return budget + max(0.0, wait_s)


@contextmanager
def capture_group(duration_s=None, *, watchdog_s=None, wait_s=0.0):
    control = _current.get()
    if control is None:
        yield
        return
    budget = (profile_group_timeout_s(duration_s, base_timeout_s=control.base_timeout_s,
                                      wait_s=wait_s)
              if watchdog_s is None else watchdog_s + max(0.0, wait_s))
    with control.group(budget):
        yield


def report_capture_frames(frames):
    """Report only frames already returned by the owning hardware adapter."""
    control = _current.get()
    if control is not None and control.report_frames is not None:
        control.report_frames(frames)
