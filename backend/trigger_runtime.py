from __future__ import annotations
import json, math, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from backend.trigger_run_journal import current_boot_id

CLOCK_ANCHOR_ENV = "SOLARTRIGGER_CLOCK_ANCHOR"

class RuntimeClock:
    """UTC clock anchored on time.monotonic().

    Real mode snapshots system UTC exactly once when configured, then advances
    exclusively from the monotonic clock. Therefore NTP/GPS/manual wall-clock
    corrections after trigger start cannot make phases jump or run twice.
    Public datetimes remain naive UTC for backward compatibility with the
    existing trigger engine.
    """
    def __init__(self, wall_clock_fn=None, monotonic_fn=None, sleep_fn=None):
        self._wall_clock_fn = wall_clock_fn or (lambda: datetime.now(timezone.utc))
        self._monotonic_fn = monotonic_fn or time.monotonic
        self._sleep_fn = sleep_fn or time.sleep
        self.sim_mode=False
        self.speed=1.0
        self._anchor_mono=None
        self._anchor_utc=None
        self.virt_start=None

    @staticmethod
    def _naive_utc(dt):
        if dt.tzinfo is None:
            return dt
        return dt.astimezone(timezone.utc).replace(tzinfo=None)

    def configure(self, simulate=False, speed=1.0):
        self.sim_mode=bool(simulate)
        self.speed=float(speed if simulate else 1.0)
        self._anchor_mono=self._monotonic_fn()
        self._anchor_utc=self._naive_utc(self._wall_clock_fn())
        if not self.sim_mode:
            self.virt_start=None

    def export_anchor(self):
        """Serialize the real-mode UTC/monotonic mapping, not a fresh wall time."""
        if self.sim_mode or self._anchor_mono is None or self._anchor_utc is None:
            raise ValueError("real execution clock is not configured")
        boot = current_boot_id()
        if not boot:
            raise ValueError("Linux boot identity is unavailable")
        return {
            "boot_id": boot,
            "utc": self._anchor_utc.replace(tzinfo=timezone.utc).isoformat(),
            "monotonic_s": self._anchor_mono,
        }

    def restore_anchor(self, anchor):
        """Resume the original time reference only within the same Linux boot."""
        boot = current_boot_id()
        if not isinstance(anchor, dict) or not boot or anchor.get("boot_id") != boot:
            raise ValueError("invalid or different-boot execution clock anchor")
        mono = anchor.get("monotonic_s")
        if (isinstance(mono, bool) or not isinstance(mono, (int, float))
                or not math.isfinite(mono) or not 0 <= mono <= self._monotonic_fn()):
            raise ValueError("invalid monotonic execution clock anchor")
        utc = datetime.fromisoformat(anchor.get("utc", ""))
        if utc.tzinfo is None or utc.utcoffset() != timedelta(0):
            raise ValueError("execution clock anchor must be explicit UTC")
        self.sim_mode = False
        self.speed = 1.0
        self.virt_start = None
        self._anchor_mono = float(mono)
        self._anchor_utc = self._naive_utc(utc)
        # Reject unrepresentable offsets before the scheduler starts.
        self.now()

    @classmethod
    def from_anchor(cls, anchor):
        clock = cls()
        clock.restore_anchor(anchor)
        return clock

    def start_simulation(self, virtual_start):
        self.sim_mode=True
        self._anchor_mono=self._monotonic_fn()
        self.virt_start=self._naive_utc(virtual_start)
        self._anchor_utc=self.virt_start

    def now(self):
        if self._anchor_mono is None or self._anchor_utc is None:
            self.configure(self.sim_mode, self.speed)
        elapsed=self._monotonic_fn()-self._anchor_mono
        factor=self.speed if self.sim_mode else 1.0
        return self._anchor_utc + timedelta(seconds=elapsed*factor)

    def sleep(self, seconds):
        if seconds>0:
            self._sleep_fn(seconds/self.speed if self.sim_mode else seconds)

    def remaining(self, target):
        return (target-self.now()).total_seconds()

class TriggerWatchdog:
    def __init__(self, path: Path, clock: RuntimeClock): self.path=Path(path); self.clock=clock
    def write(self, phase, next_shot_time=None):
        try:
            self.path.parent.mkdir(parents=True,exist_ok=True)
            self.path.write_text(json.dumps({
                "phase":phase,
                "next_shot_time":next_shot_time.isoformat() if next_shot_time else None,
                "written_at_utc":self.clock.now().isoformat()+"Z",
            }),encoding="utf-8")
        except Exception: pass
    def read(self):
        try: return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else None
        except Exception: return None
    def clear(self):
        try: self.path.unlink(missing_ok=True)
        except Exception: pass
