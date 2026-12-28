#!/usr/bin/env python3
"""
camera_plugins/base.py
Version : 1.0.00

Contrat commun a tous les plugins d'appareil photo.

Le moteur (eclipse_trigger) ne connait aucun modele de boitier : il detecte
la camera, demande au registre le plugin qui correspond, puis dialogue
uniquement via l'interface CameraPlugin ci-dessous. Ajouter un boitier =
ecrire un nouveau plugin qui herite de CameraPlugin, sans toucher au moteur.

Une "sequence de vitesses" est decrite de facon uniforme par (v_max, v_min,
step_il) : de la vitesse la plus RAPIDE a la plus LENTE, par pas de step_il IL.
Chaque plugin traduit cela comme il peut :
  - Nikon : photo par photo (une vue par vitesse).
  - Sony  : bracket(s) continu(s) internes, ou photo unique si une seule vitesse.
"""

from abc import ABC, abstractmethod
import math
from statistics import median
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from services.camera_service import CaptureIntent, PreparedCapture


def _parse_speed(value):
    value = str(value).strip()
    if "/" in value:
        numerator, denominator = value.split("/", 1)
        return float(numerator) / float(denominator)
    return float(value)


def _normalized_speed_plan(speeds, tolerance_il=0.12):
    """Normalize an explicit speed list for the default capture adapter."""
    unique = {str(speed): _parse_speed(speed) for speed in speeds}
    ordered = sorted(unique.items(), key=lambda item: item[1])
    if len(ordered) == 1:
        return ordered[0][0], ordered[0][0], 1.0, True

    evs = [math.log2(seconds) for _, seconds in ordered]
    differences = [
        evs[index + 1] - evs[index]
        for index in range(len(evs) - 1)
    ]
    step_il = median(differences)
    regular = all(
        abs(difference - step_il) <= tolerance_il
        for difference in differences
    )
    return ordered[0][0], ordered[-1][0], float(step_il), regular


def seconds_until_deadline(deadline):
    """Seconds remaining until a deadline.

    Numeric deadlines are monotonic timestamps and are the preferred trigger
    contract. Datetime support is kept only for compatibility with standalone
    plugin tests/tools.
    """
    if deadline is None:
        return None
    if isinstance(deadline, (int, float)):
        return float(deadline) - time.monotonic()
    from datetime import datetime, timezone
    if deadline.tzinfo is None:
        current = datetime.now(timezone.utc).replace(tzinfo=None)
    else:
        current = datetime.now(deadline.tzinfo)
    return (deadline - current).total_seconds()


class CaptureResult:
    """Compte-rendu d'une sequence de prises de vue."""
    def __init__(self, frames=0, planned=0, detail=None, *, recovery_required=None):
        self.frames = frames        # vues effectivement declenchees/detectees
        self.planned = planned      # vues prevues par le plan
        self.detail = detail or ""  # texte court pour le log
        self.recovery_required = (self.detail == "partial_failure" if recovery_required is None
                                  else bool(recovery_required))

    def __repr__(self):
        return f"<CaptureResult {self.frames}/{self.planned} {self.detail!r}>"


