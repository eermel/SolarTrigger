"""Global eclipse announcements owned by the autonomous runtime, not a RIG."""
from datetime import datetime, timedelta
import hashlib
import json
import threading
from backend.phase_trigger import PHASE_DIAMOND_C2, PHASE_DIAMOND_C3, build_phase_schedule
from backend.timeline import build_timeline
from backend.trigger_runtime import RuntimeClock

def phase_alerts(schedule, timeline: dict) -> list[tuple[datetime, str]]:
    """Build the global eclipse audio timeline.

    Human announcements are phase/contact specific. Missing files are
    deliberately accepted: _play_audio_alert() logs the problem and the
    trigger continues normally.
    """
    human = "human_wav"

    countdowns = {
        "C1": (
            (300, f"{human}/first_contact_minus_5m.wav"),
            (120, f"{human}/first_contact_minus_2m.wav"),
            (60, f"{human}/first_contact_minus_1m.wav"),
            (30, f"{human}/first_contact_minus_30s.wav"),
            (10, f"{human}/first_contact_minus_10s.wav"),
        ),
        "C2": (
            (300, f"{human}/totality_minus_5m.wav"),
            (120, f"{human}/totality_minus_2m.wav"),
            (60, f"{human}/totality_minus_1m.wav"),
            (30, f"{human}/totality_minus_30s.wav"),
            (10, f"{human}/totality_minus_10s.wav"),
        ),
        "C3": (
            (120, f"{human}/end_totality_minus_2m.wav"),
            (60, f"{human}/end_totality_minus_1m.wav"),
            (30, f"{human}/end_totality_minus_30s.wav"),
            (10, f"{human}/end_totality_minus_10s.wav"),
        ),
        "C4": (
            (300, f"{human}/end_partiality_minus_5m.wav"),
            (120, f"{human}/end_partiality_minus_2m.wav"),
            (60, f"{human}/end_partiality_minus_1m.wav"),
            (30, f"{human}/end_partiality_minus_30s.wav"),
            (10, f"{human}/end_partiality_minus_10s.wav"),
        ),
    }

    contact_wavs = {
        "C1": f"{human}/first_contact.wav",
        "C2": f"{human}/totality.wav",
        "C3": f"{human}/end_of_totality.wav",
        "C4": f"{human}/last_contact.wav",
    }

    digit_countdown = (
        (5, f"{human}/5.wav"),
        (4, f"{human}/4.wav"),
        (3, f"{human}/3.wav"),
        (2, f"{human}/2.wav"),
        (1, f"{human}/1.wav"),
    )

    alerts = [
        (schedule.tstart, f"{human}/sequence_started.wav"),
    ]

    previous_contact = schedule.tstart

    for name in ("C1", "C2", "C3", "C4"):
        contact = timeline.get(name)
        if contact is None:
            continue

        # Long announcements must belong to the phase immediately preceding
        # the target contact. This notably prevents a C3 -5 min announcement
        # from leaking before C2 when totality lasts less than five minutes.
        for seconds, filename in countdowns[name]:
            instant = contact - timedelta(seconds=seconds)
            if previous_contact <= instant < schedule.tend:
                alerts.append((instant, filename))

        # Final spoken 5-4-3-2-1 countdown.
        for seconds, filename in digit_countdown:
            instant = contact - timedelta(seconds=seconds)
            if previous_contact <= instant < schedule.tend:
                alerts.append((instant, filename))

        alerts.append((contact, contact_wavs[name]))

        if name == "C1":
            alerts.append((contact, f"{human}/start_of_partiality.wav"))
        elif name == "C4":
            alerts.append((contact, f"{human}/end_of_partiality.wav"))

        previous_contact = contact

    # Filter handling follows the actual phase boundaries.
    alerts.append((
        schedule.tstart - timedelta(seconds=10),
        "filter_on.wav",
    ))

    windows = {window.name: window for window in schedule.windows}
    diamond_c2 = windows.get(PHASE_DIAMOND_C2)
    diamond_c3 = windows.get(PHASE_DIAMOND_C3)

    if diamond_c2 is not None and diamond_c3 is not None:
        alerts.extend((
            (
                diamond_c2.start - timedelta(seconds=3),
                "filter_off.wav",
            ),
            (
                diamond_c3.end + timedelta(seconds=3),
                "filter_on.wav",
            ),
        ))

    # Deduplicate without losing insertion order. Stable ordering matters
    # when two announcements intentionally share the same eclipse instant
    # (for example "first contact" then "start of partiality").
    unique_alerts = []
    seen = set()

    for item in alerts:
        if item in seen:
            continue
        seen.add(item)
        unique_alerts.append(item)

    return sorted(unique_alerts, key=lambda item: item[0])



