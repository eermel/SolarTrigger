"""Per-child capture accounting; never infer a successful shutter from SET."""
from datetime import datetime, timezone
import json

PREFIX = "TRIGGER_CAPTURE_HEALTH "
COUNTERS = ("confirmed_frames", "capture_errors", "missed_captures",
            "missed_frames", "deadline_truncations", "consecutive_failures",
            "scheduler_recoveries", "deadline_omitted_frames")


class CaptureHealth:
    def __init__(self, log):
        self.log = log
        self.state = {key: 0 for key in COUNTERS}
        self.state.update(last_capture_utc=None, last_capture_error=None,
                          capture_health="waiting")

    def publish(self, *, final=False):
        self.log(PREFIX + json.dumps(dict(self.state, final=bool(final)), separators=(",", ":")))

    def capture(self, frames, planned, *, deadline=False, fault=False):
        frames = max(0, int(frames or 0))
        missing = max(0, int(planned) - frames) if planned is not None else 0
        self.state["confirmed_frames"] += frames
        if frames:
            self.state["last_capture_utc"] = datetime.now(timezone.utc).isoformat()
        if fault:
            self.error(f"PHOTO group failure: reported {frames}/{planned}", missed=1,
                       missing=missing, publish=False)
            if frames:
                self.state["capture_health"] = "degraded"
        elif deadline:
            # Expected safety behavior at a phase boundary, not a camera fault.
            self.state["deadline_truncations"] += 1
            self.state["deadline_omitted_frames"] += missing
            if frames:
                self.state["consecutive_failures"] = 0
                self.state["capture_health"] = "running"
        elif not frames or missing:
            self.error(f"PHOTO confirmed {frames}/{planned}", missed=1,
                       missing=missing, publish=False)
            if frames:
                self.state["capture_health"] = "degraded"
        else:
            self.state["consecutive_failures"] = 0
            self.state["capture_health"] = "running"
        self.publish()

    def error(self, detail, *, missed=0, missing=0, publish=True):
        self.state["capture_errors"] += 1
        self.state["missed_captures"] += missed
        self.state["missed_frames"] += missing
        self.state["consecutive_failures"] += 1
        self.state["last_capture_error"] = str(detail)[:500]
        self.state["capture_health"] = "camera_unavailable" if (
            self.state["consecutive_failures"] >= 2
        ) else "degraded"
        if publish:
            self.publish()

    def skipped(self, count):
        self.state["missed_captures"] += max(0, int(count))
        if self.state["capture_health"] != "camera_unavailable":
            self.state["capture_health"] = "degraded"
        self.publish()


def merge_health(previous, current):
    """Combine absolute snapshots from successive child incarnations."""
    merged = dict(current)
    if previous.get("history_incomplete"):
        merged["history_incomplete"] = True
    for field in COUNTERS:
        if field == "consecutive_failures":
            continue
        merged[field] += previous.get(field, 0)
    if not current["last_capture_utc"]:
        merged["last_capture_utc"] = previous.get("last_capture_utc")
    if not current["last_capture_error"]:
        merged["last_capture_error"] = previous.get("last_capture_error")
    return merged


def decode_health(line):
    if not line.startswith(PREFIX):
        return None
    data = json.loads(line[len(PREFIX):])
    if not isinstance(data, dict) or any(
        type(data.get(key)) is not int or data[key] < 0 for key in COUNTERS
    ):
        raise ValueError("Invalid capture counters")
    if data.get("capture_health") not in {"waiting", "running", "degraded", "camera_unavailable"}:
        raise ValueError("Invalid capture health")
    for field in ("last_capture_utc", "last_capture_error"):
        if data.get(field) is not None and not isinstance(data[field], str):
            raise ValueError("Invalid capture health text")
    if type(data.get("final")) is not bool:
        raise ValueError("Invalid capture final marker")
    return {key: data.get(key) for key in (*COUNTERS, "capture_health", "final",
                                            "last_capture_utc", "last_capture_error")}


def incomplete(health):
    return bool(health and (not health["confirmed_frames"]
                            or health["capture_errors"] or health["missed_captures"]
                            or health["scheduler_recoveries"]))