class CameraPlugin(ABC):
    """Interface que chaque plugin d'appareil doit implementer.

    Le plugin recoit une fonction de log (log_fn) pour ecrire dans le meme flux
    que le moteur, et l'objet camera gphoto2 deja initialise."""

    #: nom lisible du plugin (pour les logs)
    name = "generic"

    def __init__(self, camera, log_fn=print):
        self.camera = camera
        self.log = log_fn

    def get_vibration_capabilities(self):
        """Return plugin-controllable vibration mitigation capabilities."""
        return {}

    # ------------------------------------------------------------------ #
    # Detection
    # ------------------------------------------------------------------ #
    @staticmethod
    @abstractmethod
    def matches(model_string):
        """Retourne True si ce plugin sait piloter le boitier dont le modele
        gphoto2 est `model_string` (ex. 'Sony ILCE-7M5 (PC Control)')."""
        raise NotImplementedError

    # ------------------------------------------------------------------ #
    # Initialisation des reglages (bloc d'init au lancement de la sequence)
    # ------------------------------------------------------------------ #
    @abstractmethod
    def init_settings(self, aperture=None, iso=None, image_format="RAW",
                      white_balance="Daylight"):
        """Force le boitier dans un etat connu : mode M, focus manuel, format,
        ISO, ouverture, balance des blancs, cible d'enregistrement carte, etc.
        Chaque plugin connait les noms de config propres a sa marque."""
        raise NotImplementedError

    # ------------------------------------------------------------------ #
    # Coeur : prendre une sequence de vitesses
    # ------------------------------------------------------------------ #
    @abstractmethod
    def set_exposure_settings(self, aperture=None, iso=None):
        """Update only phase-dependent exposure base settings.

        This deliberately excludes model-specific transport/capture-mode setup,
        which remains owned by the plugin.
        """
        raise NotImplementedError

    def set_parameter(self, parameter, value, fallback_parameter=None):
        """Apply one physical camera setting from an execution plan."""
        raise NotImplementedError(
            f"{self.name} does not implement execution-plan SET"
        )

    def execute_photo(self, params):
        """Execute one atomic PHOTO command from an execution plan."""
        raise NotImplementedError(
            f"{self.name} does not implement execution-plan PHOTO"
        )

    def get_battery_level(self):
        """Return battery percentage as int when the camera exposes it."""
        try:
            cfg = self.camera.get_config()
            for name in ("batterylevel", "battery", "Battery Level"):
                try:
                    raw = cfg.get_child_by_name(name).get_value()
                    return int(float(str(raw).strip().rstrip("%")))
                except Exception:
                    continue
        except Exception:
            pass
        return None

    def sync_datetime(self, ref):
        """Report that camera date/time synchronization is unsupported."""
        return {
            "status": "unsupported",
            "datetime_synced": False,
            "timezone_synced": False,
            "datetime_applied": None,
            "timezone_name": getattr(ref, "timezone_name", None) or None,
            "utc_offset_minutes": getattr(ref, "utc_offset_minutes", None) or None,
            "message": f"Date/time synchronization is unsupported by {self.name}",
            "plugin": self.name,
        }

    def prepare_capture(self, intent):
        """Build a shutter-free plan for a later :meth:`trigger_prepared`.

        The default implementation only records the generic speed plan. Camera
        plugins may override this hook to select modes, pre-arm brackets, and
        compute more accurate duration/exposure estimates without firing the
        shutter.
        """
        from services.camera_service import PreparedCapture

        deadline = intent.deadline

        if intent.exposure_plan is not None:
            plan = tuple(
                (str(item["shutter"]), int(item["iso"]))
                for item in intent.exposure_plan
            )
            if not plan:
                raise ValueError("capture exposure plan is empty")

            return PreparedCapture(
                token=("exposure_plan", plan, deadline),
                estimated_total_s=None,
                exposures_s=[
                    _parse_speed(speed)
                    for speed, _iso in plan
                ],
                planned_count=len(plan),
                plugin_name=self.name,
                materialized=[
                    {"shutter": speed, "iso": iso}
                    for speed, iso in plan
                ],
            )

        if intent.speeds:
            speeds = [str(speed) for speed in intent.speeds]
            fastest, slowest, step_il, regular = _normalized_speed_plan(speeds)
            if regular:
                token = ("speeds", fastest, slowest, step_il, deadline)
            else:
                token = ("singles", tuple(speeds), deadline)
            planned_count = len(speeds)
        else:
            fastest = intent.shutter_max or intent.shutter_min
            slowest = intent.shutter_min or intent.shutter_max
            if fastest is None:
                raise ValueError("capture intent contains no shutter speeds")
            token = (
                "speeds",
                str(fastest),
                str(slowest),
                float(intent.step_ev) if intent.step_ev is not None else 1.0,
                deadline,
            )
            planned_count = 1 if fastest == slowest else None

        return PreparedCapture(
            token=token,
            estimated_total_s=None,
            exposures_s=None,
            planned_count=planned_count,
            plugin_name=self.name,
        )

    def trigger_prepared(self, prepared, deadline=None):
        """Execute a plan returned by :meth:`prepare_capture`.

        Plugins that override preparation may also override this method to
        trigger their pre-armed, model-specific capture operation.
        """
        mode, *values = prepared.token

        if mode == "exposure_plan":
            plan, prepared_deadline = values
            effective_deadline = (
                deadline if deadline is not None else prepared_deadline
            )

            frames = 0
            current_iso = None

            for speed, iso in plan:
                if (
                    effective_deadline is not None
                    and seconds_until_deadline(effective_deadline) <= 0
                ):
                    break

                iso_value = str(iso)
                if iso_value != current_iso:
                    self.set_exposure_settings(iso=iso_value)
                    current_iso = iso_value

                result = self.shoot_single(
                    speed,
                    photo_num=frames,
                    deadline=effective_deadline,
                )
                frames += result.frames

            return CaptureResult(
                frames=frames,
                planned=len(plan),
                detail="per-exposure shutter/ISO plan",
            )

        if mode == "speeds":
            fastest, slowest, step_il, prepared_deadline = values
            return self.shoot_speeds(
                fastest,
                slowest,
                step_il,
                deadline=deadline if deadline is not None else prepared_deadline,
            )
        if mode == "singles":
            speeds, prepared_deadline = values
            effective_deadline = (
                deadline if deadline is not None else prepared_deadline
            )
            frames = 0
            for speed in speeds:
                result = self.shoot_single(
                    speed,
                    photo_num=frames,
                    deadline=effective_deadline,
                )
                frames += result.frames
            return CaptureResult(
                frames=frames,
                planned=len(speeds),
                detail="explicit speed list",
            )
        raise ValueError(f"unsupported prepared capture mode: {mode!r}")

    @abstractmethod
    def shoot_speeds(self, v_max, v_min, step_il, photo_num_start=0,
                     deadline=None):
        """Prend la plage [v_max (rapide) .. v_min (lente)] par pas step_il IL.
        v_max == v_min -> une seule vue.
        `deadline` (datetime|None) : ne pas demarrer une prise qui finirait
        apres cette heure. Retourne un CaptureResult."""
        raise NotImplementedError

    # ------------------------------------------------------------------ #
    # Utilitaire optionnel : une seule vue a une vitesse donnee (ex. 8 s)
    # ------------------------------------------------------------------ #
    def shoot_single(self, speed, photo_num=0, deadline=None):
        """Prend UNE vue a la vitesse `speed`. Par defaut, delegue a
        shoot_speeds avec v_max == v_min ; un plugin peut surcharger."""
        return self.shoot_speeds(speed, speed, 1.0,
                                 photo_num_start=photo_num, deadline=deadline)