class EclipseAudioSupervisor:
    """One announcer per applied timeline. Individual camera STOPs never cancel it."""

    def __init__(self, play, log, *, clock_factory=RuntimeClock):
        self._play = play
        self._log = log
        self._clock_factory = clock_factory
        self._lock = threading.Lock()
        self._key = None
        self._stop = None
        self._thread = None

    def arm(self, circumstances_path, photo_path, *, simulate=False, speed=1.0, dry_run=False, clock_anchor=None, cancelled=lambda: False):
        # Read the frozen files while they still belong to the run. Only
        # circumstances and photo setup determine the global audio timeline.
        circumstances_data = circumstances_path.read_bytes()
        photo_data = photo_path.read_bytes()
        key = (hashlib.sha256(circumstances_data).digest(),
               hashlib.sha256(photo_data).digest(), bool(simulate),
               float(speed) if simulate else 1.0, bool(dry_run))
        with self._lock:
            if cancelled() or key == self._key:
                return False
            if self._stop is not None:
                self._stop.set()
            stop = threading.Event()
            thread = threading.Thread(target=self._run, daemon=True,
                                      name="global-eclipse-audio",
                                      args=(circumstances_data, photo_data, simulate, speed, dry_run, clock_anchor, stop))
            self._key, self._stop, self._thread = key, stop, thread
            try:
                thread.start()
            except BaseException:
                self._key = self._stop = self._thread = None
                raise
            return True

    def stop(self):
        # Never wait for ALSA while processing STOP ALL or shutting down a
        # camera. The stopped token also guards audio queued behind playback.
        with self._lock:
            if self._stop is not None:
                self._stop.set()
            self._key = self._stop = self._thread = None

    def _run(self, circumstances_data, photo_data, simulate, speed, dry_run, clock_anchor, stopped):
        try:
            circumstances = json.loads(circumstances_data)
            photo_setup = json.loads(photo_data)
            clock = self._clock_factory()
            if clock_anchor is not None and not simulate:
                clock.restore_anchor(clock_anchor)
            else:
                clock.configure(simulate, speed)
            if dry_run:
                date = clock.now().date().isoformat()
                circumstances.update(_date=date, _date_utc=date)
            timeline = build_timeline(circumstances, fallback_date=clock.now().date())
            schedule = build_phase_schedule(
                timeline, photo_setup,
                honor_timeline_bounds=circumstances.get("_debug_scenario") is True,
            )
            timeline = dict(timeline, TSTART=schedule.tstart, TMAX=schedule.tmax, TEND=schedule.tend)
            if simulate:
                clock.start_simulation(schedule.tstart - timedelta(seconds=30))
            alerts = phase_alerts(schedule, timeline)
            alerts.append((schedule.tend, "human_wav/sequence_ended.wav"))
            self._announce(alerts, clock, stopped)
        except Exception as exc:
            self._log(f"Global audio scheduler failed: {type(exc).__name__}: {exc}")

    def _announce(self, alerts, clock, stopped):
        # On a late START or runtime recovery never replay elapsed contacts.
        now = clock.now()
        pending = [item for item in alerts if item[0] >= now]
        self._log(f"INFO global_audio announcements={len(pending)}")
        for instant, filename in pending:
            while not stopped.is_set():
                remaining = (instant - clock.now()).total_seconds()
                if remaining <= 0:
                    break
                stopped.wait(min(0.1, remaining / clock.speed))
            if stopped.is_set():
                return
            # Never issue an overdue filter-removal cue after playback stalls.
            if filename == "filter_off.wav" and (clock.now() - instant).total_seconds() > 2.0:
                self._log("WARNING skipped overdue filter-off announcement")
                continue
            try:
                self._play(filename, stopped)
            except Exception as exc:
                self._log(f"WARNING audio playback failed: {filename}: {exc}")
