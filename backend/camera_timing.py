"""Persistent calibrated camera timing profiles.

Contract v3 stores only final guarded operational budgets. Contract-v1/v2 timing
documents remain readable for migration, but are never rewritten implicitly.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any

from backend.camera_timing_contract import validate_timing_contract_v3


@dataclass(frozen=True)
class CameraTimingProfile:
    """Measured/guarded camera timing values used by persistent timing loaders."""

    backend: str
    set_iso_ms: float = 0.0
    set_capturemode_ms: float = 0.0
    set_shutter_ms: float = 0.0
    trigger_single_lead_ms: float = 0.0
    trigger_single_duration_ms: float = 0.0
    bracket_press_lead_ms: float = 0.0
    bracket_release_ms: float = 0.0
    settle_idle_ms: float = 0.0
    bracket_atomic_ms_by_frames: dict[int, float] | None = None
    session_first_photo_overhead_ms: float = 0.0


_TIMING_FIELDS = (
    "set_iso_ms",
    "set_capturemode_ms",
    "set_shutter_ms",
    "trigger_single_lead_ms",
    "trigger_single_duration_ms",
    "bracket_press_lead_ms",
    "bracket_release_ms",
    "settle_idle_ms",
)


def _nonnegative_ms(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be numeric")

    result = float(value)

    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{field} must be finite and >= 0")

    return result


def load_camera_timing_profile(path: str | Path) -> CameraTimingProfile:
    path = Path(path)

    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    return _parse_camera_timing_profile(data)


def _parse_camera_timing_profile(data: Any) -> CameraTimingProfile:
    if not isinstance(data, dict):
        raise ValueError("camera timing profile must be an object")

    if data.get("config_type") != "camera_timing":
        raise ValueError("invalid camera timing config_type")

    backend = str(data.get("backend") or "").strip().lower()

    if not backend:
        raise ValueError("camera timing backend is required")

    contract = data.get("timing_contract")
    if isinstance(contract, dict) and contract.get("version") == 3:
        validate_timing_contract_v3(contract)
        # Ordinary v3 reservations are carried directly by audited SET/PHOTO
        # commands. The session-first PHOTO floor is different: only the final
        # chronological scheduler knows which physical PHOTO is first for a
        # RIG, so expose that one contract value here.
        return CameraTimingProfile(
            backend=backend,
            session_first_photo_overhead_ms=_nonnegative_ms(
                contract.get("session_first_photo_overhead_ms", 0),
                "session_first_photo_overhead_ms",
            ),
        )

    timing = data.get("timing")

    if not isinstance(timing, dict):
        raise ValueError("camera timing block is required")

    values = {
        field: _nonnegative_ms(
            timing.get(field, 0),
            field,
        )
        for field in _TIMING_FIELDS
    }

    raw_bracket_atomic = timing.get(
        "bracket_atomic_ms_by_frames",
        {},
    )

    if not isinstance(raw_bracket_atomic, dict):
        raise ValueError(
            "bracket_atomic_ms_by_frames must be an object"
        )

    bracket_atomic_ms_by_frames: dict[int, float] = {}

    for raw_frames, raw_duration in raw_bracket_atomic.items():
        try:
            frames = int(raw_frames)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "bracket_atomic_ms_by_frames keys must be integers"
            ) from exc

        if frames <= 0:
            raise ValueError(
                "bracket_atomic_ms_by_frames keys must be > 0"
            )

        bracket_atomic_ms_by_frames[frames] = _nonnegative_ms(
            raw_duration,
            f"bracket_atomic_ms_by_frames[{frames}]",
        )

    return CameraTimingProfile(
        backend=backend,
        bracket_atomic_ms_by_frames=bracket_atomic_ms_by_frames,
        **values,
    )


def load_camera_timing_document(path: str | Path) -> dict[str, Any]:
    """Return and validate the complete persistent document."""

    path = Path(path)

    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)

    # Validate exactly the document returned to the caller.
    _parse_camera_timing_profile(data)

    return data


__all__ = [
    "load_camera_timing_document",
    "load_camera_timing_profile",
]
