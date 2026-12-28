"""Camera-service adapter which fans IPC operations out across active rigs."""

from __future__ import annotations

from copy import copy
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, is_dataclass, replace
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping

from backend.exposure_model import MaterializedExposure
from backend.phase_trigger import CameraSettingsPending
from plugins.camera.base import CaptureResult
from scripts.camera_ipc_client import CameraIpcError, _sanitized_log_value
from services.camera_service import PreparedCapture


class CameraCaptureInterrupted(RuntimeError):
    """Normal capture preempted by emergency control."""


class CameraCaptureStopped(RuntimeError):
    """The runtime refused new camera work after an operator STOP."""


@dataclass(frozen=True)
class _PreparedRig:
    rig_id: int
    token_id: str
    watchdog_timeout_s: float | None = None


def _valid_watchdog_timeout(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 < value < float("inf"):
        return None
    return float(value)


class FanoutCameraAdapter:
    """Present the camera-service interface for all currently active IPC rigs."""

    def __init__(
        self,
        ipc_client: Any,
        log_fn: Callable[[str], None] = print,
        atmos_enabled_by_rig: Mapping[int, bool] | None = None,
        atmos_intent_transformer: (
            Callable[[int, Any], tuple[Any, bool]] | None
        ) = None,
        initialize_timeout_s: float | None = None,
    ) -> None:
        self._ipc = ipc_client
        self._initialize_timeout_s = initialize_timeout_s
        self._log = log_fn
        self._atmos_enabled_by_rig = atmos_enabled_by_rig or {}
        self._atmos_intent_transformer = atmos_intent_transformer
        # Keep the pool alive: creating one per operation adds avoidable latency at
        # precisely the point where the trigger is preparing or firing cameras.
        self._executor = ThreadPoolExecutor(max_workers=4)

    def close(self) -> None:
        self._executor.shutdown(wait=True)

    def initialize(
        self,
        *,
        aperture: str | None = None,
        iso: str | None = None,
        image_format: str = "RAW",
        white_balance: str = "Daylight",
        allow_initialization_pending: bool = False,
    ) -> None:
        rig_ids = self._active_rig_ids()
        futures = self._submit_all(
            rig_ids,
            self._ipc.initialize,
            aperture=aperture,
            iso=iso,
            image_format=image_format,
            white_balance=white_balance,
            **({"allow_initialization_pending": True} if allow_initialization_pending else {}),
            **({"timeout_s": self._initialize_timeout_s} if self._initialize_timeout_s is not None else {}),
        )
        self._collect("initialize", futures)

    def apply_phase_settings(
        self, aperture: str | None = None, iso: str | None = None
    ) -> None:
        rig_ids = self._active_rig_ids()
        futures = self._submit_all(
            rig_ids,
            self._ipc.apply_phase_settings,
            aperture=aperture,
            iso=iso,
        )
        results = self._collect("apply_phase_settings", futures)
        return any(bool(result) for _rig_id, result in results)

    def prepare_capture(self, intent: Any) -> PreparedCapture:
        rig_ids = self._active_rig_ids()
        intents_by_rig = {
            rig_id: self._prepare_intent_for_rig(rig_id, intent) for rig_id in rig_ids
        }
        futures = {
            rig_id: self._executor.submit(
                self._ipc.prepare_capture, rig_id, intents_by_rig[rig_id]
            )
            for rig_id in rig_ids
        }
        results = self._collect("prepare_capture", futures)

        prepared_rigs: list[_PreparedRig] = []
        successful: list[dict[str, Any]] = []
        materialized: list[MaterializedExposure] = []
        for rig_id, result in results:
            token_id = result.get("token_id") if isinstance(result, dict) else None
            if not isinstance(token_id, str):
                self._log_failure(
                    "prepare_capture", rig_id, ValueError("missing prepared token_id")
                )
                continue
            watchdog = _valid_watchdog_timeout(result.get("watchdog_timeout_s"))
            prepared_rigs.append(_PreparedRig(rig_id, token_id, watchdog))
            successful.append(result)
            plugin_name = result.get("plugin_name")
            exposures_s = result.get("exposures_s")
            request_id = result.get("request_id")
            iso_applied = result.get("iso_applied")
            corrections = result.get("corrections")
            warnings = result.get("warnings")
            if isinstance(plugin_name, str):
                materialized.append(
                    MaterializedExposure(
                        rig_id=rig_id,
                        plugin_name=plugin_name,
                        exposures_s=(
                            exposures_s
                            if isinstance(exposures_s, list)
                            and all(
                                isinstance(exposure, (int, float))
                                for exposure in exposures_s
                            )
                            else None
                        ),
                        iso_applied=(
                            iso_applied
                            if isinstance(iso_applied, str) and iso_applied
                            else None
                        ),
                        corrections=(
                            corrections
                            if isinstance(corrections, list)
                            and all(isinstance(item, str) for item in corrections)
                            else []
                        ),
                        warnings=(
                            warnings
                            if isinstance(warnings, list)
                            and all(isinstance(item, str) for item in warnings)
                            else []
                        ),
                        logical_request_id=(
                            request_id if isinstance(request_id, str) else None
                        ),
                    )
                )

        if not prepared_rigs:
            raise RuntimeError(
                "prepare_capture returned no valid prepared camera token"
            )

        estimates = [
            result["estimated_total_s"]
            for result in successful
            if isinstance(result.get("estimated_total_s"), (int, float))
        ]
        planned_counts = [
            result["planned_count"]
            for result in successful
            if isinstance(result.get("planned_count"), int)
        ]
        representative = max(
            successful,
            key=lambda result: result.get("estimated_total_s") or 0.0,
            default={},
        )
        return PreparedCapture(
            token=tuple(prepared_rigs),
            estimated_total_s=max(estimates, default=None),
            exposures_s=representative.get("exposures_s"),
            planned_count=max(planned_counts, default=None),
            plugin_name="fanout",
            materialized=materialized,
            long_first=any(item.get("long_first") is True for item in successful),
            watchdog_timeout_s=max((item.watchdog_timeout_s for item in prepared_rigs
                                    if item.watchdog_timeout_s is not None), default=None),
        )

    def _prepare_intent_for_rig(self, rig_id: int, intent: Any) -> Any:
        copied_intent = replace(intent) if is_dataclass(intent) else copy(intent)
        if not self._atmos_enabled_by_rig.get(rig_id):
            return copied_intent

        original_origin = getattr(copied_intent, "origin", None)
        if self._atmos_intent_transformer is None:
            return copied_intent
        transformed_intent, added = self._atmos_intent_transformer(
            rig_id, copied_intent
        )

        origin = "atmos" if added and original_origin != "emergency_totality" else original_origin
        if is_dataclass(transformed_intent):
            return replace(transformed_intent, origin=origin)
        setattr(transformed_intent, "origin", origin)
        return transformed_intent

    def discard_prepared(self, prepared: PreparedCapture) -> None:
        discard = getattr(self._ipc, "discard_prepared", None)
        if callable(discard):
            for item in prepared.token:
                try:
                    discard(item.rig_id, item.token_id)
                except Exception as exc:
                    self._log_failure("discard_prepared", item.rig_id, exc)

    def trigger_prepared(
        self, prepared: PreparedCapture, deadline: datetime | None = None
    ) -> CaptureResult:
        prepared_rigs = tuple(prepared.token)
        futures = {}
        for item in prepared_rigs:
            # Older prepared tokens expose only rig_id and token_id. Missing
            # watchdog metadata must keep the original IPC call contract.
            watchdog = _valid_watchdog_timeout(getattr(item, "watchdog_timeout_s", None))
            options = {"timeout_s": watchdog + 8.0, "await_atomic": True} if watchdog is not None else {}
            futures[item.rig_id] = self._executor.submit(
                self._ipc.trigger_prepared,
                item.rig_id,
                item.token_id,
                deadline=deadline,
                **options,
            )
        try:
            results = self._collect("trigger_prepared", futures)
        finally:
            # If the trigger request failed before the server consumed the
            # prepared token, release it explicitly.  If the shutter actually
            # fired and only the response was lost, trigger_prepared() already
            # consumed the token and this idempotent discard returns false.
            discard = getattr(self._ipc, "discard_prepared", None)
            if callable(discard):
                tokens_by_rig = {
                    item.rig_id: item.token_id
                    for item in prepared_rigs
                }
                for rig_id, future in futures.items():
                    if not future.done():
                        continue
                    try:
                        failed = future.exception() is not None
                    except Exception:
                        failed = True
                    if not failed:
                        continue
                    token_id = tokens_by_rig.get(rig_id)
                    if token_id is None:
                        continue
                    try:
                        discard(rig_id, token_id)
                    except Exception as exc:
                        self._log_failure(
                            "discard_prepared",
                            rig_id,
                            exc,
                        )

        return self._capture_result(
            "trigger_prepared",
            results,
        )

    def shoot_speed_list(
        self,
        speeds: Iterable[str],
        photo_num_start: int = 0,
        deadline: datetime | None = None,
        slowest_override_seconds: float | None = None,
    ) -> CaptureResult:
        rig_ids = self._active_rig_ids()
        futures = self._submit_all(
            rig_ids,
            self._ipc.shoot_speed_list,
            list(speeds),
            photo_num_start=photo_num_start,
            deadline=deadline,
            slowest_override_seconds=slowest_override_seconds,
        )
        return self._capture_result(
            "shoot_speed_list", self._collect("shoot_speed_list", futures)
        )

    def _active_rig_ids(self) -> tuple[int, ...]:
        rig_ids = tuple(self._ipc.list_active_camera_rigs()["rig_ids"])
        if not rig_ids:
            raise RuntimeError("camera IPC session has no active camera RIG")
        return rig_ids

    def _submit_all(
        self,
        rig_ids: Iterable[int],
        operation: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> dict[int, Future[Any]]:
        return {
            rig_id: self._executor.submit(operation, rig_id, *args, **kwargs)
            for rig_id in rig_ids
        }

    def _collect(
        self, operation: str, futures: dict[int, Future[Any]]
    ) -> list[tuple[int, Any]]:
        if not futures:
            raise RuntimeError(f"{operation} has no active camera RIG")
        results = []
        failures = []
        for rig_id, future in futures.items():
            try:
                results.append((rig_id, future.result()))
            except Exception as exc:
                failures.append((rig_id, exc))
                self._log_failure(operation, rig_id, exc)
        if not results:
            if operation in {"prepare_capture", "trigger_prepared", "shoot_speed_list"} and all(
                isinstance(exc, CameraIpcError) and exc.code == "STOP_REQUESTED"
                for _, exc in failures
            ):
                raise CameraCaptureStopped("Capture admission stopped") from None
            if operation in {"prepare_capture", "trigger_prepared", "shoot_speed_list"} and all(
                isinstance(exc, CameraIpcError) and exc.code == "CAPTURE_PREEMPTED"
                for _, exc in failures
            ):
                raise CameraCaptureInterrupted("Capture preempted") from None
            if operation == "initialize" and all(
                isinstance(exc, CameraIpcError) and exc.initialization_pending
                for _, exc in failures
            ):
                raise CameraSettingsPending("Camera initialization pending (code=BUSY)") from None
            # Never convert a complete camera outage into an apparently valid
            # empty fan-out result (for example CaptureResult 0/0).  Do not
            # embed the raw exception text or preserve it as __cause__: IPC
            # errors may contain protocol payload fragments, token ids or
            # newlines which are deliberately sanitized by _log_failure().
            rig_id, exc = failures[0]
            failure_code = (
                exc.code
                if isinstance(exc, CameraIpcError)
                else type(exc).__name__
            )
            raise RuntimeError(
                f"{_sanitized_log_value(operation)} failed on every active "
                f"camera RIG (first failure: RIG "
                f"{_sanitized_log_value(rig_id)}, "
                f"code={_sanitized_log_value(failure_code)})"
            ) from None
        return results

    def _capture_result(
        self, operation: str, results: list[tuple[int, Any]]
    ) -> CaptureResult:
        frames = []
        planned = []
        details = []
        recovery_required = False
        for rig_id, result in results:
            if not isinstance(result, dict):
                self._log_failure(operation, rig_id, ValueError("invalid capture result"))
                continue
            if isinstance(result.get("frames"), int):
                frames.append(result["frames"])
            if isinstance(result.get("planned"), int):
                planned.append(result["planned"])
            if isinstance(result.get("detail"), str):
                details.append(result["detail"])
                if result["detail"] == "partial_failure" and result.get("recovery_required") is not False:
                    recovery_required = True

        if not frames and not planned:
            raise RuntimeError(
                f"{operation} returned no valid camera capture result"
            )

        # Preserve the hard-deadline decision made by the camera plugin.
        # Losing this marker makes the Trigger interpret a safe truncation as
        # a camera failure and immediately retry the same impossible capture.
        detail = "partial_failure" if "partial_failure" in details else "interrupted" if "interrupted" in details else "timing_skip" if "timing_skip" in details else "deadline" if "deadline" in details else "fanout"
        return CaptureResult(
            frames=max(frames, default=0),
            planned=max(planned, default=0),
            detail=detail,
            recovery_required=recovery_required,
        )

    def _log_failure(self, operation: str, rig_id: int, exc: Exception) -> None:
        if isinstance(exc, CameraIpcError) and exc.logged:
            return
        code = exc.code if isinstance(exc, CameraIpcError) else type(exc).__name__
        self._log(
            f"CAMERA_IPC_ERROR code={_sanitized_log_value(code)} "
            f"operation={_sanitized_log_value(operation)} "
            f"rig_id={_sanitized_log_value(rig_id)} "
            f"message={_sanitized_log_value(exc)}"
        )


__all__ = ["FanoutCameraAdapter"]
