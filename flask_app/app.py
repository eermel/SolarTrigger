"""
SolarEclipse Portal — app.py
Flask + Flask-SocketIO
Version : 6.0.0
Date    : 2026-08-19

Changelog :
  3.0.68 - eclipse_trigger v3.9.22 : countdown en alertes individuelles
  3.0.67 - eclipse_trigger v3.9.21 : fix pkill + camera UnboundLocalError
  2.53 - Suppression des routes /api/debug/logs et /api/debug/logs/clear

Persistance :
  var/state/state.json              → état persistant
  var/logs/logs_buffer.jsonl          → ring buffer des logs
  var/generated/todayeclipse.json     → circonstances générées

À la reconnexion d'un client :
  - État GPS complet restauré
  - Éclipse calculée restaurée
  - 500 dernières lignes de log renvoyées
  - Local time + UTC en temps réel
"""

import json
import re
from copy import deepcopy

# Détecte la couleur ANSI puis la supprime — mapping vers les niveaux CSS du portail
_ANSI_ESCAPE = re.compile(r'\x1b\[[0-9;]*m')

def _clean(line):
    """Supprime les codes couleur ANSI d'une ligne de log."""
    return _ANSI_ESCAPE.sub('', line)

def _ansi_to_level(line):
    """
    Lit le premier code ANSI de la ligne et retourne le niveau CSS correspondant.
    Mapping basé sur les Colors du trigger :
      \033[1;32m  vert     → success   (phases, connexion, init)
      \033[1;34m  bleu     → gps       (Camera Settings)
      \033[1;33m  jaune    → warning   (Start Capture, compteurs)
      \033[38;2;255;127;0m orange → orange  (sons, watchdog reprise)
      \033[38;5;198m pink  → pink     (messages temps C1/C2...)
      \033[1;31m  rouge    → error    (erreurs)
      (rien)                → info     (texte neutre)
    """
    m = re.search(r'\x1b\[([0-9;]*)m', line)
    if not m:
        return "info"
    code = m.group(1)
    if code in ("1;32", "32"):       return "success"   # vert
    if code in ("1;34", "34"):       return "gps"       # bleu
    if code in ("1;33", "33"):       return "warning"   # jaune
    if "255;127;0" in code:          return "orange"    # orange
    if code in ("38;5;198",):        return "pink"      # rose
    if code in ("1;31", "31"):       return "error"     # rouge
    return "info"
import logging
import os
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone, timedelta
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

try:
    from backend.gphoto_runtime import import_gphoto2
    gp = import_gphoto2()
except ModuleNotFoundError:
    gp = None
from flask import Flask, jsonify, request, send_from_directory
from flask_socketio import SocketIO, emit

def calculate_timezone_from_coords(lat, lon, eclipse_date=None):
    """
    Calcule le timezone courant (DST inclus) à partir des coordonnées GPS.
    eclipse_date : datetime ou str ISO (ex: '2026-08-12') — si fourni, le DST
                   est calculé à la DATE DE L'ÉCLIPSE et non à la date système.
                   Cela garantit que le JSON sauvegardé aujourd'hui sera correct
                   le jour J, même si l'heure d'été a changé entre les deux.
    Utilise timezonefinder si disponible (précis, DST correct).
    Sinon, fallback sur une approximation par longitude + règles DST européennes.
    Retourne l'offset total en heures (ex: 2 pour UTC+2, -5 pour UTC-5).
    """
    # Résoudre la date de référence pour le calcul DST
    if eclipse_date is not None:
        if isinstance(eclipse_date, str):
            try:
                ref_date = datetime.strptime(eclipse_date[:10], "%Y-%m-%d").replace(
                    tzinfo=timezone.utc)
            except ValueError:
                ref_date = datetime.now(timezone.utc)
        elif isinstance(eclipse_date, datetime):
            ref_date = eclipse_date if eclipse_date.tzinfo else \
                       eclipse_date.replace(tzinfo=timezone.utc)
        else:
            ref_date = datetime.now(timezone.utc)
    else:
        ref_date = datetime.now(timezone.utc)

    # ── Tentative avec timezonefinder (pip install timezonefinder) ────────────
    try:
        from timezonefinder import TimezoneFinder
        import pytz
        tf = TimezoneFinder()
        tz_name = tf.timezone_at(lat=lat, lng=lon)
        if tz_name:
            tz = pytz.timezone(tz_name)
            # Localiser à la DATE DE L'ÉCLIPSE pour le bon DST
            ref_local = ref_date.astimezone(tz)
            offset_h  = ref_local.utcoffset().total_seconds() / 3600
            src = "eclipse" if eclipse_date is not None else "system"
            log.info(f"Timezone : {tz_name} → UTC{offset_h:+.1f} "
                     f"(DST calculated for {src} date: {ref_date.strftime('%Y-%m-%d')})")
            return offset_h
    except ImportError:
        pass  # timezonefinder non installé → fallback
    except Exception as e:
        log.warning(f"timezonefinder error: {e} → longitude fallback")

    # ── Fallback : approximation longitude + DST européen ────────────────────
    base_offset = round(lon / 15.0)
    base_offset = max(-12, min(14, base_offset))

    def _last_sunday(year, month):
        """Retourne la date du dernier dimanche du mois donné."""
        import calendar
        last_day = calendar.monthrange(year, month)[1]
        d = datetime(year, month, last_day, tzinfo=timezone.utc)
        offset = (d.weekday() + 1) % 7   # 0 = dimanche
        return d - timedelta(days=offset)

    # DST Europe : actif du dernier dimanche de mars 01:00 UTC
    #              au dernier dimanche d'octobre 01:00 UTC
    dst_start = _last_sunday(ref_date.year, 3).replace(hour=1)
    dst_end   = _last_sunday(ref_date.year, 10).replace(hour=1)
    dst_active = dst_start <= ref_date < dst_end

    src = "eclipse" if eclipse_date is not None else "system"
    log.info(f"Timezone fallback longitude : UTC{base_offset:+d}, "
             f"DST {'active' if dst_active else 'inactive'} "
             f"({src} date: {ref_date.strftime('%Y-%m-%d')})")

    # Europe (longitude -10° à +40°, latitude > 35°)
    if -10 <= lon <= 40 and lat > 35:
        winter_offset = 1 if lon < 22 else 2
        return winter_offset + (1 if dst_active else 0)

    # Amérique du Nord approximative
    if -130 <= lon <= -60 and 25 <= lat <= 70:
        return base_offset + (1 if dst_active else 0)

    # Reste du monde : pas de DST
    return base_offset

# ── Chemins ────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent

# Le package source place app.py dans flask_app/, tandis que l'installation
# de production place app.py directement à la racine applicative.
PROJECT_DIR = (
    BASE_DIR.parent
    if BASE_DIR.name == "flask_app"
    else BASE_DIR
)

TRIGGER_DIR    = PROJECT_DIR
SCRIPTS_DIR    = PROJECT_DIR / "scripts"
TRIGGER_SCRIPT = SCRIPTS_DIR / "eclipse_trigger.py"
CALC_SCRIPT    = SCRIPTS_DIR / "eclipse_calculator_py.py"
GPS_SCRIPT     = SCRIPTS_DIR / "gps_sync.py"
GPS_CONFIG_FILE = TRIGGER_DIR / "configs" / "gps_default.json"
MOUNT_CONFIG_FILE = TRIGGER_DIR / "configs" / "mount_default.json"
SOUNDS_DIR     = TRIGGER_DIR / "Sounds"
STATIC_DIR     = BASE_DIR / "static"
STATIC_SOUNDS  = STATIC_DIR / "sounds"

LOG_BUFFER_SIZE = 500   # lignes conservées en mémoire et sur disque

# Backend v6 : Flask est un adaptateur HTTP/SocketIO.
if str(TRIGGER_DIR) not in sys.path:
    sys.path.insert(0, str(TRIGGER_DIR))

from backend.runtime_paths import (
    CONFIGS_DIR as PRODUCT_CONFIGS_DIR,
    GENERATED_DIR,
    LOGS_BUFFER_FILE,
    STATE_FILE,
    TODAY_ECLIPSE_FILE,
    VAR_DIR,
    ensure_var_layout,
)

ensure_var_layout()
JSON_FILE = TODAY_ECLIPSE_FILE

from backend.state_store import StateStore
from backend.event_log import EventLog
from backend.gps_controller import GpsController
from backend.devices import CATEGORIES as DEVICE_CATEGORIES
from backend.devices import detect_all, detect_gps, normalize_selection, ttl_expired
from backend.device_identity import identity_key
from backend import rig_trace
from backend import audio_service
from backend.rig_trace_log import get_default_log
from backend.device_inventory import (
    build_display_labels,
    get_cached_inventory,
    refresh_inventory,
    usb_presence_signature,
    usb_device_details,
)
from backend.eclipse_engine import loader as eclipse_loader
from backend.preview_context import load_eclipse_context
from backend.atmo import interpolate_altitude
from backend.camera_model_resolution import resolve_sensor_entry
from backend.camera_profiles import (
    exposure_planning_capabilities,
    exposure_ui_capabilities,
)
from backend.sensor_db import load_sensor_db
from backend.preview_materializer import (
    PreviewMaterializationError,
    apply_atmos_if_enabled,
    assemble_exposures_s,
    build_exposure_diff_lines,
    compute_iso_and_corrections,
    expand_executable_shutters,
    format_photo_shutter,
    normalize_intent_plan,
    resolve_policy,
)
from backend.motion_exposure_policy import (
    DEFAULT_SENSOR_DB_PATH,
    compute_motion_exposure_ceiling,
    materialize_exposure_plan,
)
from backend.preview_request import validate_payload as validate_preview_request
from backend.rig_config import (
    atmospheric_attenuation_enabled,
    canonical_rig_defaults,
    save as save_rig_config,
    validate as validate_rig_config,
)
from backend.rig_manager import RigManager
from backend.dryrun_circumstances import generate_debug_now, generate_dryrun_today

from backend.rig_runtime import (
    _resolve_rig_config_file,
    get_rig_manager,
    load_rig_configuration,
    normalize_rigs_for_ui,
    reload_rig_manager,
)
from backend.camera_worker_runtime import get_camera_worker_runtime
from backend.focuser_worker_runtime import get_focuser_worker_runtime
from backend.generic_worker import BusyDeviceError
from backend.mount_worker_runtime import get_mount_worker_runtime
from backend.trigger_service import (
    TriggerService,
    TriggerValidationError,
    validate_trigger_gps_state,
)
from backend.trigger_start_preflight import (
    prepare_trigger_hardware,
    prepare_trigger_hardware_batch,
)
from backend.runtime_rpc import (
    RemoteTriggerService,
    RuntimeOutcomeUnknownError,
    RuntimeRpcError,
    runtime_client_enabled,
)
from backend.timezone_service import calculate_timezone_from_coords as _backend_timezone
from services.camera_service import _normalized_speed_plan
from services.focuser_service import FocuserService
from services.mount_service import MountService
from plugins.mount.indi_client import IndiClientError

# ── Flask ──────────────────────────────────────────────────────────────────────
app = Flask(__name__, static_folder=str(STATIC_DIR),
            template_folder=str(BASE_DIR / "templates"))
app.config["SECRET_KEY"] = "solareclipse2026"
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading",
                    logger=False, engineio_logger=False)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("solareclipse")

# ── Backend application services ───────────────────────────────────────────────
def _load_mount_plugin_config():
    """Load the optional mount plugin settings without blocking startup."""
    try:
        with MOUNT_CONFIG_FILE.open(encoding="utf-8") as config_file:
            mount_config = json.load(config_file)
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Unable to load mount_default.json: %s", exc)
        return {}

    if not isinstance(mount_config, dict):
        log.warning("Invalid mount_default.json configuration: expected a JSON object")
        return {}
    if "plugin" in mount_config and not isinstance(mount_config["plugin"], str):
        log.warning("Invalid mount_default.json configuration: 'plugin' must be a string")
        return {}
    plugin_config = mount_config.get("plugin_config", {})
    if not isinstance(plugin_config, dict):
        log.warning("Invalid mount_default.json configuration: 'plugin_config' must be an object")
        return {}
    return plugin_config


def _create_mount_service():
    return MountService(
        _state_store,
        log_fn=lambda message: log.info(message),
        config=_load_mount_plugin_config(),
    )


class _LegacyRig1ProcessServiceProxy:
    """Compatibility facade routing legacy device APIs through RIG 1 workers.

    The historical /api/mount/* and /api/focuser/* endpoints predate the
    multi-RIG API and are semantically bound to RIG 1.  Keeping this facade
    allows those routes and their HTTP contracts to remain unchanged while
    ensuring that hardware calls use the same supervised process boundary as
    the per-RIG endpoints.
    """

    def __init__(self, device_type):
        if device_type not in {"mount", "focuser"}:
            raise ValueError(f"unsupported legacy device type: {device_type}")
        self._device_type = device_type

    def _worker(self):
        if self._device_type == "mount":
            runtime = get_mount_worker_runtime(
                log_fn=log.info,
                state_path=STATE_FILE,
            )
        else:
            runtime = get_focuser_worker_runtime(
                log_fn=log.info,
                state_path=STATE_FILE,
            )

        runtime.reconcile(load_rig_configuration())
        worker = runtime.get_for_rig(1)

        if worker is None:
            raise RuntimeError(
                f"{self._device_type} is not configured for rig 1"
            )

        return worker

    def __getattr__(self, name):
        # Resolve the worker for every operation.  Runtime reconciliation keeps
        # the persistent process when configuration is unchanged and replaces
        # it safely when the RIG binding changes.
        return getattr(self._worker(), name)


_state_store = StateStore(STATE_FILE)
_state = _state_store.data
_state_lock = _state_store.lock

# Legacy routes deliberately keep using these names.  They now point at
# process-isolated RIG 1 workers instead of owning hardware services directly.
_focuser_service = _LegacyRig1ProcessServiceProxy("focuser")
_mount_service = _LegacyRig1ProcessServiceProxy("mount")
_event_log = EventLog(LOGS_BUFFER_FILE, LOG_BUFFER_SIZE,
                      emit_fn=lambda event, payload: socketio.emit(event, payload))
_log_buffer = _event_log.buffer
_log_lock = _event_log.lock
_runtime_relay_lock = threading.RLock()
_runtime_relay_id = None
_runtime_log_cursor = 0
_runtime_event_cursor = 0
_calc_proc = None
_calc_lock = threading.Lock()
_camera_sync_lock = threading.Lock()
_device_detection_lock = threading.Lock()
_device_detection_cache = {}
_mount_selection_warmup_lock = threading.Lock()
_mount_selection_generation_lock = threading.Lock()
_mount_selection_generation = 0

# Successful hardware preflight is consumed exactly once by the immediately
# following sequence START.  This lets the UI preflight every active RIG before
# starting any of them, without repeating slow camera/mount I/O afterward.
_trigger_preflight_lock = threading.Lock()
_trigger_preflight_tokens = {}
_TRIGGER_PREFLIGHT_TTL_S = 120.0

_DEVICE_DETECTION_TIMEOUTS = {
    "camera": 2.0,
    "gps": 2.0,
    "focuser": 2.0,
    "mount": 2.0,
}

def _load_state(): return _state_store.data
def _save_state():
    try: _state_store.save()
    except Exception as e: log.warning(f"Unable to save state.json: {e}")
def _load_log_buffer(): _event_log.reset()
def _append_log(text, level="info", source="system", rig_id=None):
    return _event_log.append(text, level, source, rig_id=rig_id)
def _trim_log_file(): _event_log.trim_forever()

_UI_CONFIG_DEFAULTS = {
    "debug_tab_visible": True,
    "logs_visible": True,
}


def _normalized_ui_config(value=None):
    result = dict(_UI_CONFIG_DEFAULTS)
    if isinstance(value, dict):
        for key in _UI_CONFIG_DEFAULTS:
            raw = value.get(key)
            if isinstance(raw, bool):
                result[key] = raw
    return result


@app.route("/api/ui-config", methods=["GET", "POST"])
def api_ui_config():
    if request.method == "GET":
        return jsonify(
            _normalized_ui_config(_state_store.snapshot("ui_config"))
        )

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({
            "error": "UI configuration payload must be an object.",
            "code": "UI_CONFIG_INVALID",
        }), 400

    unknown = set(payload) - set(_UI_CONFIG_DEFAULTS)
    if unknown:
        return jsonify({
            "error": "Unsupported UI configuration field(s): "
            + ", ".join(sorted(unknown)),
            "code": "UI_CONFIG_INVALID",
        }), 400

    current = _normalized_ui_config(
        _state_store.snapshot("ui_config")
    )
    for key in _UI_CONFIG_DEFAULTS:
        if key not in payload:
            continue
        value = payload[key]
        if not isinstance(value, bool):
            return jsonify({
                "error": f"{key} must be boolean.",
                "code": "UI_CONFIG_INVALID",
            }), 400
        current[key] = value

    saved = _state_store.update_section(
        "ui_config",
        current,
        persist=True,
    )
    return jsonify(_normalized_ui_config(saved))


def _sync_runtime_relay(*, initial=False):
    """Mirror autonomous-runtime logs/events into the current portal process.

    Runtime logs are replayable so a restarted Gunicorn recovers the lines it
    missed. Runtime UI events are not replayed on first attachment: in
    particular, an audio_play that occurred while the portal/browser was down
    must never be played late after reconnection.
    """
    global _runtime_relay_id, _runtime_log_cursor, _runtime_event_cursor

    if not runtime_client_enabled():
        return False

    reader = getattr(_trigger_service, "read_relay", None)
    if not callable(reader):
        return False

    with _runtime_relay_lock:
        result = reader(
            _runtime_log_cursor,
            _runtime_event_cursor,
            LOG_BUFFER_SIZE,
        )
        if not isinstance(result, dict):
            return False

        runtime_id = str(result.get("runtime_id") or "")
        runtime_changed = bool(
            runtime_id
            and _runtime_relay_id
            and runtime_id != _runtime_relay_id
        )

        if runtime_changed:
            # Sequence numbers restart with a new runtime process.
            result = reader(0, 0, LOG_BUFFER_SIZE)
            runtime_id = str(result.get("runtime_id") or "")
            _runtime_log_cursor = 0
            _runtime_event_cursor = 0

        first_attachment = _runtime_relay_id is None or runtime_changed
        if runtime_id:
            _runtime_relay_id = runtime_id

        logs = result.get("logs") or {}
        if isinstance(logs, dict):
            entries = logs.get("entries") or []
            if isinstance(entries, list):
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    seq = entry.get("seq")
                    try:
                        seq = int(seq)
                    except (TypeError, ValueError):
                        continue
                    if seq <= _runtime_log_cursor:
                        continue
                    _event_log.append(
                        entry.get("text", ""),
                        entry.get("level", "info"),
                        entry.get("source", "runtime"),
                        rig_id=entry.get("rig_id"),
                        timestamp=entry.get("timestamp"),
                    )
                    _runtime_log_cursor = seq

        events = result.get("events") or {}
        if isinstance(events, dict):
            latest_seq = events.get("latest_seq", _runtime_event_cursor)
            entries = events.get("entries") or []
            event_gap = bool(events.get("gap"))

            if initial or first_attachment or event_gap:
                # Do not replay browser-side audio/phase events that happened
                # while no portal was present, nor stale events after an
                # overrun. State is recovered separately and future audio
                # resumes from the current runtime cursor.
                try:
                    _runtime_event_cursor = max(
                        _runtime_event_cursor,
                        int(latest_seq),
                    )
                except (TypeError, ValueError):
                    pass
            elif isinstance(entries, list):
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    try:
                        seq = int(entry.get("seq"))
                    except (TypeError, ValueError):
                        continue
                    if seq <= _runtime_event_cursor:
                        continue
                    event = entry.get("event")
                    payload = entry.get("payload")
                    if isinstance(event, str) and event and isinstance(payload, dict):
                        socketio.emit(event, payload, namespace="/")
                    _runtime_event_cursor = seq

        return True


def _thread_runtime_relay():
    """Relay live runtime observability without coupling capture to Gunicorn."""
    while True:
        try:
            _sync_runtime_relay()
        except Exception:
            # Runtime observability remains best-effort. Trigger/camera
            # execution must not depend on the portal relay thread.
            pass
        time.sleep(0.2)

# ══════════════════════════════════════════════════════════════════════════════
# ROUTES HTML
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    from backend.frontend_assets import embed_camera_settings_schema, version_index
    from backend.camera_info_contract import settings_rows
    html = (BASE_DIR / "templates" / "index.html").read_text(encoding="utf-8")
    # Serialize the backend schema for the pre-read table, without a camera query.
    html = embed_camera_settings_schema(html, settings_rows())
    return version_index(html, STATIC_DIR), 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}

@app.route("/static/sounds/<path:filename>")
def serve_sound(filename):
    return send_from_directory(str(SOUNDS_DIR), filename)


def _play_pi_test_sound(filename):
    """Play one validated test WAV locally on the Raspberry Pi."""
    audio_service.init(
        log_fn=lambda message: log.info(message),
        driver="alsa",
    )
    audio_service.set_sounds_dir(SOUNDS_DIR)
    audio_service.play(filename)


def _run_pi_test_sound(filename):
    """Contain asynchronous test-audio failures and make them observable."""
    try:
        _play_pi_test_sound(filename)
    except Exception as exc:
        log.exception("Pi audio test failed")
        try:
            socketio.emit(
                "audio_test_result",
                {
                    "status": "error",
                    "filename": filename,
                    "error": str(exc),
                },
                namespace="/",
            )
        except Exception:
            log.exception("Unable to emit Pi audio test failure")
        return

    try:
        socketio.emit(
            "audio_test_result",
            {
                "status": "success",
                "filename": filename,
            },
            namespace="/",
        )
    except Exception:
        log.exception("Unable to emit Pi audio test completion")


@app.route("/api/audio/enabled", methods=["GET", "POST"])
def api_audio_enabled():
    if request.method == "GET":
        return jsonify({
            "enabled": audio_service.is_enabled(),
        })

    payload = request.get_json(silent=True) or {}
    enabled = payload.get("enabled")

    if not isinstance(enabled, bool):
        return jsonify({
            "error": "enabled must be a boolean",
        }), 400

    try:
        audio_service.set_enabled(enabled)
    except OSError as exc:
        log.error("Unable to update global audio state: %s", exc)
        return jsonify({
            "error": "Unable to update audio state",
        }), 500

    socketio.emit(
        "audio_enabled",
        {"enabled": enabled},
        namespace="/",
    )

    return jsonify({
        "status": "ok",
        "enabled": enabled,
    })


@app.route("/api/audio/volume", methods=["GET", "POST"])
def api_audio_volume():
    if request.method == "GET":
        return jsonify({"volume": audio_service.get_volume()})

    payload = request.get_json(silent=True) or {}
    volume = payload.get("volume")
    if isinstance(volume, bool) or not isinstance(volume, (int, float)):
        return jsonify({"error": "volume must be a number between 0 and 1"}), 400

    try:
        audio_service.set_volume(volume)
    except (TypeError, ValueError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400

    normalized = audio_service.get_volume()
    socketio.emit(
        "audio_volume",
        {"volume": normalized},
        namespace="/",
    )
    return jsonify({
        "status": "ok",
        "volume": normalized,
    })


@app.route("/api/audio/test", methods=["POST"])
def api_audio_test():
    # Deliberately fixed: this endpoint is a contact.wav hardware/browser test,
    # not an arbitrary server-side file player.
    filename = "contact.wav"

    sound_path = SOUNDS_DIR / filename
    if not sound_path.is_file():
        return jsonify({
            "error": "Sound file not found",
            "filename": filename,
        }), 404

    if not audio_service.is_enabled():
        return jsonify({
            "status": "muted",
            "filename": filename,
            "outputs": [],
        })

    thread = threading.Thread(
        target=_run_pi_test_sound,
        args=(filename,),
        daemon=True,
        name="audio-test-contact",
    )
    try:
        thread.start()
    except BaseException as exc:
        log.exception("Unable to start Pi audio test worker")
        return jsonify({
            "error": "Unable to start audio test",
            "code": "AUDIO_TEST_START_FAILED",
            "detail": str(exc),
        }), 503

    # Browser playback is a secondary copy. Pi playback remains autonomous.
    socketio.emit(
        "audio_play",
        {
            "filename": filename,
            "source": "test",
        },
        namespace="/",
    )

    return jsonify({
        "status": "started",
        "filename": filename,
        "outputs": ["pi", "browser"],
    })


# ══════════════════════════════════════════════════════════════════════════════
# HELPERS TEMPS
# ══════════════════════════════════════════════════════════════════════════════

def _time_payload():
    """Retourne heure locale + UTC pour l'UI."""
    now_local = datetime.now()
    now_utc   = datetime.now(timezone.utc)
    return {
        "epoch_ms": int(now_utc.timestamp() * 1000),
        "backend_utc_epoch_ms": int(now_utc.timestamp() * 1000),
        "backend_local_epoch_ms": int(now_local.timestamp() * 1000),
        "local": {
            "time":     now_local.strftime("%H:%M:%S"),
            "date":     now_local.strftime("%Y-%m-%d"),
            "iso":      now_local.isoformat(),
            "label":    "Local time",
        },
        "utc": {
            "time":     now_utc.strftime("%H:%M:%S"),
            "date":     now_utc.strftime("%Y-%m-%d"),
            "iso":      now_utc.isoformat(),
            "label":    "UTC",
        },
    }


def _status_update_payload(base: dict) -> dict:
    """Ajoute les données communes à chaque mise à jour de statut."""
    try:
        rigs = normalize_rigs_for_ui(get_rig_manager())
    except Exception as exc:
        log.warning("Unable to load RIGs: %s", exc)
        rigs = [
            {"rig_id": rig_id, "name": f"RIG {rig_id}", "enabled": False}
            for rig_id in range(1, 5)
        ]
    return {
        **base,
        "time": _time_payload(),
        "rigs": rigs,
    }


def _devices_snapshot():
    """Return persisted selections enriched with the latest transient scan."""
    devices = _state_store.snapshot("devices") or {}
    with _device_detection_lock:
        detection = {name: dict(info)
                     for name, info in _device_detection_cache.items()}
    for name in DEVICE_CATEGORIES:
        selected = devices.setdefault(name, {"plugin": "none", "active": False})
        selected.update(detection.get(name, {}))
    # GPS availability is a cheap OS presence check, never a cached scan or
    # a probe of gpsd/serial hardware. A hot-unplug must immediately hide USB.
    devices["gps"].update(detect_gps())
    if devices["gps"].get("plugin") == "serial_nmea":
        devices["gps"]["plugin"] = "gpsd"
    return devices


def _detect_devices():
    """Refresh transient detection data without changing persisted state."""
    detected = detect_all(_DEVICE_DETECTION_TIMEOUTS)
    with _device_detection_lock:
        _device_detection_cache.clear()
        _device_detection_cache.update(
            {name: dict(detected.get(name, {})) for name in DEVICE_CATEGORIES}
        )
    return _devices_snapshot()


def _has_missing_device_selection(devices):
    """Return whether any category lacks a valid explicit selection."""
    for name in DEVICE_CATEGORIES:
        selection = devices.get(name)
        if not isinstance(selection, dict):
            return True
        if (selection.get("plugin") in (None, "", "none")
                or selection.get("active") is not True):
            return True
    return False


def require_device_active(category):
    """Return a conflict response when the selected device is inactive."""
    devices = _state_store.snapshot("devices") or {}
    device = devices.get(category) or {}
    if device.get("active") is not True:
        return jsonify({
            "error": f"Device category '{category}' is inactive.",
            "code": "DEVICE_INACTIVE",
            "category": category,
        }), 409
    return None


def _selected_device_plugin(category):
    """Return the configured plugin id for a device category."""
    devices = _state_store.snapshot("devices") or {}
    selection = devices.get(category) or {}
    return str(selection.get("plugin") or "none")


def _focuser_post_guard(require_active=True):
    if require_active:
        inactive = require_device_active("focuser")
        if inactive is not None:
            return inactive
    return None


def _focuser_io_error_response(exc, *, rig_id=None, status=503):
    payload = {
        "error": str(exc),
        "code": getattr(exc, "code", None) or "FOCUSER_IO_ERROR",
    }
    if rig_id is not None:
        payload.update({
            "rig_id": rig_id,
            "device_type": "focuser",
        })
    return jsonify(payload), status


def _focuser_motion_conflict(service=None, *, rig_id=None):
    status_method = getattr(service or _focuser_service, "status", None)
    if not callable(status_method):
        return None
    try:
        status = status_method()
    except Exception as exc:
        if rig_id is None:
            log.info("focuser status guard failed: %s", exc)
        else:
            log.info(
                "focuser status guard for rig %s failed: %s",
                rig_id,
                exc,
            )
        return _focuser_io_error_response(exc, rig_id=rig_id)
    if (status.get("motion_command") in ("go", "home", "jog")
            and status.get("moving") is True):
        return jsonify({
            "error": "Focuser motion already in progress.",
            "code": "FOCUSER_BUSY",
        }), 409
    return None


def _focuser_result(status):
    """Publish and return the latest focuser state after a successful action."""
    payload = {**status, "rig_id": 1, "device_type": "focuser"}
    socketio.emit("focuser_update", payload)
    return jsonify(status)


def _json_int(payload, name, required=True):
    """Read a JSON integer without accepting booleans as integers."""
    if name not in payload:
        if required:
            raise ValueError(f"Missing integer field '{name}'.")
        return None
    value = payload[name]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Field '{name}' must be an integer.")
    return value


def _json_number(payload, name, required=True):
    """Read a JSON number without accepting booleans as numbers."""
    if name not in payload:
        if required:
            raise ValueError(f"Missing numeric field '{name}'.")
        return None
    value = payload[name]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Field '{name}' must be numeric.")
    return value


# ══════════════════════════════════════════════════════════════════════════════
# API — DEVICES
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/api/devices", methods=["GET"])
def api_devices_get():
    # Read-only by design: hardware discovery is an explicit operator action
    # through Refresh devices (/api/devices/detect and the RIG inventory refresh).
    return jsonify(_devices_snapshot())


@app.route("/api/devices", methods=["POST"])
def api_devices_set():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid device selection payload."}), 400

    selections = {}
    for name in DEVICE_CATEGORIES:
        if name in payload:
            normalized = normalize_selection(payload[name])
            if name == "gps" and normalized.get("plugin") == "serial_nmea":
                normalized["plugin"] = "gpsd"
            selections[name] = {
                "plugin": normalized.get("plugin"),
                "active": normalized["active"],
            }
    if not selections:
        return jsonify({"error": "No device category provided."}), 400

    previous_devices = _state_store.snapshot("devices") or {}

    previous_mount = previous_devices.get("mount") or {}
    new_mount = selections.get("mount")

    previous_focuser = previous_devices.get("focuser") or {}
    new_focuser = selections.get("focuser")
    if (new_focuser is not None
            and new_focuser.get("active") is not True
            and previous_focuser.get("active") is True):
        try:
            _focuser_service.stop_jog()
        except Exception as exc:
            log.warning("Unable to stop focuser jog: %s", exc)

    selections["updated_at"] = datetime.now(timezone.utc).isoformat()
    _state_store.update_section("devices", selections, persist=True)

    if new_mount is not None:
        mount_changed = (
            previous_mount.get("plugin") != new_mount.get("plugin")
            or previous_mount.get("active") is not new_mount.get("active")
        )

        if mount_changed:
            global _mount_selection_generation
            with _mount_selection_generation_lock:
                _mount_selection_generation += 1
                warmup_generation = _mount_selection_generation

            def warm_selected_mount(generation, desired_mount):
                # Legacy selection warmups are serialized.  A queued stale
                # request becomes a no-op; if it was already executing, the
                # newest generation runs immediately after it and therefore
                # owns the final hardware state ("latest selection wins").
                with _mount_selection_warmup_lock:
                    with _mount_selection_generation_lock:
                        if generation != _mount_selection_generation:
                            return
                    try:
                        if (
                            desired_mount.get("active") is True
                            and desired_mount.get("plugin") not in (None, "", "none")
                        ):
                            log.info(
                                "Selected mount pre-initialization: %s",
                                desired_mount.get("plugin"),
                            )
                            _mount_service.warmup()
                        else:
                            _mount_service.close()
                            log.info("Mount disabled")
                    except Exception as exc:
                        log.warning(
                            "Mount pre-initialization failed: %s",
                            exc,
                        )

            try:
                threading.Thread(
                    target=warm_selected_mount,
                    args=(warmup_generation, dict(new_mount)),
                    name=f"mount-selection-warmup-{warmup_generation}",
                    daemon=True,
                ).start()
            except Exception as exc:
                log.warning("Unable to start mount warmup worker: %s", exc)

    return jsonify(_devices_snapshot())


@app.route("/api/devices/detect", methods=["POST"])
def api_devices_detect():
    return jsonify(_detect_devices())


@app.route("/api/rigs/devices/usb-presence", methods=["GET"])
def api_rig_device_usb_presence():
    """Return a cheap sysfs-only USB topology fingerprint."""
    return jsonify({
        "signature": [list(entry) for entry in usb_presence_signature()],
        "gps_usb_present": detect_gps()["detected"],
    })


@app.route("/api/rigs/devices/usb-inventory", methods=["GET"])
def api_rig_device_usb_inventory():
    return jsonify({"devices": usb_device_details(gps_present=detect_gps()["detected"])})


def _rig_inventory_with_sony():
    from backend.sony_registry_operations import registered_inventory, portal_registry
    from backend.sony_camera_registry import SonyRegistryError
    inventory = get_cached_inventory()
    try:
        return registered_inventory(inventory, portal_registry())
    except (OSError, SonyRegistryError):
        # USB inventory must remain usable when Sony storage is unavailable.
        return inventory


@app.route("/api/rigs/devices/inventory", methods=["GET"])
def api_rig_device_inventory():
    """Return the runtime inventory cache without probing hardware."""
    inventory = _rig_inventory_with_sony()
    build_display_labels([
        entry
        for entries in inventory.values()
        for entry in entries
    ])
    return jsonify(inventory)


@app.route("/api/rigs/devices", methods=["GET"])
def api_rig_devices_get():
    """Return persisted rig bindings enriched from the inventory cache."""
    manager = get_rig_manager()
    config = load_rig_configuration()
    config_rigs = {
        rig.get("rig_id"): rig
        for rig in config.get("rigs", [])
        if isinstance(rig, dict)
    }
    inventory = _rig_inventory_with_sony()
    categories = ("camera", "mount", "focuser")

    for category in categories:
        inventory.setdefault(category, [])

    rigs = []
    bindings_by_category = {category: [] for category in categories}
    for rig_id in range(1, 5):
        rig = manager.rigs.get(rig_id)
        devices = {}
        for category in categories:
            configured = rig.devices.get(category) if rig is not None else None
            binding = dict(configured) if isinstance(configured, dict) else None
            devices[category] = binding
            if binding is not None:
                bindings_by_category[category].append(binding)
        configured_rig = config_rigs.get(rig_id, {})
        rigs.append({
            "rig_id": rig_id,
            "name": rig.name if rig is not None else f"RIG {rig_id}",
            # RIG 1 is mandatory and always operationally active.
            # Keep the API aligned with the frontend/runtime rule instead
            # of exposing a stale persisted enabled=false value.
            "enabled": (
                True
                if rig_id == 1
                else (rig.enabled if rig is not None else False)
            ),
            "devices": devices,
            "optics": deepcopy(configured_rig.get("optics", {})),
        })

    for category, bindings in bindings_by_category.items():
        build_display_labels([*inventory[category], *bindings])
        present_identities = {
            key
            for entry in inventory[category]
            if (key := identity_key(entry)) is not None
        }
        for binding in bindings:
            binding["present"] = (None if binding.get("backend") == "sony_sdk"
                                  else identity_key(binding) in present_identities)

    return jsonify({
        "rigs": rigs,
        "inventory": inventory,
        "identity_warnings": list(manager.identity_warnings),
    })


_RIG_PATCH_FIELDS = frozenset(("rig_id", "enabled", "name", "devices", "optics"))
_RIG_PHOTO_PATCH_FIELDS = frozenset(("rig_id", "photo"))
_RIG_DEVICE_CATEGORIES = frozenset(("camera", "mount", "focuser"))
_RUNTIME_DEVICE_FIELDS = frozenset((
    "present",
    "pilotable",
    "transport_locator",
    "busnum",
    "devnum",
    "connected",
    "categories",
    "driver_interface",
    "driver_name",
    "driver_version",
))


def _new_rig_scaffold(rig_id, *, atmos_enabled=False):
    return canonical_rig_defaults(
        rig_id,
        atmos_enabled=atmos_enabled,
    )


def _validate_integer_range(value, field, minimum, maximum):
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not minimum <= value <= maximum
    ):
        raise ValueError(
            f"{field} must be an integer from {minimum} to {maximum}"
        )


def _validate_positive_number(value, field, *, integer=False, nullable=False):
    """Validate a positive JSON number used by a per-rig photo patch."""
    if nullable and value is None:
        return
    expected = int if integer else (int, float)
    if (
        not isinstance(value, expected)
        or isinstance(value, bool)
        or value <= 0
    ):
        kind = "integer" if integer else "number"
        raise ValueError(f"{field} must be a {kind} strictly greater than 0")


def _preview_datetime(value):
    return value.isoformat(timespec="microseconds") + "Z" if value is not None else None


def _preview_rig_metadata(rig):
    devices = rig.get("devices") if isinstance(rig, dict) else {}
    devices = devices if isinstance(devices, dict) else {}

    camera = devices.get("camera")
    camera = camera if isinstance(camera, dict) else {}

    manufacturer = camera.get("manufacturer")
    model = camera.get("model") or camera.get("alias")

    camera_parts = [
        str(value).strip()
        for value in (manufacturer, model)
        if isinstance(value, str) and value.strip()
    ]

    camera_label = (
        " ".join(camera_parts)
        if camera_parts
        else "Not configured"
    )

    pixel_pitch_um = None

    if (
        isinstance(manufacturer, str)
        and manufacturer.strip()
        and isinstance(model, str)
        and model.strip()
    ):
        try:
            db = load_sensor_db(str(DEFAULT_SENSOR_DB_PATH))
            sensor = resolve_sensor_entry(
                manufacturer,
                model,
                db,
            )
            pixel_pitch_um = float(sensor["pixel_pitch_um"])
        except (KeyError, OSError, TypeError, ValueError):
            pixel_pitch_um = None

    mount = devices.get("mount")
    mount = mount if isinstance(mount, dict) else {}

    mount_parts = [
        str(value).strip()
        for value in (
            mount.get("manufacturer"),
            mount.get("model") or mount.get("alias"),
        )
        if isinstance(value, str) and value.strip()
    ]

    mount_label = (
        " ".join(mount_parts)
        if mount_parts
        else "None / fixed"
    )

    optics = rig.get("optics")
    optics = optics if isinstance(optics, dict) else {}

    photo = rig.get("photo")
    photo = photo if isinstance(photo, dict) else {}

    return {
        "camera": camera_label,
        "pixel_pitch_um": pixel_pitch_um,
        "mount": mount_label,
        "mount_geometry": mount.get("geometry"),
        "mount_tracking": mount.get("tracking"),
        "focal_length_mm": optics.get("focal_length_mm"),
        "motion_tolerance_px": photo.get("motion_tolerance_px"),
        "anti_trailing_enabled": (
            photo.get("anti_trailing_enabled") is True
        ),
    }


def _preview_atmospheric_summary(rig, context):
    photo = rig.get("photo") if isinstance(rig, dict) else {}

    enabled = (
        isinstance(photo, dict)
        and photo.get("atmos_enabled") is True
    )

    altitudes = context.get("altitudes", context)
    values = []

    if isinstance(altitudes, dict):
        for event in ("C1", "C2", "TMAX", "C3", "C4"):
            raw = altitudes.get(f"{event}_alt_deg")
            if raw is None:
                continue
            try:
                values.append(float(raw))
            except (TypeError, ValueError):
                pass

    return {
        "enabled": enabled,
        "sun_altitude_min_deg": min(values) if values else None,
        "sun_altitude_max_deg": max(values) if values else None,
    }


def _preview_solar_altitude(target_time, context):
    timeline = context.get("timeline")
    altitudes = context.get("altitudes", context)

    if not isinstance(timeline, dict):
        return None
    if not isinstance(altitudes, dict):
        return None

    try:
        return float(
            interpolate_altitude(
                target_time,
                dict(timeline),
                dict(altitudes),
            )
        )
    except (KeyError, TypeError, ValueError):
        return None


def _preview_atmos_added_lines(before, after, iso):
    if len(after) <= len(before):
        return []

    if after[:len(before)] != before:
        return []

    return [
        f"+ ({format_photo_shutter(speed)} ; {iso})"
        for speed in after[len(before):]
    ]


@app.route("/api/rigs/preview", methods=["POST"])
def api_rigs_preview():
    """Materialize exposure intents from configuration without touching runtime state."""
    payload = request.get_json(silent=True)
    try:
        config = deepcopy(load_rig_configuration())
    except (OSError, json.JSONDecodeError, ValueError):
        return jsonify({"error": "rig configuration could not be loaded"}), 500

    # Preview compatibility only:
    # historical canonical RIG files may contain sequence.common without
    # phase objects.  Preview requires them, but this compatibility shape
    # must never be persisted back to the canonical RIG configuration.
    sequence = config.get("sequence")
    if isinstance(sequence, dict):
        common = sequence.get("common")
        if isinstance(common, dict):
            phases = common.setdefault("phases", {})
            if isinstance(phases, dict):
                for phase in ("partial", "diamond_ring", "totality"):
                    phases.setdefault(phase, {})

    try:
        intents, preview_rig_id, rig_override = validate_preview_request(
            payload,
            config,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    # Preview overrides are deliberately ephemeral. This configuration is
    # already a private copy and is never saved.

    if preview_rig_id is not None:
        target_rig = next(
            (
                rig
                for rig in config.get("rigs", [])
                if isinstance(rig, dict)
                and rig.get("rig_id") == preview_rig_id
            ),
            None,
        )
        if target_rig is None:
            return jsonify({
                "error": f"RIG {preview_rig_id} does not exist in configuration"
            }), 400

        binding = (target_rig.get("devices") or {}).get("camera") or {}
        if str(binding.get("backend", "")).strip().lower() != "sony_sdk":
            target_rig.setdefault("optics", {}).update(
                deepcopy(rig_override.get("optics", {}))
            )
        target_rig.setdefault("photo", {}).update(
            deepcopy(rig_override["photo"])
        )

    eclipse_context = load_eclipse_context(JSON_FILE)
    materializer_context = {
        **eclipse_context,
        "altitude_m": eclipse_context.get("observer_alt_m"),
    }
    rigs = sorted(
        (
            rig for rig in config.get("rigs", [])
            if isinstance(rig, dict)
            and (
                preview_rig_id is None
                or rig.get("rig_id") == preview_rig_id
            )
        ),
        key=lambda rig: rig.get("rig_id"),
    )
    response = []
    for rig in rigs:
        items = []
        rig_metadata = _preview_rig_metadata(rig)

        devices = rig.get("devices")
        camera = (
            devices.get("camera")
            if isinstance(devices, dict)
            else None
        )
        camera_backend = (
            camera.get("backend")
            if isinstance(camera, dict)
            else None
        )
        planning_capabilities = exposure_planning_capabilities(
            camera_backend
        )
        supported_shutters = (
            planning_capabilities.get("shutter_values") or None
        )
        supported_isos = (
            planning_capabilities.get("iso_values") or None
        )
        atmospheric_summary = _preview_atmospheric_summary(
            rig,
            materializer_context,
        )

        for intent in intents:
            item = {
                "phase": intent["phase"],
                "target_time": _preview_datetime(intent["target_time"]),
                "deadline": _preview_datetime(intent["deadline"]),
                "origin": intent["origin"],
                "request_id": intent["request_id"],
            }
            try:
                original_plan = normalize_intent_plan(intent)
                plan = original_plan

                pre_atmos_shutters = expand_executable_shutters(
                    rig,
                    original_plan,
                )

                if intent["phase"] == "partial":
                    (
                        plan,
                        atmos_applied,
                        theoretical_slowest,
                    ) = apply_atmos_if_enabled(
                        rig,
                        plan,
                        intent["target_time"],
                        materializer_context,
                    )
                else:
                    # Same product invariant as the Sequencer:
                    # atmospheric attenuation is partial-phase only.
                    plan = original_plan
                    atmos_applied = False
                    theoretical_slowest = None

                atmos_shutters = expand_executable_shutters(
                    rig,
                    plan,
                )

                solar_altitude_deg = _preview_solar_altitude(
                    intent["target_time"],
                    materializer_context,
                )

                motion_policy = resolve_policy(rig)
                motion_ceiling_s = None
                iso_requested = (
                    int(intent["iso_target"])
                    if intent["iso_target"] is not None
                    else None
                )

                iso_applied = (
                    str(iso_requested)
                    if iso_requested is not None
                    else None
                )
                corrections = []
                warnings = []
                final_isos = None

                if motion_policy != "none":
                    if iso_requested is None:
                        raise PreviewMaterializationError(
                            "ISO target is missing"
                        )

                    policy = deepcopy(rig)
                    policy["eclipse"] = deepcopy(
                        config.get("eclipse", {})
                    )

                    t_max = compute_motion_exposure_ceiling(
                        policy,
                        intent["target_time"],
                    )
                    motion_ceiling_s = t_max

                    if t_max is not None:
                        regular, fastest, slowest, step, speeds = plan
                        physical_shutters = expand_executable_shutters(
                            rig,
                            plan,
                        )
                        materialized = materialize_exposure_plan(
                            speeds=physical_shutters,
                            shutter_min=None,
                            shutter_max=None,
                            step_ev=step,
                            iso_requested=iso_requested,
                            iso_max=int(
                                rig.get("photo", {}).get("iso_max", 6400)
                            ),
                            t_max=t_max,
                            iso_compensation_enabled=(
                                rig.get("photo", {}).get(
                                    "iso_compensation_enabled",
                                    True,
                                )
                            ),
                            supported_shutters=supported_shutters,
                            supported_isos=supported_isos,
                        )

                        plan = (
                            False,
                            materialized["speeds"][0],
                            materialized["speeds"][-1],
                            step,
                            materialized["speeds"],
                        )

                        iso_applied = str(
                            materialized["iso_applied"]
                        )
                        final_isos = [
                            exposure["iso"]
                            for exposure in materialized["exposure_plan"]
                        ]
                        corrections = materialized["corrections"]
                        warnings = materialized["warnings"]

                original_shutters = expand_executable_shutters(
                    rig,
                    original_plan,
                )
                final_shutters = expand_executable_shutters(
                    rig,
                    plan,
                )

                atmos_added_lines = _preview_atmos_added_lines(
                    pre_atmos_shutters,
                    atmos_shutters,
                    iso_requested,
                )

                anti_blur_final_iso = (
                    int(iso_applied)
                    if iso_applied is not None
                    else iso_requested
                )

                anti_blur_diff_lines = build_exposure_diff_lines(
                    atmos_shutters,
                    iso_requested,
                    final_shutters,
                    anti_blur_final_iso,
                    final_isos=final_isos,
                )

                final_iso = (
                    int(iso_applied)
                    if iso_applied is not None
                    else iso_requested
                )
                diff_lines = build_exposure_diff_lines(
                    original_shutters,
                    iso_requested,
                    final_shutters,
                    final_iso,
                    final_isos=final_isos,
                )

                item.update({
                    "exposures_s": assemble_exposures_s(plan),
                    "iso_applied": iso_applied,
                    "corrections": corrections,
                    "warnings": warnings,
                    "atmos_applied": atmos_applied,
                    "sun_altitude_deg": solar_altitude_deg,
                    "atmos_added_lines": atmos_added_lines,
                    "motion_policy": motion_policy,
                    "motion_ceiling_s": motion_ceiling_s,
                    "anti_blur_diff_lines": anti_blur_diff_lines,
                    "diff_lines": diff_lines,
                    "error": None,
                })
            except (
                PreviewMaterializationError,
                ArithmeticError,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                code = getattr(exc, "code", "MATERIALIZATION_ERROR")
                item["error"] = {"code": code, "message": str(exc)}
            items.append(item)
        response.append({
            "rig_id": rig["rig_id"],
            "metadata": rig_metadata,
            "atmospheric": atmospheric_summary,
            "items": items,
        })

    return jsonify({"rigs": response})


def _rig_config_mutation_interlock(route):
    @wraps(route)
    def guarded(*args, **kwargs):
        if request.method != "POST":
            return route(*args, **kwargs)
        from backend.runtime_interlock import TriggerActiveError, trigger_idle_section
        try:
            with trigger_idle_section(_trigger_active_or_starting):
                return route(*args, **kwargs)
        except TriggerActiveError:
            return jsonify({
                "error": "RIG configuration cannot be changed while a trigger is active or starting.",
                "code": "TRIGGER_RUNNING",
            }), 409
    return guarded


@app.route("/api/rigs/devices", methods=["POST"])
@_rig_config_mutation_interlock
def api_rig_devices_post():
    """Persist validated per-rig binding patches and reload runtime state."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != {"rigs"}:
        return jsonify({"error": "payload must contain only a rigs array"}), 400
    patches = payload["rigs"]
    if not isinstance(patches, list):
        return jsonify({"error": "rigs must be an array"}), 400

    try:
        config = deepcopy(load_rig_configuration())
        previous_has_sony = any((r.get("devices", {}).get("camera") or {}).get("backend") == "sony_sdk"
                                for r in config.get("rigs", []))
        global_atmos = atmospheric_attenuation_enabled(config)
        rigs_by_id = {
            rig.get("rig_id"): rig
            for rig in config.get("rigs", [])
            if isinstance(rig, dict)
        }
        for rig_id in range(1, 5):
            rigs_by_id.setdefault(
                rig_id,
                _new_rig_scaffold(
                    rig_id,
                    atmos_enabled=global_atmos,
                ),
            )

        inventory = get_cached_inventory()
        non_pilotable_identities = {
            category: {
                key
                for entry in inventory.get(category, [])
                if entry.get("pilotable") is False
                and (key := identity_key(entry)) is not None
            }
            for category in _RIG_DEVICE_CATEGORIES
        }

        patched_ids = set()
        for index, patch in enumerate(patches):
            if not isinstance(patch, dict):
                raise ValueError(f"rigs[{index}] must be an object")
            unknown = set(patch) - _RIG_PATCH_FIELDS
            if unknown:
                raise ValueError(
                    f"rigs[{index}] contains unsupported fields: "
                    + ", ".join(sorted(unknown))
                )
            rig_id = patch.get("rig_id")
            if (
                not isinstance(rig_id, int)
                or isinstance(rig_id, bool)
                or not 1 <= rig_id <= 4
            ):
                raise ValueError(f"rigs[{index}].rig_id must be an integer from 1 to 4")
            if rig_id in patched_ids:
                raise ValueError(f"duplicate rig_id patch: {rig_id}")
            patched_ids.add(rig_id)

            target = rigs_by_id[rig_id]

            if "enabled" in patch:
                if not isinstance(patch["enabled"], bool):
                    raise ValueError(
                        f"rigs[{index}].enabled must be a boolean"
                    )
                # RIG 1 is mandatory. Its persisted state must agree with
                # the operational rule used by the trigger and frontend.
                target["enabled"] = (
                    True if rig_id == 1 else patch["enabled"]
                )

            if "name" in patch:
                if not isinstance(patch["name"], str):
                    raise ValueError(
                        f"rigs[{index}].name must be a string"
                    )
                target["name"] = patch["name"]

            if "devices" in patch:
                devices_patch = patch["devices"]
                if not isinstance(devices_patch, dict):
                    raise ValueError(f"rigs[{index}].devices must be an object")
                unknown_devices = set(devices_patch) - _RIG_DEVICE_CATEGORIES
                if unknown_devices:
                    raise ValueError(
                        f"rigs[{index}].devices contains unsupported categories: "
                        + ", ".join(sorted(unknown_devices))
                    )
                for category, binding in devices_patch.items():
                    if isinstance(binding, dict):
                        transient = set(binding) & _RUNTIME_DEVICE_FIELDS
                        if transient:
                            raise ValueError(
                                f"rigs[{index}].devices.{category} contains runtime-only "
                                f"fields: {', '.join(sorted(transient))}"
                            )
                        binding_identity = identity_key(binding)
                        if (
                            binding_identity is not None
                            and binding_identity
                            in non_pilotable_identities.get(category, set())
                        ):
                            raise ValueError(
                                f"rigs[{index}].devices.{category} device is not pilotable"
                            )
                    if category == "camera" and isinstance(binding, dict):
                        from backend.sony_worker_binding import is_sony_sdk, has_reserved_sony_identity
                        if is_sony_sdk(binding):
                            from backend.sony_registry_operations import canonical_binding, portal_registry
                            from backend.sony_camera_registry import SonyRegistryError
                            try:
                                binding = canonical_binding(binding, portal_registry())
                            except (SonyRegistryError, OSError):
                                raise ValueError("Sony registry unavailable") from None
                        elif has_reserved_sony_identity(binding):
                            raise ValueError("Sony Wi-Fi identity requires sony_sdk backend")
                    if category == "camera":
                        from backend.lens_discovery import reset_camera_optics
                        reset_camera_optics(target, (target.get("devices") or {}).get("camera"), binding)
                    target.setdefault("devices", {})[category] = deepcopy(binding)

            if "optics" in patch:
                optics_patch = patch["optics"]
                if not isinstance(optics_patch, dict):
                    raise ValueError(f"rigs[{index}].optics must be an object")

                unknown_optics = set(optics_patch) - {"focal_length_mm", "focal_length_mode"}
                if unknown_optics:
                    raise ValueError(
                        f"rigs[{index}].optics contains unsupported fields: "
                        + ", ".join(sorted(unknown_optics))
                    )

                if "focal_length_mm" in optics_patch:
                    _validate_positive_number(
                        optics_patch["focal_length_mm"],
                        f"rigs[{index}].optics.focal_length_mm",
                        nullable=True,
                    )

                from backend.sony_worker_binding import is_sony_sdk
                sony = is_sony_sdk((target.get("devices") or {}).get("camera"))
                mode = optics_patch.get("focal_length_mode")
                if "focal_length_mode" in optics_patch and mode not in ("auto", "manual"):
                    raise ValueError("focal_length_mode must be auto or manual")
                if mode == "auto" and (not sony or "focal_length_mm" in optics_patch):
                    raise ValueError("Automatic focal length requires Sony SDK telemetry, not a supplied value")
                optics = target.setdefault("optics", {})
                if "focal_length_mm" in optics_patch:
                    if optics_patch["focal_length_mm"] is not None:
                        import math
                        if isinstance(optics_patch["focal_length_mm"], float) and not math.isfinite(optics_patch["focal_length_mm"]):
                            raise ValueError("focal_length_mm must be finite")
                    optics["focal_length_mm"] = optics_patch["focal_length_mm"]
                    if sony or "focal_length_mode" in optics:
                        optics.update(focal_length_mode="manual", focal_length_source="manual")
                elif mode is not None:
                    optics["focal_length_mode"] = mode
                    if mode == "manual":
                        optics["focal_length_source"] = "manual"


        # RIG 1 is mandatory. Repair legacy configurations that may still
        # contain enabled=false before validating and persisting the file.
        rigs_by_id[1]["enabled"] = True

        config["rigs"] = [rigs_by_id[rig_id] for rig_id in range(1, 5)]
        validate_rig_config(config)
        manager = RigManager.from_config(config)
    except ValueError as exc:
        status = 409 if "duplicate device identity" in str(exc) else 400
        return jsonify({"error": str(exc)}), status
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Chargement de la configuration rigs impossible : %s", exc)
        return jsonify({"error": "rig configuration could not be loaded"}), 500

    config_path = _resolve_rig_config_file(TRIGGER_DIR)
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        save_rig_config(config_path, config)
        manager = reload_rig_manager(config)
    except (OSError, ValueError) as exc:
        log.error("Unable to save RIG configuration: %s", exc)
        return jsonify({"error": "rig configuration could not be saved"}), 500

    if previous_has_sony or any((r.get("devices", {}).get("camera") or {}).get("backend") == "sony_sdk"
                                for r in config.get("rigs", [])):
        try:
            get_camera_worker_runtime(log_fn=log.info).reconcile(config)
        except Exception:
            return jsonify(error="RIG configuration saved; camera runtime reconciliation failed",
                           code="CAMERA_RECONCILE_FAILED"), 503

    rigs_summary = normalize_rigs_for_ui(manager)
    socketio.emit(
        "status_update",
        _status_update_payload({"rigs": rigs_summary}),
        namespace="/",
    )
    return jsonify({
        "rigs": rigs_summary,
        "identity_warnings": list(manager.identity_warnings),
    })


@app.route("/api/rigs/<int:rig_id>/optics/automatic", methods=["POST"])
def api_rig_sony_optics_automatic(rig_id):
    """Select Auto only after an explicit fresh read from the bound Sony."""
    from backend.lens_discovery import refresh_sony_optics
    from backend.runtime_interlock import TriggerActiveError
    from backend.sony_registry_operations import _persist_rig_config, valid_browser_origin
    from backend.runtime_rpc import RuntimeOutcomeUnknownError, RuntimeRemoteError
    from backend.sony_sdk_client import normalize_mac
    if not valid_browser_origin(request.headers.get('Origin'), request.host_url,
                                remote_addr=request.remote_addr,
                                forwarded_proto=request.headers.get('X-Forwarded-Proto'),
                                fetch_site=request.headers.get('Sec-Fetch-Site')):
        return jsonify(error="Cross-origin request rejected"), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != {"mac_address"}:
        return jsonify(error="Invalid optics request"), 400
    try:
        mac = normalize_mac(payload["mac_address"])
        runtime = get_camera_worker_runtime(log_fn=log.info)
        if runtime_client_enabled():
            result = runtime.sony_optics_refresh(rig_id, mac)
        else:
            result = refresh_sony_optics(
                runtime, rig_id, mac, load_config=load_rig_configuration,
                save_config=_persist_rig_config, trigger_busy=_trigger_active_or_starting,
                commit_guard=_trigger_service.run_camera_diagnostic,
            )
        return jsonify(result)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except (TriggerActiveError, BusyDeviceError):
        return jsonify(error="Camera or Trigger is busy"), 409
    except RuntimeOutcomeUnknownError:
        return jsonify(error="Discovery outcome unknown; refresh RIG configuration"), 503
    except RuntimeRemoteError as exc:
        if exc.error_type in {"TriggerActiveError", "BusyDeviceError", "TriggerValidationError"} or exc.code == "SUPERVISOR_BUSY":
            return jsonify(error="Camera or Trigger is busy"), 409
        return jsonify(error="Lens information unavailable; check the camera or use manual focal length"), 503
    except (RuntimeError, OSError):
        return jsonify(error="Lens information unavailable; check the camera or use manual focal length"), 503


@app.route("/api/rigs/<int:rig_id>/optics/discover", methods=["POST"])
def api_rig_usb_optics_discover(rig_id):
    """Ask the runtime to perform an explicit, read-only USB optics discovery."""
    from backend.lens_discovery import refresh_usb_optics
    from backend.runtime_interlock import TriggerActiveError
    from backend.sony_registry_operations import _persist_rig_config
    from backend.runtime_rpc import RuntimeOutcomeUnknownError, RuntimeRemoteError
    try:
        runtime = get_camera_worker_runtime(log_fn=log.info)
        if runtime_client_enabled():
            result = runtime.usb_optics_refresh(rig_id)
        else:
            result = refresh_usb_optics(
                runtime, rig_id, load_config=load_rig_configuration,
                save_config=_persist_rig_config, trigger_busy=_trigger_active_or_starting,
                commit_guard=_trigger_service.run_camera_diagnostic,
            )
        return jsonify(result)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except (TriggerActiveError, BusyDeviceError):
        return jsonify(error="Camera or Trigger is busy"), 409
    except RuntimeOutcomeUnknownError:
        return jsonify(error="Discovery outcome unknown; refresh RIG configuration"), 503
    except (RuntimeRemoteError, RuntimeError, OSError):
        return jsonify(error="Lens information unavailable; use manual focal length"), 503


@app.route("/api/rigs/photo", methods=["GET", "POST"])
@_rig_config_mutation_interlock
def api_rig_photo_post():
    """Read or persist per-RIG optics/photo configuration without hardware access."""
    if request.method == "GET":
        try:
            config = load_rig_configuration()
        except (OSError, json.JSONDecodeError, ValueError):
            return jsonify({"error": "rig configuration could not be loaded"}), 500

        global_atmos = atmospheric_attenuation_enabled(config)
        rigs_by_id = {
            rig.get("rig_id"): rig
            for rig in config.get("rigs", [])
            if isinstance(rig, dict)
        }

        rigs = []
        for rig_id in range(1, 5):
            rig = rigs_by_id.get(rig_id) or _new_rig_scaffold(
                rig_id,
                atmos_enabled=global_atmos,
            )
            camera = (rig.get("devices") or {}).get("camera")
            backend = camera.get("backend") if isinstance(camera, dict) else None
            rigs.append({
                "rig_id": rig_id,
                "photo": deepcopy(rig.get("photo", {})),
                "camera_capabilities": exposure_ui_capabilities(backend),
            })

        return jsonify({"rigs": rigs})

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != {"rigs"}:
        return jsonify({"error": "payload must contain only a rigs array"}), 400
    patches = payload["rigs"]
    if not isinstance(patches, list):
        return jsonify({"error": "rigs must be an array"}), 400

    try:
        config = deepcopy(load_rig_configuration())
        rigs_by_id = {
            rig.get("rig_id"): rig
            for rig in config.get("rigs", [])
            if isinstance(rig, dict)
        }
        for rig_id in range(1, 5):
            rigs_by_id.setdefault(rig_id, _new_rig_scaffold(rig_id))

        patched_ids = set()
        for index, patch in enumerate(patches):
            prefix = f"rigs[{index}]"
            if not isinstance(patch, dict):
                raise ValueError(f"{prefix} must be an object")
            unknown = set(patch) - _RIG_PHOTO_PATCH_FIELDS
            if unknown:
                raise ValueError(
                    f"{prefix} contains unsupported fields: "
                    + ", ".join(sorted(unknown))
                )
            rig_id = patch.get("rig_id")
            if (
                not isinstance(rig_id, int)
                or isinstance(rig_id, bool)
                or not 1 <= rig_id <= 4
            ):
                raise ValueError(f"{prefix}.rig_id must be an integer from 1 to 4")
            if rig_id in patched_ids:
                raise ValueError(f"duplicate rig_id patch: {rig_id}")
            patched_ids.add(rig_id)

            photo_patch = patch.get("photo", {})
            if not isinstance(photo_patch, dict):
                raise ValueError(f"{prefix}.photo must be an object")
            for field in (
                "atmos_enabled",
                "anti_trailing_enabled",
                "mechanical_vibration_enabled",
                "iso_compensation_enabled",
            ):
                if field in photo_patch and not isinstance(photo_patch[field], bool):
                    raise ValueError(f"{prefix}.photo.{field} must be a boolean")

            if "motion_tolerance_px" in photo_patch:
                _validate_positive_number(
                    photo_patch["motion_tolerance_px"],
                    f"{prefix}.photo.motion_tolerance_px",
                )

            if "mechanical_vibration_delay_s" in photo_patch:
                _validate_integer_range(
                    photo_patch["mechanical_vibration_delay_s"],
                    f"{prefix}.photo.mechanical_vibration_delay_s",
                    0,
                    5,
                )

            if "iso_max" in photo_patch:
                _validate_positive_number(
                    photo_patch["iso_max"],
                    f"{prefix}.photo.iso_max",
                    integer=True,
                )

            target = rigs_by_id[rig_id]
            target.setdefault("photo", {}).update(deepcopy(photo_patch))

        config["rigs"] = [rigs_by_id[rig_id] for rig_id in range(1, 5)]
        validate_rig_config(config)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Chargement de la configuration rigs impossible : %s", exc)
        return jsonify({"error": "rig configuration could not be loaded"}), 500

    config_path = _resolve_rig_config_file(TRIGGER_DIR)
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        save_rig_config(config_path, config)
        manager = reload_rig_manager(config)
    except (OSError, ValueError) as exc:
        log.error("Unable to save RIG configuration: %s", exc)
        return jsonify({"error": "rig configuration could not be saved"}), 500

    rigs_summary = normalize_rigs_for_ui(manager)
    socketio.emit(
        "status_update",
        _status_update_payload({"rigs": rigs_summary}),
        namespace="/",
    )
    return jsonify({
        "rigs": rigs_summary,
        "identity_warnings": list(manager.identity_warnings),
    })


def _bound_inventory_reservations(category):
    """Return persisted bindings which may already own hardware."""

    reservations = []
    try:
        config = load_rig_configuration()
    except Exception as exc:
        log.warning(
            "Unable to load RIG bindings for device refresh: %s",
            exc,
        )
        return reservations

    for rig in config.get("rigs", []):
        if not isinstance(rig, dict):
            continue
        devices = rig.get("devices")
        entry = devices.get(category) if isinstance(devices, dict) else None
        if not isinstance(entry, dict):
            continue
        backend = str(entry.get("backend") or "").strip().lower()
        if not backend or backend in {"none", "external"}:
            continue
        reservations.append(deepcopy(entry))
    return reservations


def _bound_mount_inventory_reservations():
    return _bound_inventory_reservations("mount")


def _bound_focuser_inventory_reservations():
    return _bound_inventory_reservations("focuser")


@app.route("/api/rigs/devices/refresh", methods=["POST"])
def api_rig_device_inventory_refresh():
    """Operator inventory refresh, including one admitted automatic Sony optics read."""
    def provision_indi(paths):
        if runtime_client_enabled():
            return get_camera_worker_runtime(log_fn=log.info).provision_unowned_mounts(paths)
        from backend.device_inventory import provision_unowned_indi_mounts
        operator = globals().get("_local_trigger_operator")
        owner = operator if operator is not None and operator.trigger is _trigger_service else _trigger_service
        return owner.run_camera_diagnostic(
            lambda: provision_unowned_indi_mounts(load_rig_configuration(), paths))

    kwargs = {
        "indi_provisioner": provision_indi,
        "reserved_mounts": _bound_mount_inventory_reservations(),
        "reserved_focusers": _bound_focuser_inventory_reservations(),
    }
    if request.args.get("reuse_recent_indi") == "1":
        kwargs["reuse_recent_indi_s"] = 30.0
    inventory = refresh_inventory(**kwargs)
    from backend.sony_registry_operations import registered_inventory, portal_registry
    from backend.sony_camera_registry import SonyRegistryError
    try:
        inventory = registered_inventory(inventory, portal_registry())
    except (OSError, SonyRegistryError):
        pass
    from backend.lens_discovery import focal_mode, refresh_auto_sony_optics
    from backend.sony_worker_binding import is_sony_sdk
    from backend.sony_registry_operations import _persist_rig_config
    auto_rigs = [rig['rig_id'] for rig in load_rig_configuration().get('rigs', [])
                 if is_sony_sdk((rig.get('devices') or {}).get('camera')) and focal_mode(rig) == 'auto']
    if auto_rigs:
        try:
            runtime = get_camera_worker_runtime(log_fn=log.info)
            if runtime_client_enabled():
                result = runtime.sony_optics_refresh_all()
            else:
                result = refresh_auto_sony_optics(runtime, load_config=load_rig_configuration,
                    save_config=_persist_rig_config, trigger_busy=_trigger_active_or_starting,
                    commit_guard=_trigger_service.run_camera_diagnostic)
        except (RuntimeError, OSError):
            # Inventory remains useful even when Sony optics cannot be read.
            # Never retry an unknown RPC outcome.
            result = {'results': [], 'errors': [{'rig_id': rig_id, 'error': 'OPTICS_REFRESH_UNAVAILABLE'}
                                                for rig_id in auto_rigs]}
        inventory['sony_optics_refresh'] = result
    from backend.lens_discovery import refresh_usb_optics
    usb_results = []
    for rig in load_rig_configuration().get("rigs", []):
        binding = (rig.get("devices") or {}).get("camera")
        if (not (rig.get("enabled") or rig["rig_id"] == 1) or not isinstance(binding, dict)
                or binding.get("backend") in (None, "none", "external", "sony_sdk")
                or focal_mode(rig) != "auto"):
            continue
        try:
            runtime = get_camera_worker_runtime(log_fn=log.info)
            result = (runtime.usb_optics_refresh(rig["rig_id"], select_auto=False) if runtime_client_enabled()
                      else refresh_usb_optics(runtime, rig["rig_id"], load_config=load_rig_configuration,
                          save_config=_persist_rig_config, trigger_busy=_trigger_active_or_starting,
                          commit_guard=_trigger_service.run_camera_diagnostic, select_auto=False))
            usb_results.append({"rig_id": rig["rig_id"], **result})
        except (RuntimeError, ValueError, OSError):
            usb_results.append({"rig_id": rig["rig_id"], "error": "OPTICS_REFRESH_UNAVAILABLE"})
    if usb_results:
        inventory["usb_optics_refresh"] = usb_results
    return jsonify(inventory)


def _authoritative_trigger_snapshot():
    service = globals().get("_trigger_service")
    sync_state = getattr(service, "sync_state", None)
    if callable(sync_state):
        sync_state(best_effort=True)
    return _state_store.snapshot("trigger")


from backend.camera_characterization_routes import register_characterization_routes
register_characterization_routes(
    app,
    _authoritative_trigger_snapshot,
    emit_fn=lambda event, payload: socketio.emit(event, payload, namespace="/"),
)

from backend.camera_validation_routes import register_camera_validation_routes
register_camera_validation_routes(
    app,
    _authoritative_trigger_snapshot,
    root=TRIGGER_DIR,
    emit_fn=lambda event, payload: socketio.emit(event, payload, namespace="/"),
)

from backend.sony_wifi_routes import register_sony_wifi_routes
from backend.camera_characterization import JOB as _sony_usb_characterization_job
from backend.camera_validation import JOB as _sony_usb_validation_job
register_sony_wifi_routes(
    app, runtime_getter=lambda: get_camera_worker_runtime(log_fn=log.info),
    config_loader=load_rig_configuration, trigger_busy=lambda: _trigger_active_or_starting(),
    maintenance_busy=lambda: _sony_usb_characterization_job.running or _sony_usb_validation_job.running,
    config_changed=reload_rig_manager,
)

# ══════════════════════════════════════════════════════════════════════════════
# API — STATUT
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/api/status")
def api_status():
    camera_info = _state_store.snapshot("camera") or {}
    try:
        rigs = normalize_rigs_for_ui(get_rig_manager())
    except Exception as exc:
        log.warning("Unable to load RIGs: %s", exc)
        rigs = [
            {"rig_id": rig_id, "name": f"RIG {rig_id}", "enabled": False}
            for rig_id in range(1, 5)
        ]
    with _state_lock:
        gps     = dict(_state["gps"])
        trigger = dict(_state["trigger"])
    return jsonify({
        "time":    _time_payload(),
        "gps":     gps,
        "camera":  camera_info,
        "trigger": trigger,
        "eclipse": _load_eclipse_json(),
        "circumstances": _state_store.snapshot("circumstances"),
        "capture": _state_store.snapshot("capture"),
        "devices": _devices_snapshot(),
        "rigs": rigs,
    })


# ══════════════════════════════════════════════════════════════════════════════
# API — FOCUSER
# ══════════════════════════════════════════════════════════════════════════════

def _trace_rig_stop(device_type, fixed_rig_id=None):
    """Trace one STOP request at its Flask route boundary."""
    def decorator(route):
        @wraps(route)
        def traced(*args, **kwargs):
            if fixed_rig_id is None:
                rig_id = kwargs.get("rig_id", args[0] if args else None)
            else:
                rig_id = fixed_rig_id
            start_utc = datetime.now(timezone.utc)
            try:
                result = route(*args, **kwargs)
            except Exception as exc:
                end_utc = datetime.now(timezone.utc)
                rig_trace.trace_event(f"{device_type}.stop", {
                    "rig_id": rig_id,
                    "device_type": device_type,
                    "action": "stop",
                    "start_utc": start_utc.isoformat(),
                    "end_utc": end_utc.isoformat(),
                    "duration_ms": (
                        end_utc - start_utc
                    ).total_seconds() * 1000.0,
                    "status": "error",
                    "code": getattr(exc, "code", type(exc).__name__),
                    "message": str(exc),
                })
                raise

            end_utc = datetime.now(timezone.utc)
            response = app.make_response(result)
            trace_payload = {
                "rig_id": rig_id,
                "device_type": device_type,
                "action": "stop",
                "start_utc": start_utc.isoformat(),
                "end_utc": end_utc.isoformat(),
                "duration_ms": (
                    end_utc - start_utc
                ).total_seconds() * 1000.0,
                "status": "success" if response.status_code < 400 else "error",
            }
            if response.status_code >= 400:
                body = response.get_json(silent=True) or {}
                trace_payload["code"] = body.get(
                    "code", f"HTTP_{response.status_code}"
                )
                trace_payload["message"] = body.get(
                    "message", body.get("error", response.status)
                )
            rig_trace.trace_event(f"{device_type}.stop", trace_payload)
            return result

        return traced
    return decorator

@app.route("/api/focuser/status")
def api_focuser_status():
    inactive = require_device_active("focuser")
    if inactive is not None:
        return inactive
    status = dict(_focuser_service.status())
    status["plugin"] = _selected_device_plugin("focuser")
    return jsonify(status)


@app.route("/api/focuser/mode", methods=["POST"])
def api_focuser_mode():
    guarded = _focuser_post_guard()
    if guarded is not None:
        return guarded
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid focuser payload."}), 400
    mode = payload.get("mode")
    if mode not in ("slow", "fast"):
        return jsonify({"error": "Field 'mode' must be 'slow' or 'fast'."}), 400
    return _focuser_result(_focuser_service.set_mode(mode))


@app.route("/api/focuser/home", methods=["POST"])
def api_focuser_home():
    guarded = _focuser_post_guard()
    if guarded is not None:
        return guarded
    conflict = _focuser_motion_conflict()
    if conflict is not None:
        return conflict
    return _focuser_result(_focuser_service.home())


@app.route("/api/focuser/stop", methods=["POST"])
@_trace_rig_stop("focuser", fixed_rig_id=1)
def api_focuser_stop():
    guarded = _focuser_post_guard()
    if guarded is not None:
        return guarded
    return _focuser_result(_focuser_service.stop())


@app.route("/api/focuser/move_to", methods=["POST"])
def api_focuser_move_to():
    guarded = _focuser_post_guard()
    if guarded is not None:
        return guarded
    conflict = _focuser_motion_conflict()
    if conflict is not None:
        return conflict
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid focuser payload."}), 400
    try:
        position = _json_int(payload, "position")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return _focuser_result(_focuser_service.move_to(position))


@app.route("/api/focuser/step", methods=["POST"])
def api_focuser_step():
    guarded = _focuser_post_guard()
    if guarded is not None:
        return guarded
    conflict = _focuser_motion_conflict()
    if conflict is not None:
        return conflict
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid focuser payload."}), 400
    direction = payload.get("direction")
    legacy_delta = None
    if "delta" in payload:
        try:
            legacy_delta = _json_int(payload, "delta")
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    if direction is None:
        if legacy_delta is None:
            return jsonify({"error": "Field 'direction' is required."}), 400
        if legacy_delta == 0:
            return jsonify({"error": "Field 'delta' must be non-zero."}), 400
        direction = "increase" if legacy_delta > 0 else "decrease"
    elif direction not in ("increase", "decrease"):
        return jsonify({
            "error": "Field 'direction' must be 'increase' or 'decrease'.",
            "code": "INVALID_DIRECTION",
        }), 400
    elif legacy_delta is not None:
        delta_matches_direction = (
            (direction == "increase" and legacy_delta > 0)
            or (direction == "decrease" and legacy_delta < 0)
        )
        if not delta_matches_direction:
            return jsonify({
                "error": "Fields 'direction' and 'delta' contradict each other.",
                "code": "INVALID_DIRECTION",
            }), 400

    sign = 1 if direction == "increase" else -1
    delta = sign * _focuser_service.active_step()
    return _focuser_result(_focuser_service.move_relative(delta))


@app.route("/api/focuser/jog/start", methods=["POST"])
def api_focuser_jog_start():
    guarded = _focuser_post_guard()
    if guarded is not None:
        return guarded
    conflict = _focuser_motion_conflict()
    if conflict is not None:
        return conflict
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid focuser payload."}), 400
    direction = payload.get("direction")
    if direction not in ("increase", "decrease", "in", "out"):
        return jsonify({
            "error": (
                "Field 'direction' must be 'increase', 'decrease', 'in' or 'out'."
            ),
            "code": "INVALID_DIRECTION",
        }), 400
    return _focuser_result(_focuser_service.start_jog(direction))


@app.route("/api/focuser/jog/stop", methods=["POST"])
def api_focuser_jog_stop():
    guarded = _focuser_post_guard()
    if guarded is not None:
        return guarded
    return _focuser_result(_focuser_service.stop_jog())


@app.route("/api/focuser/set_step", methods=["POST"])
def api_focuser_set_step():
    guarded = _focuser_post_guard()
    if guarded is not None:
        return guarded
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid focuser payload."}), 400
    try:
        coarse = _json_int(payload, "coarse", required=False)
        fine = _json_int(payload, "fine", required=False)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if coarse is None and fine is None:
        return jsonify({"error": "At least one step value is required."}), 400
    return _focuser_result(_focuser_service.set_step(coarse=coarse, fine=fine))


def _focuser_service_factory_provider(binding):
    return lambda: FocuserService(
        _state_store,
        log_fn=log.info,
        config=dict(binding.focuser_entry),
        selected_plugin=binding.backend,
        persist_policy="volatile",
    )


def _rig_focuser_worker(rig_id):
    try:
        rig = get_rig_manager().get_rig(rig_id)
    except ValueError as exc:
        return None, (jsonify({"error": str(exc)}), 400)
    runtime = get_focuser_worker_runtime(
        log_fn=log.info,
        state_path=STATE_FILE,
    )
    runtime.reconcile(load_rig_configuration())
    worker = runtime.get_for_rig(rig_id)
    if worker is None:
        return None, (jsonify({
            "error": f"focuser is not configured for rig {rig_id}",
            "code": "DEVICE_NOT_CONFIGURED",
            "rig_id": rig_id,
            "device_type": "focuser",
        }), 409)
    return worker, None


def _rig_focuser_guard(rig_id):
    worker, error = _rig_focuser_worker(rig_id)
    if error is not None:
        return None, error
    guarded = _focuser_post_guard(require_active=False)
    return (None, guarded) if guarded is not None else (worker, None)


def _rig_focuser_result(rig_id, result):
    payload = dict(result)
    payload.update({"rig_id": rig_id, "device_type": "focuser"})
    socketio.emit("focuser_update", payload, namespace="/")
    return jsonify(result)


def _rig_focuser_error(rig_id, exc, *, status=503):
    """Keep focuser API failures JSON so the controls UI can report them."""
    return _focuser_io_error_response(
        exc,
        rig_id=rig_id,
        status=status,
    )


def _rig_focuser_action(rig_id, operation, *args, **kwargs):
    try:
        result = operation(*args, **kwargs)
    except Exception as exc:
        log.info("focuser action for rig %s failed: %s", rig_id, exc)
        return _rig_focuser_error(rig_id, exc)
    return _rig_focuser_result(rig_id, result)


def _rig_focuser_service_call(worker, method, *args):
    operation = getattr(worker, method, None)
    if callable(operation):
        return operation(*args)
    return worker._call(method, *args)


@app.route("/api/rigs/<int:rig_id>/focuser/status")
def api_rig_focuser_status(rig_id):
    worker, error = _rig_focuser_worker(rig_id)
    if error is not None:
        return error
    # A read-only status request must not publish focuser_update.  The browser
    # handles focuser_update by refreshing this endpoint; emitting here would
    # therefore create an HTTP -> Socket.IO -> HTTP feedback loop.
    try:
        return jsonify(worker.status())
    except Exception as exc:
        log.info("focuser status for rig %s failed: %s", rig_id, exc)
        return _rig_focuser_error(rig_id, exc)


@app.route("/api/rigs/<int:rig_id>/focuser/mode", methods=["POST"])
def api_rig_focuser_mode(rig_id):
    worker, error = _rig_focuser_guard(rig_id)
    if error is not None:
        return error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid focuser payload."}), 400
    mode = payload.get("mode")
    if mode not in ("slow", "fast"):
        return jsonify({"error": "Field 'mode' must be 'slow' or 'fast'."}), 400
    return _rig_focuser_action(
        rig_id,
        _rig_focuser_service_call,
        worker,
        "set_mode",
        mode,
    )


@app.route("/api/rigs/<int:rig_id>/focuser/home", methods=["POST"])
def api_rig_focuser_home(rig_id):
    worker, error = _rig_focuser_guard(rig_id)
    if error is not None:
        return error
    conflict = _focuser_motion_conflict(worker, rig_id=rig_id)
    if conflict is not None:
        return conflict
    return _rig_focuser_action(rig_id, worker.home)


@app.route("/api/rigs/<int:rig_id>/focuser/stop", methods=["POST"])
@_trace_rig_stop("focuser")
def api_rig_focuser_stop(rig_id):
    worker, error = _rig_focuser_guard(rig_id)
    if error is not None:
        return error
    return _rig_focuser_action(rig_id, worker.stop)


@app.route("/api/rigs/<int:rig_id>/focuser/move_to", methods=["POST"])
def api_rig_focuser_move_to(rig_id):
    worker, error = _rig_focuser_guard(rig_id)
    if error is not None:
        return error
    conflict = _focuser_motion_conflict(worker, rig_id=rig_id)
    if conflict is not None:
        return conflict
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid focuser payload."}), 400
    try:
        position = _json_int(payload, "position")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return _rig_focuser_action(rig_id, worker.move_to, position)


@app.route("/api/rigs/<int:rig_id>/focuser/step", methods=["POST"])
def api_rig_focuser_step(rig_id):
    worker, error = _rig_focuser_guard(rig_id)
    if error is not None:
        return error
    conflict = _focuser_motion_conflict(worker, rig_id=rig_id)
    if conflict is not None:
        return conflict
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid focuser payload."}), 400
    direction = payload.get("direction")
    legacy_delta = None
    if "delta" in payload:
        try:
            legacy_delta = _json_int(payload, "delta")
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    if direction is None:
        if legacy_delta is None:
            return jsonify({"error": "Field 'direction' is required."}), 400
        if legacy_delta == 0:
            return jsonify({"error": "Field 'delta' must be non-zero."}), 400
        direction = "increase" if legacy_delta > 0 else "decrease"
    elif direction not in ("increase", "decrease"):
        return jsonify({
            "error": "Field 'direction' must be 'increase' or 'decrease'.",
            "code": "INVALID_DIRECTION",
        }), 400
    elif legacy_delta is not None:
        matches = ((direction == "increase" and legacy_delta > 0)
                   or (direction == "decrease" and legacy_delta < 0))
        if not matches:
            return jsonify({
                "error": "Fields 'direction' and 'delta' contradict each other.",
                "code": "INVALID_DIRECTION",
            }), 400
    sign = 1 if direction == "increase" else -1
    try:
        active_step = _rig_focuser_service_call(worker, "active_step")
    except Exception as exc:
        log.info("focuser active step for rig %s failed: %s", rig_id, exc)
        return _rig_focuser_error(rig_id, exc)
    return _rig_focuser_action(
        rig_id,
        worker.move_relative,
        sign * active_step,
    )


@app.route("/api/rigs/<int:rig_id>/focuser/jog/start", methods=["POST"])
def api_rig_focuser_jog_start(rig_id):
    worker, error = _rig_focuser_guard(rig_id)
    if error is not None:
        return error
    conflict = _focuser_motion_conflict(worker, rig_id=rig_id)
    if conflict is not None:
        return conflict
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid focuser payload."}), 400
    direction = payload.get("direction")
    if direction not in ("increase", "decrease", "in", "out"):
        return jsonify({
            "error": (
                "Field 'direction' must be 'increase', 'decrease', 'in' or 'out'."
            ),
            "code": "INVALID_DIRECTION",
        }), 400
    return _rig_focuser_action(rig_id, worker.start_jog, direction)


@app.route("/api/rigs/<int:rig_id>/focuser/jog/stop", methods=["POST"])
@_trace_rig_stop("focuser")
def api_rig_focuser_jog_stop(rig_id):
    worker, error = _rig_focuser_guard(rig_id)
    if error is not None:
        return error
    return _rig_focuser_action(rig_id, worker.stop_jog)


@app.route("/api/rigs/<int:rig_id>/focuser/set_step", methods=["POST"])
def api_rig_focuser_set_step(rig_id):
    worker, error = _rig_focuser_guard(rig_id)
    if error is not None:
        return error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid focuser payload."}), 400
    try:
        coarse = _json_int(payload, "coarse", required=False)
        fine = _json_int(payload, "fine", required=False)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if coarse is None and fine is None:
        return jsonify({"error": "At least one step value is required."}), 400
    return _rig_focuser_action(
        rig_id,
        worker.set_step,
        coarse=coarse,
        fine=fine,
    )


# ═════════════════════════════════════════════════════════════════════════════
# API — MOUNT
# ═══════════════════════════════════════════════════════════════════════════════

def _mount_indi_error(exc):
    return jsonify({"error": str(exc), "code": exc.code}), 400


def _mount_service_factory_provider(binding):
    return lambda: MountService(
        _state_store,
        log_fn=log.info,
        config=dict(binding.mount_entry),
        selected_plugin=binding.backend,
    )


def _rig_mount_worker(rig_id):
    try:
        rig = get_rig_manager().get_rig(rig_id)
    except ValueError as exc:
        return None, (jsonify({"error": str(exc)}), 400)

    runtime = get_mount_worker_runtime(
        log_fn=log.info,
        state_path=STATE_FILE,
    )
    runtime.reconcile(load_rig_configuration())
    worker = runtime.get_for_rig(rig_id)
    if worker is None:
        return None, (jsonify({
            "error": f"mount is not configured for rig {rig_id}",
            "code": "DEVICE_NOT_CONFIGURED",
            "rig_id": rig_id,
            "device_type": "mount",
        }), 409)
    return worker, None


def _rig_mount_emit(rig_id, result):
    payload = dict(result)
    payload.update({"rig_id": rig_id, "device_type": "mount"})
    socketio.emit("mount_update", payload, namespace="/")
    return jsonify(result)


def _rig_mount_error(rig_id, exc, *, status=400, code=None):
    payload = {
        "status": "error",
        "rig_id": rig_id,
        "device_type": "mount",
        "error": str(exc),
    }
    resolved_code = code if code is not None else getattr(exc, "code", None)
    if resolved_code is not None:
        payload["code"] = resolved_code
    socketio.emit("mount_update", payload, namespace="/")
    response = {"error": str(exc)}
    if resolved_code is not None:
        response["code"] = resolved_code
    return jsonify(response), status


def _rig_mount_tracking_guard(rig_id):
    worker, error = _rig_mount_worker(rig_id)
    if error is not None:
        return None, error
    trigger_state = _state_store.snapshot("trigger") or {}
    rigs = trigger_state.get("rigs") or {}
    rig_state = rigs.get(str(rig_id)) or {}
    if rig_state.get("running"):
        exc = RuntimeError(
            "Mount tracking changes are forbidden during an active trigger."
        )
        return None, _rig_mount_error(
            rig_id, exc, status=409, code="TRIGGER_RUNNING"
        )
    return worker, None


@app.route("/api/rigs/<int:rig_id>/mount/status")
def api_rig_mount_status(rig_id):
    worker, error = _rig_mount_worker(rig_id)
    if error is not None:
        return error
    try:
        result = worker.status()
    except IndiClientError as exc:
        return _rig_mount_error(rig_id, exc)
    return _rig_mount_emit(rig_id, result)


@app.route("/api/rigs/<int:rig_id>/mount/sync", methods=["POST"])
def api_rig_mount_sync(rig_id):
    worker, error = _rig_mount_worker(rig_id)
    if error is not None:
        return error
    if _trigger_active_or_starting(rig_id):
        return _rig_mount_error(
            rig_id,
            RuntimeError(
                "Mount synchronization is forbidden during an active trigger."
            ),
            status=409,
            code="TRIGGER_RUNNING",
        )

    gps = _state_store.snapshot("gps") or {}
    if gps.get("synced") is not True:
        return _rig_mount_error(
            rig_id,
            RuntimeError(
                "GPS synchronization is required before mount synchronization."
            ),
            status=409,
            code="GPS_NOT_SYNCED",
        )

    latitude = gps.get("lat")
    longitude = gps.get("lon")
    elevation = gps.get("alt")

    utc_offset_minutes = gps.get("utc_offset_minutes")
    if (
        isinstance(utc_offset_minutes, bool)
        or not isinstance(utc_offset_minutes, (int, float))
        or not -1440 <= float(utc_offset_minutes) <= 1440
    ):
        return _rig_mount_error(
            rig_id,
            RuntimeError(
                "GPS UTC offset is required before mount synchronization."
            ),
            status=409,
            code="GPS_TIMEZONE_UNAVAILABLE",
        )

    now_utc = datetime.now(timezone.utc)
    utc_offset_hours = float(utc_offset_minutes) / 60.0
    utc_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%S")

    try:
        result = worker.sync_site_time(
            latitude,
            longitude,
            elevation,
            utc_iso,
            utc_offset_hours,
        )
    except IndiClientError as exc:
        return _rig_mount_error(rig_id, exc)
    except (ValueError, RuntimeError) as exc:
        return _rig_mount_error(rig_id, exc)

    return _rig_mount_emit(rig_id, result)


@app.route("/api/rigs/<int:rig_id>/mount/tracking/mode", methods=["POST"])
def api_rig_mount_tracking_mode(rig_id):
    worker, error = _rig_mount_tracking_guard(rig_id)
    if error is not None:
        return error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.get("mode") not in {
        "solar", "sidereal"
    }:
        return jsonify({
            "error": "Field 'mode' must be 'solar' or 'sidereal'."
        }), 400
    try:
        result = worker.set_tracking_mode(payload["mode"])
    except IndiClientError as exc:
        return _rig_mount_error(rig_id, exc)
    except (ValueError, RuntimeError) as exc:
        return _rig_mount_error(rig_id, exc)
    return _rig_mount_emit(rig_id, result)


@app.route("/api/rigs/<int:rig_id>/mount/tracking/start", methods=["POST"])
def api_rig_mount_tracking_start(rig_id):
    worker, error = _rig_mount_tracking_guard(rig_id)
    if error is not None:
        return error
    try:
        result = worker.start_tracking()
    except IndiClientError as exc:
        return _rig_mount_error(rig_id, exc)
    except (ValueError, RuntimeError) as exc:
        return _rig_mount_error(rig_id, exc)
    return _rig_mount_emit(rig_id, result)


@app.route("/api/rigs/<int:rig_id>/mount/tracking/stop", methods=["POST"])
@_trace_rig_stop("mount")
def api_rig_mount_tracking_stop(rig_id):
    worker, error = _rig_mount_tracking_guard(rig_id)
    if error is not None:
        return error
    try:
        result = worker.stop_tracking()
    except IndiClientError as exc:
        return _rig_mount_error(rig_id, exc)
    except (ValueError, RuntimeError) as exc:
        return _rig_mount_error(rig_id, exc)
    return _rig_mount_emit(rig_id, result)


@app.route("/api/rigs/<int:rig_id>/mount/speed", methods=["POST"])
def api_rig_mount_speed(rig_id):
    worker, error = _rig_mount_worker(rig_id)
    if error is not None:
        return error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid mount payload."}), 400
    try:
        if "speed" not in payload:
            raise ValueError("Missing field 'speed'.")
        result = worker.set_speed(payload["speed"])
    except IndiClientError as exc:
        return _rig_mount_error(rig_id, exc)
    except (ValueError, RuntimeError) as exc:
        return _rig_mount_error(rig_id, exc)
    return _rig_mount_emit(rig_id, result)


_MOUNT_SLEW_GESTURE_LOCK = threading.Lock()
_MOUNT_RELEASED_SLEW_GESTURES: dict[tuple[int, str], float] = {}
_MOUNT_SLEW_GESTURE_TTL_S = 15.0


def _mount_slew_gesture_id(payload):
    if not isinstance(payload, dict):
        return None
    value = payload.get("gesture_id")
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Field 'gesture_id' must be a string.")
    value = value.strip()
    if not value or len(value) > 128:
        raise ValueError("Field 'gesture_id' must contain 1 to 128 characters.")
    return value


def _prune_mount_slew_gestures_locked(now):
    stale = [
        key
        for key, when in _MOUNT_RELEASED_SLEW_GESTURES.items()
        if now - when > _MOUNT_SLEW_GESTURE_TTL_S
    ]
    for key in stale:
        _MOUNT_RELEASED_SLEW_GESTURES.pop(key, None)


def _mark_mount_slew_released(rig_id, gesture_id):
    if not gesture_id:
        return
    now = time.monotonic()
    with _MOUNT_SLEW_GESTURE_LOCK:
        _prune_mount_slew_gestures_locked(now)
        _MOUNT_RELEASED_SLEW_GESTURES[(int(rig_id), gesture_id)] = now


def _consume_mount_slew_release(rig_id, gesture_id):
    if not gesture_id:
        return False
    now = time.monotonic()
    with _MOUNT_SLEW_GESTURE_LOCK:
        _prune_mount_slew_gestures_locked(now)
        return (
            _MOUNT_RELEASED_SLEW_GESTURES.pop(
                (int(rig_id), gesture_id),
                None,
            )
            is not None
        )


@app.route("/api/rigs/<int:rig_id>/mount/slew/start", methods=["POST"])
def api_rig_mount_slew_start(rig_id):
    worker, error = _rig_mount_worker(rig_id)
    if error is not None:
        return error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid mount payload."}), 400
    direction = payload.get("direction")
    if direction not in ("north", "south", "east", "west"):
        return jsonify({
            "error": (
                "Field 'direction' must be 'north', 'south', 'east' or 'west'."
            )
        }), 400
    try:
        gesture_id = _mount_slew_gesture_id(payload)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    # A very short press can deliver STOP before START through two independent
    # HTTP requests.  Remember the release and never allow that late START to
    # reach the hardware.
    if gesture_id and _consume_mount_slew_release(rig_id, gesture_id):
        try:
            result = worker.stop()
        except IndiClientError as exc:
            return _rig_mount_error(rig_id, exc)
        except (ValueError, RuntimeError) as exc:
            return _rig_mount_error(rig_id, exc)
        return _rig_mount_emit(rig_id, result)

    try:
        result = worker.start_slew(direction)
    except IndiClientError as exc:
        return _rig_mount_error(rig_id, exc)
    except (ValueError, RuntimeError) as exc:
        if "homing" in str(exc).lower():
            return _rig_mount_error(rig_id, exc, status=409, code="MOUNT_HOMING")
        return _rig_mount_error(rig_id, exc)

    # STOP may have arrived while START was being executed.  In that case,
    # issue an authoritative STOP again before reporting the command complete.
    if gesture_id and _consume_mount_slew_release(rig_id, gesture_id):
        try:
            result = worker.stop()
        except IndiClientError as exc:
            return _rig_mount_error(rig_id, exc)
        except (ValueError, RuntimeError) as exc:
            return _rig_mount_error(rig_id, exc)

    return _rig_mount_emit(rig_id, result)


@app.route("/api/rigs/<int:rig_id>/mount/home", methods=["POST"])
def api_rig_mount_home(rig_id):
    worker, error = _rig_mount_worker(rig_id)
    if error is not None:
        return error
    try:
        result = worker.home_start()
    except IndiClientError as exc:
        return _rig_mount_error(rig_id, exc)
    except (ValueError, RuntimeError) as exc:
        return _rig_mount_error(rig_id, exc)
    return _rig_mount_emit(rig_id, result)


@app.route("/api/rigs/<int:rig_id>/mount/slew/stop", methods=["POST"])
@_trace_rig_stop("mount")
def api_rig_mount_slew_stop(rig_id):
    worker, error = _rig_mount_worker(rig_id)
    if error is not None:
        return error

    payload = request.get_json(silent=True)
    try:
        gesture_id = _mount_slew_gesture_id(
            payload if isinstance(payload, dict) else None
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if gesture_id:
        _mark_mount_slew_released(rig_id, gesture_id)

    try:
        result = worker.stop()
    except IndiClientError as exc:
        return _rig_mount_error(rig_id, exc)
    except (ValueError, RuntimeError) as exc:
        return _rig_mount_error(rig_id, exc)
    return _rig_mount_emit(rig_id, result)


@app.route("/api/mount/status")
def api_mount_status():
    inactive = require_device_active("mount")
    if inactive is not None:
        return inactive
    try:
        status = dict(_mount_service.status())
    except IndiClientError as exc:
        return _mount_indi_error(exc)
    status.setdefault("tracking_mode", "solar")
    status.setdefault("tracking_enabled", False)
    status.setdefault("tracking_caps", None)
    status["plugin"] = _selected_device_plugin("mount")
    return jsonify(status)


def _mount_tracking_guard():
    inactive = require_device_active("mount")
    if inactive is not None:
        return inactive
    trigger_state = _state_store.snapshot("trigger") or {}
    rigs = trigger_state.get("rigs") or {}
    if (rigs.get("1") or {}).get("running"):
        return jsonify({
            "error": "Mount tracking changes are forbidden during an active trigger.",
            "code": "TRIGGER_RUNNING",
        }), 409
    return None


@app.route("/api/mount/tracking/mode", methods=["POST"])
def api_mount_tracking_mode():
    guarded = _mount_tracking_guard()
    if guarded is not None:
        return guarded
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.get("mode") not in {
        "solar", "sidereal"
    }:
        return jsonify({
            "error": "Field 'mode' must be 'solar' or 'sidereal'."
        }), 400
    try:
        result = _mount_service.set_tracking_mode(payload["mode"])
    except IndiClientError as exc:
        return _mount_indi_error(exc)
    except (ValueError, RuntimeError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result)


@app.route("/api/mount/tracking/start", methods=["POST"])
def api_mount_tracking_start():
    guarded = _mount_tracking_guard()
    if guarded is not None:
        return guarded
    try:
        result = _mount_service.start_tracking()
    except IndiClientError as exc:
        return _mount_indi_error(exc)
    except (ValueError, RuntimeError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result)


@app.route("/api/mount/tracking/stop", methods=["POST"])
@_trace_rig_stop("mount", fixed_rig_id=1)
def api_mount_tracking_stop():
    guarded = _mount_tracking_guard()
    if guarded is not None:
        return guarded
    try:
        result = _mount_service.stop_tracking()
    except IndiClientError as exc:
        return _mount_indi_error(exc)
    except (ValueError, RuntimeError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result)


@app.route("/api/mount/speed", methods=["POST"])
def api_mount_speed():
    inactive = require_device_active("mount")
    if inactive is not None:
        return inactive
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid mount payload."}), 400
    try:
        if "speed" not in payload:
            raise ValueError("Missing field 'speed'.")
        speed = payload["speed"]
        result = _mount_service.set_speed(speed)
    except IndiClientError as exc:
        return _mount_indi_error(exc)
    except (ValueError, RuntimeError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result)


@app.route("/api/mount/slew/start", methods=["POST"])
def api_mount_slew_start():
    inactive = require_device_active("mount")
    if inactive is not None:
        return inactive
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid mount payload."}), 400
    direction = payload.get("direction")
    if direction not in ("north", "south", "east", "west"):
        return jsonify({
            "error": (
                "Field 'direction' must be 'north', 'south', 'east' or 'west'."
            )
        }), 400
    try:
        result = _mount_service.start_slew(direction)
    except IndiClientError as exc:
        return _mount_indi_error(exc)
    except (ValueError, RuntimeError) as exc:
        if "homing" in str(exc).lower():
            return jsonify({
                "error": str(exc),
                "code": "MOUNT_HOMING",
            }), 409
        return jsonify({"error": str(exc)}), 400
    return jsonify(result)


@app.route("/api/mount/home", methods=["POST"])
def api_mount_home():
    inactive = require_device_active("mount")
    if inactive is not None:
        return inactive
    try:
        result = _mount_service.home_start()
    except IndiClientError as exc:
        return _mount_indi_error(exc)
    except (ValueError, RuntimeError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result)


@app.route("/api/mount/slew/stop", methods=["POST"])
@_trace_rig_stop("mount", fixed_rig_id=1)
def api_mount_slew_stop():
    inactive = require_device_active("mount")
    if inactive is not None:
        return inactive
    try:
        result = _mount_service.stop()
    except IndiClientError as exc:
        return _mount_indi_error(exc)
    return jsonify(result)


def _brand_from_model(model):
    """Déduit la marque à partir du modèle déclaré par gphoto2."""
    from plugins.camera.nikon import NikonDSLRPlugin, NikonZPlugin
    from plugins.camera.sony import SonyPlugin

    if SonyPlugin.matches(model):
        return "SONY"
    if NikonZPlugin.matches(model) or NikonDSLRPlugin.matches(model):
        return "NIKON"
    if model and model.split():
        return model.split()[0].upper()
    return "Unknown"


def _get_camera_model_info(camera):
    """Lit marque, modèle et batterie depuis la config gphoto2."""
    brand   = None
    model   = None
    battery = None
    try:
        from plugins.camera import get_camera_model
        full_model = get_camera_model(camera)
        model = full_model
        brand = _brand_from_model(model)
    except Exception:
        pass
    try:
        config  = camera.get_config()
        bat     = config.get_child_by_name("batterylevel")
        battery = bat.get_value()
    except Exception:
        pass
    return brand, model, battery

def _get_camera_status():
    """Return already-known camera state without touching camera hardware."""
    with _state_lock:
        camera = _state.get("camera")
        return dict(camera) if isinstance(camera, dict) else {}

def _load_eclipse_json():
    try:
        if JSON_FILE.exists():
            with open(JSON_FILE, encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return None

# ══════════════════════════════════════════════════════════════════════════════
# API — GPS (acquisition ponctuelle opérateur)
# ══════════════════════════════════════════════════════════════════════════════

def _emit_backend(event, payload):
    socketio.emit(event, payload, namespace="/")
    if event == "gps_update" and payload.get("synced"):
        status_payload = _status_update_payload({"gps": payload})
        new_time = status_payload["time"]
        socketio.emit("status_update", status_payload, namespace="/")
        socketio.emit("clock_reset", {
            "new_utc": new_time["utc"]["iso"],
            "new_utc_epoch_ms": new_time["backend_utc_epoch_ms"],
            "new_local_epoch_ms": new_time["backend_local_epoch_ms"],
        }, namespace="/")

def _sync_time_backend(gps_time, dry_run=False):
    from scripts.gps_sync import sync_system_time
    return sync_system_time(gps_time, dry_run=dry_run)


def _adjust_time_backend(offset_seconds, dry_run=False):
    from scripts.gps_sync import adjust_system_time
    return adjust_system_time(offset_seconds, dry_run=dry_run)

_gps_controller = GpsController(
    _state_store, GPS_CONFIG_FILE,
    timezone_fn=lambda lat, lon, eclipse_date=None: _backend_timezone(lat, lon, eclipse_date, log=log),
    time_sync_fn=_sync_time_backend, time_adjust_fn=_adjust_time_backend, log_fn=_append_log, emit_fn=_emit_backend)

@app.route("/api/gps/smartphone/time_probe", methods=["POST"])
def api_gps_smartphone_time_probe():
    t2_ns = time.time_ns()
    inactive = require_device_active("gps")
    if inactive is not None:
        return inactive
    if _selected_device_plugin("gps") != "smartphone":
        return jsonify({
            "error": "Smartphone is not the selected GPS source.",
            "code": "GPS_SOURCE_MISMATCH",
        }), 409
    t3_ns = time.time_ns()
    return jsonify({
        "t2_epoch_ms": t2_ns / 1_000_000.0,
        "t3_epoch_ms": t3_ns / 1_000_000.0,
    })

@app.route("/api/gps/sync", methods=["POST"])
@app.route("/api/gps/sync_time_location", methods=["POST"])
def api_gps_sync():
    return _start_gps_sync("time_location")

@app.route("/api/gps/sync_time", methods=["POST"])
def api_gps_sync_time():
    return _start_gps_sync("time_only")

@app.route("/api/gps/get_location", methods=["POST"])
def api_gps_get_location():
    return _start_gps_sync("location_only")

def _trigger_active_or_starting(rig_id=None):
    """Return authoritative Trigger activity, including the pre-Popen window."""
    trigger_state = _state_store.snapshot("trigger") or {}
    rigs = trigger_state.get("rigs") or {}
    active = (
        any((rig or {}).get("running") for rig in rigs.values())
        if rig_id is None
        else bool((rigs.get(str(rig_id)) or {}).get("running"))
    )

    service = globals().get("_trigger_service")
    operator = globals().get("_local_trigger_operator")
    if operator is not None and operator.trigger is service:
        service = operator
    if not active and service is not None:
        active = (
            service.any_active_or_starting()
            if rig_id is None
            else service.is_active_or_starting(rig_id)
        )
    return bool(active)


def _start_gps_sync(mode):
    inactive = require_device_active("gps")
    if inactive is not None:
        return inactive

    # Use the same admission lock as Trigger START.  GpsController.start()
    # publishes gps_sync_running synchronously before returning, so once this
    # section releases the lock a competing Trigger START will fail closed in
    # validate_start() instead of racing a system-clock adjustment.
    from backend.runtime_interlock import (
        TriggerActiveError,
        start_maintenance_if_trigger_idle,
    )

    try:
        started = start_maintenance_if_trigger_idle(
            _trigger_active_or_starting,
            lambda: _gps_controller.start(timeout_s=60.0, mode=mode),
        )
    except TriggerActiveError:
        return jsonify({
            "error": "GPS synchronization is forbidden while a trigger is active or starting.",
            "code": "TRIGGER_RUNNING",
        }), 409

    if not started:
        return jsonify({"error": "GPS synchronization is already in progress."}), 409
    return jsonify({"status": "started"})

@app.route("/api/gps/state")
def api_gps_state_get():
    return jsonify(_state_store.snapshot("gps"))

@app.route("/api/gps/state", methods=["POST"])
def api_gps_state_set():
    data = request.json or {}; values = {}
    for key in ("lat", "lon", "alt"):
        if key in data: values[key] = float(data[key])
    current = _state_store.snapshot("gps")
    lat = values.get("lat", current.get("lat")); lon = values.get("lon", current.get("lon"))
    values.update({"synced": True, "sync_time": datetime.now(timezone.utc).isoformat()})
    if lat is not None and lon is not None:
        values["timezone"] = f"UTC{_backend_timezone(lat, lon, None, log=log):+g}"
    snap = _state_store.update_section("gps", values, persist=True)
    socketio.emit("gps_update", snap)
    return jsonify({"status": "ok"})

def _camera_trigger_conflict(rig_id=None):
    # RIG 1 always participates, but secondary RIGs are opt-in. A disabled
    # secondary RIG cannot own a Trigger, so stale/published state for it must
    # not mask the route's normal DEVICE_NOT_CONFIGURED result.
    if rig_id is not None and rig_id != 1:
        try:
            configured_rig = get_rig_manager().get_rig(rig_id)
        except ValueError:
            configured_rig = None
        if configured_rig is not None and configured_rig.enabled is not True:
            return None

    if not _trigger_active_or_starting(rig_id):
        return None
    return jsonify({
        "error": "Camera diagnostics are forbidden while a trigger is active or starting.",
        "code": "TRIGGER_RUNNING",
        "rig_id": rig_id,
    }), 409


@app.route("/api/camera/probe", methods=["POST"])
def api_camera_probe():
    """Compatibility probe routed through the single RIG 1 camera owner."""

    guarded = _camera_trigger_conflict(1)
    if guarded is not None:
        return guarded

    try:
        runtime = get_camera_worker_runtime(log_fn=log.info)
        runtime.reconcile(load_rig_configuration())
        worker = runtime.get_for_rig(1)
        if worker is None:
            return jsonify({
                "error": "camera is not configured for rig 1",
                "code": "DEVICE_NOT_CONFIGURED",
                "rig_id": 1,
                "device_type": "camera",
            }), 409
        result = worker.probe_info()
    except BusyDeviceError as exc:
        return jsonify({
            "error": str(exc),
            "code": "CAMERA_BUSY",
            "rig_id": 1,
        }), 409
    except Exception as exc:
        _append_log(
            f"❌ Camera not detected through RIG 1 owner: {exc}",
            "error",
            "system",
        )
        return jsonify({
            "error": "camera unavailable",
            "code": "CAMERA_UNAVAILABLE",
            "rig_id": 1,
        }), 404

    model = result.get("model")
    battery = result.get("battery")
    brand = _brand_from_model(model)
    info = {
        "brand": brand or "Unknown",
        "model": model or "Unknown",
        "battery": battery,
    }
    _state_store.update_section(
        "camera",
        {
            "connected": False,
            "brand": brand,
            "model": model,
            "battery": battery,
        },
        persist=True,
    )
    _append_log(
        f"📷 Camera detected through RIG 1 owner: {brand or '?'} {model or '?'}"
        + (f" — Battery {battery}" if battery else ""),
        "success",
        "system",
    )
    return jsonify(info)


@app.route("/api/rigs/<int:rig_id>/camera/probe", methods=["POST"])
def api_rig_camera_probe(rig_id):
    """Probe the camera worker belonging to one enabled rig."""
    guarded = _camera_trigger_conflict(rig_id)
    if guarded is not None:
        return guarded
    try:
        rig = get_rig_manager().get_rig(rig_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    try:
        runtime = get_camera_worker_runtime(log_fn=log.info)
        runtime.reconcile(load_rig_configuration())
        worker = runtime.get_for_rig(rig_id)
        if worker is None:
            raise RuntimeError("camera worker is unavailable")
        info = worker.probe_info()
    except Exception as exc:
        log.warning("Camera probe unavailable for rig %s: %s", rig_id, exc)
        return jsonify({
            "error": "camera unavailable",
            "code": "CAMERA_UNAVAILABLE",
            "rig_id": rig_id,
        }), 404

    model = info.get("model")
    return jsonify({
        "brand": _brand_from_model(model),
        "model": model,
        "battery": info.get("battery"),
    })


@app.route("/api/rigs/<int:rig_id>/camera/read_info", methods=["POST"])
def api_rig_camera_read_info(rig_id):
    """Read and cache camera information for one enabled rig."""
    guarded = _camera_trigger_conflict(rig_id)
    if guarded is not None:
        return guarded
    try:
        rig = get_rig_manager().get_rig(rig_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    camera_identity = rig.devices.get("camera", {})
    trace_identity = {
        field: camera_identity[field]
        for field in ("serial", "fallback_physical_path")
        if isinstance(camera_identity, dict) and camera_identity.get(field)
    }

    runtime = get_camera_worker_runtime(log_fn=log.info)
    runtime.reconcile(load_rig_configuration())
    worker = runtime.get_for_rig(rig_id)
    if worker is None:
        return jsonify({
            "error": f"camera is not configured for rig {rig_id}",
            "code": "DEVICE_NOT_CONFIGURED",
            "rig_id": rig_id,
            "device_type": "camera",
        }), 409

    start_utc = datetime.now(timezone.utc)
    try:
        from backend.sony_worker_binding import is_sony_sdk
        result = worker.probe_info() if is_sony_sdk(camera_identity) else worker.read_info()
    except BusyDeviceError as exc:
        end_utc = datetime.now(timezone.utc)
        get_default_log().append({
            "kind": "camera.read_info",
            "rig_id": rig_id,
            **trace_identity,
            "start_utc": start_utc.isoformat(),
            "end_utc": end_utc.isoformat(),
            "duration_ms": (end_utc - start_utc).total_seconds() * 1000.0,
            "status": "error",
            "error": str(exc),
            "code": "CAMERA_BUSY",
        })
        return jsonify({
            "error": str(exc),
            "code": "CAMERA_BUSY",
            "rig_id": rig_id,
        }), 409
    except Exception as exc:
        end_utc = datetime.now(timezone.utc)
        get_default_log().append({
            "kind": "camera.read_info",
            "rig_id": rig_id,
            **trace_identity,
            "start_utc": start_utc.isoformat(),
            "end_utc": end_utc.isoformat(),
            "duration_ms": (end_utc - start_utc).total_seconds() * 1000.0,
            "status": "error",
            "error": str(exc),
        })
        log.warning("Camera information unavailable for rig %s: %s", rig_id, exc)
        return jsonify({
            "error": str(exc),
            "code": "CAMERA_UNAVAILABLE",
            "rig_id": rig_id,
        }), 503

    if is_sony_sdk(camera_identity):
        from backend.sony_camera_maintenance import decorate_info
        config = load_rig_configuration()
        configured = next((r for r in config.get("rigs", []) if r.get("rig_id") == rig_id), {})
        from backend.sony_worker_binding import sony_binding_mac
        configured_camera = (configured.get("devices") or {}).get("camera")
        if is_sony_sdk(configured_camera) and sony_binding_mac(configured_camera) == sony_binding_mac(camera_identity):
            result = decorate_info(result, configured)

    end_utc = datetime.now(timezone.utc)
    trace_payload = {
        "rig_id": rig_id,
        **trace_identity,
        "start_utc": start_utc.isoformat(),
        "end_utc": end_utc.isoformat(),
        "duration_ms": (end_utc - start_utc).total_seconds() * 1000.0,
        "status": "success",
    }
    if isinstance(result, dict):
        for field in ("model", "battery"):
            if result.get(field) is not None:
                trace_payload[field] = result[field]
    trace_payload["kind"] = "camera.read_info"
    get_default_log().append(trace_payload)

    _state_store.update_section(
        "camera_info",
        {
            str(rig_id): {
                "last_read": (result.get("observed_at_utc") or (None if is_sony_sdk(camera_identity) else end_utc.isoformat())) if isinstance(result, dict) else None,
                "data": result,
            }
        },
        persist=False,
    )
    from backend.camera_info_contract import with_camera_display
    return jsonify(with_camera_display(result, camera_identity))


def _sony_rig_test_photo(rig_id, camera_identity, speed):
    """HTTP adapter: admission and capture stay in the camera runtime."""
    from backend.runtime_interlock import TriggerActiveError, trigger_idle_section
    from backend.sony_registry_operations import valid_browser_origin
    from backend.sony_worker_binding import sony_binding_mac
    from backend.runtime_rpc import RuntimeOutcomeUnknownError, RuntimeRemoteError
    from backend.system_maintenance import JOB as SYSTEM_JOB, maintenance_helper_running
    if not valid_browser_origin(request.headers.get('Origin'), request.host_url,
                                remote_addr=request.remote_addr,
                                forwarded_proto=request.headers.get('X-Forwarded-Proto'),
                                fetch_site=request.headers.get('Sec-Fetch-Site')):
        return jsonify(error="Cross-origin request rejected"), 403
    try:
        mac = sony_binding_mac(camera_identity)
        with trigger_idle_section(_trigger_active_or_starting):
            if (_sony_usb_characterization_job.running or _sony_usb_validation_job.running
                    or SYSTEM_JOB.snapshot().get("running") or maintenance_helper_running()):
                return jsonify(error="Camera or system maintenance is running", code="CAMERA_BUSY"), 409
            runtime = get_camera_worker_runtime(log_fn=log.info)
            runtime.reconcile(load_rig_configuration())
            operation = lambda: runtime.sony_test_photo(rig_id, mac, speed, trigger_busy=_trigger_active_or_starting)
            if runtime_client_enabled():
                result = operation()
            else:
                result = _trigger_service.run_camera_diagnostic(operation)
        return jsonify(status="ok", rig_id=rig_id, speed=speed, frames=result.frames,
                       planned=result.planned, detail=result.detail)
    except RuntimeOutcomeUnknownError:
        return jsonify(error="Capture outcome unknown; do not retry automatically",
                       code="RPC_OUTCOME_UNKNOWN"), 503
    except (TriggerActiveError, BusyDeviceError):
        return jsonify(error="Camera or trigger is busy", code="CAMERA_BUSY"), 409
    except RuntimeRemoteError as exc:
        code = exc.code or "CAMERA_UNAVAILABLE"
        if code not in {"CAMERA_NOT_READY", "CAMERA_IDENTITY_MISMATCH", "SUPERVISOR_BUSY",
                        "CAPTURE_NOT_CONFIRMED", "BRIDGE_OUTCOME_UNKNOWN", "EXPIRED", "STALE_PREPARATION"}:
            code = "CAMERA_UNAVAILABLE"
        return jsonify(error=code, code=code), 409
    except (RuntimeError, ValueError, OSError):
        return jsonify(error="Camera diagnostic failed or outcome unknown; check the camera",
                       code="CAMERA_UNAVAILABLE"), 409


@app.route("/api/rigs/<int:rig_id>/camera/test_photo", methods=["POST"])
def api_rig_camera_test_photo(rig_id):
    """Capture one diagnostic photo with the camera for an enabled rig."""
    guarded = _camera_trigger_conflict(rig_id)
    if guarded is not None:
        return guarded
    payload = request.get_json(silent=True)
    speed = payload.get("speed") if isinstance(payload, dict) else None
    if not isinstance(speed, str) or not speed.strip():
        return jsonify({
            "error": "speed must be a non-empty string",
            "code": "INVALID_TEST_PHOTO_SPEED",
        }), 400
    try:
        _normalized_speed_plan([speed])
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return jsonify({
            "error": "speed is not a valid camera exposure speed",
            "code": "INVALID_TEST_PHOTO_SPEED",
        }), 400

    try:
        rig = get_rig_manager().get_rig(rig_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    camera_identity = rig.devices.get("camera", {})
    from backend.sony_worker_binding import is_sony_sdk
    if is_sony_sdk(camera_identity):
        return _sony_rig_test_photo(rig_id, camera_identity, speed)
    trace_identity = {
        field: camera_identity[field]
        for field in ("serial", "fallback_physical_path")
        if isinstance(camera_identity, dict) and camera_identity.get(field)
    }

    runtime = get_camera_worker_runtime(log_fn=log.info)
    runtime.reconcile(load_rig_configuration())
    worker = runtime.get_for_rig(rig_id)
    if worker is None:
        return jsonify({
            "error": f"camera is not configured for rig {rig_id}",
            "code": "DEVICE_NOT_CONFIGURED",
            "rig_id": rig_id,
            "device_type": "camera",
        }), 409

    # Read storage before the shutter command as well as after success.
    # This is what makes a full card diagnosable even when the test photo itself
    # cannot be written.
    storage_info = None
    try:
        info_before_photo = worker.read_info()
        if isinstance(info_before_photo, dict):
            candidate = info_before_photo.get("storage_info")
            if isinstance(candidate, dict):
                storage_info = candidate
    except Exception as exc:
        log.info(
            "Camera storage preflight unavailable before test photo for rig %s: %s",
            rig_id,
            exc,
        )

    start_utc = datetime.now(timezone.utc)
    started_at = start_utc.isoformat()
    t0 = time.monotonic()
    try:
        result = worker.test_photo_fast(speed)
    except BusyDeviceError as exc:
        end_utc = datetime.now(timezone.utc)
        get_default_log().append({
            "kind": "camera.test_photo",
            "rig_id": rig_id,
            **trace_identity,
            "start_utc": start_utc.isoformat(),
            "end_utc": end_utc.isoformat(),
            "duration_ms": (end_utc - start_utc).total_seconds() * 1000.0,
            "status": "error",
            "error": str(exc),
            "code": "CAMERA_BUSY",
        })
        payload = {
            "error": str(exc),
            "code": "CAMERA_BUSY",
            "rig_id": rig_id,
        }
        if storage_info is not None:
            payload["storage_info"] = storage_info
        return jsonify(payload), 409
    except Exception as exc:
        end_utc = datetime.now(timezone.utc)
        get_default_log().append({
            "kind": "camera.test_photo",
            "rig_id": rig_id,
            **trace_identity,
            "start_utc": start_utc.isoformat(),
            "end_utc": end_utc.isoformat(),
            "duration_ms": (end_utc - start_utc).total_seconds() * 1000.0,
            "status": "error",
            "error": str(exc),
            "code": "CAMERA_UNAVAILABLE",
        })
        log.warning("Camera test photo unavailable for rig %s: %s", rig_id, exc)
        payload = {
            "error": "camera unavailable",
            "code": "CAMERA_UNAVAILABLE",
            "rig_id": rig_id,
        }
        if storage_info is not None:
            payload["storage_info"] = storage_info
        return jsonify(payload), 404
    t1 = time.monotonic()

    # Storage is diagnostic metadata, not part of the photo success contract.
    # Refresh it after a successful test so a full/nearly-full card is visible
    # immediately without turning an optional storage query into a photo error.
    observed_at_utc = None
    try:
        info_after_photo = worker.read_info()
        if isinstance(info_after_photo, dict):
            observed_at_utc = info_after_photo.get("observed_at_utc")
            candidate = info_after_photo.get("storage_info")
            if isinstance(candidate, dict):
                storage_info = candidate
    except Exception as exc:
        log.info(
            "Camera storage refresh unavailable after test photo for rig %s: %s",
            rig_id,
            exc,
        )

    end_utc = datetime.now(timezone.utc)
    trace_payload = {
        "rig_id": rig_id,
        **trace_identity,
        "start_utc": start_utc.isoformat(),
        "end_utc": end_utc.isoformat(),
        "duration_ms": (end_utc - start_utc).total_seconds() * 1000.0,
        "status": "success",
    }
    for field in ("frames", "planned", "detail"):
        if hasattr(result, field):
            trace_payload[field] = getattr(result, field)
    trace_payload["kind"] = "camera.test_photo"
    get_default_log().append(trace_payload)

    response = {
        "status": "ok",
        "rig_id": rig_id,
        "speed": str(speed),
        "started_at": started_at,
        "duration_s": round(t1 - t0, 6),
    }
    for field in ("frames", "planned", "detail"):
        if hasattr(result, field):
            response[field] = getattr(result, field)
    if storage_info is not None:
        response["storage_info"] = storage_info
    if observed_at_utc is not None:
        response["observed_at_utc"] = observed_at_utc
    return jsonify(response)


def _sony_camera_maintenance(rig_id, camera_identity, action):
    from backend.sony_registry_operations import valid_browser_origin
    from backend.sony_worker_binding import sony_binding_mac
    from backend.runtime_interlock import TriggerActiveError, trigger_idle_section
    from backend.runtime_rpc import RuntimeOutcomeUnknownError, RuntimeRemoteError
    from backend.sony_sdk_client import SonyBridgeError
    from backend.system_maintenance import JOB as SYSTEM_JOB, maintenance_helper_running
    if not valid_browser_origin(request.headers.get('Origin'), request.host_url,
                                remote_addr=request.remote_addr,
                                forwarded_proto=request.headers.get('X-Forwarded-Proto'),
                                fetch_site=request.headers.get('Sec-Fetch-Site')):
        return jsonify(error="Cross-origin request rejected"), 403
    try:
        with trigger_idle_section(_trigger_active_or_starting):
            if (_sony_usb_characterization_job.running or _sony_usb_validation_job.running
                    or SYSTEM_JOB.snapshot().get("running") or maintenance_helper_running()):
                return jsonify(error="Camera or system maintenance is running", code="CAMERA_BUSY"), 409
            runtime = get_camera_worker_runtime(log_fn=log.info)
            # Runtime owns admission and the authoritative GPS/focus policy.
            from backend.sony_worker_binding import is_sony_sdk
            operation = lambda: runtime.sony_maintenance(
                rig_id, sony_binding_mac(camera_identity), action,
                gps=lambda: _state_store.snapshot("gps") or {},
                config_loader=load_rig_configuration, trigger_busy=_trigger_active_or_starting)
            if not is_sony_sdk(camera_identity):
                operation = lambda: runtime.usb_maintenance(
                    rig_id, camera_identity, config_loader=load_rig_configuration,
                    trigger_busy=_trigger_active_or_starting)
            result = operation() if runtime_client_enabled() else _trigger_service.run_camera_diagnostic(operation)
        from backend.camera_info_contract import with_camera_display
        if isinstance(result, dict) and isinstance(result.get("camera_info"), dict):
            result = {**result, "camera_info": with_camera_display(result["camera_info"], camera_identity)}
        return jsonify(result)
    except RuntimeOutcomeUnknownError:
        return jsonify(error="Outcome unknown; read the camera before retrying", code="RPC_OUTCOME_UNKNOWN"), 503
    except (TriggerActiveError, BusyDeviceError):
        return jsonify(error="Camera or trigger is busy", code="CAMERA_BUSY"), 409
    except (RuntimeRemoteError, SonyBridgeError) as exc:
        if getattr(exc, 'error_type', None) in {'TriggerActiveError', 'BusyDeviceError'}:
            return jsonify(error="Camera or trigger is busy", code="CAMERA_BUSY"), 409
        code = getattr(exc, 'code', None) or 'CAMERA_UNAVAILABLE'
        if code.startswith('INITIALIZATION_FAILED_'):
            prop = code.removeprefix('INITIALIZATION_FAILED_')
            return jsonify(error=f"Check {prop} on the camera; set it manually if not writable", code=code), 409
        if code not in {'GPS_SYNC_REQUIRED', 'GPS_TIMEZONE_UNAVAILABLE', 'CAMERA_NOT_READY',
                        'CAMERA_IDENTITY_MISMATCH', 'SUPERVISOR_BUSY', 'STALE_PREPARATION',
                        'CAMERA_CLOCK_READBACK_MISMATCH', 'CAMERA_TIME_SYNC_UNSUPPORTED', 'SDK_OPERATION_FAILED', 'BRIDGE_OUTCOME_UNKNOWN',
                        'AUTOFOCUS_LENS_UNAVAILABLE', 'LENS_STATUS_UNAVAILABLE'}:
            code = 'CAMERA_UNAVAILABLE'
        return jsonify(error=code, code=code), 409
    except (RuntimeError, ValueError, OSError):
        return jsonify(error="Camera maintenance failed; read camera information before retrying", code="CAMERA_UNAVAILABLE"), 409


@app.route("/api/rigs/<int:rig_id>/camera/apply_eclipse_settings", methods=["POST"])
def api_rig_camera_apply_eclipse_settings(rig_id):
    from backend.sony_worker_binding import is_sony_sdk
    try:
        rig = get_rig_manager().get_rig(rig_id)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    if not rig.devices.get("camera") or rig.devices["camera"].get("backend") in (None, "none", "external"):
        return jsonify(error="Configured camera required"), 409
    return _sony_camera_maintenance(rig_id, rig.devices["camera"], "apply")


@app.route("/api/rigs/<int:rig_id>/camera/sync_time", methods=["POST"])
def api_rig_camera_sync_time(rig_id):
    """Synchronize the camera worker belonging to one enabled rig."""
    try:
        rig = get_rig_manager().get_rig(rig_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    guarded = _camera_trigger_conflict(rig_id)
    if guarded is not None:
        return guarded

    from backend.sony_worker_binding import is_sony_sdk
    if is_sony_sdk(rig.devices.get("camera")):
        return _sony_camera_maintenance(rig_id, rig.devices["camera"], "sync")

    gps_state = _state_store.snapshot("gps") or {}
    utc_offset_minutes = gps_state.get("utc_offset_minutes")
    if utc_offset_minutes is None:
        return jsonify({
            "error": "GPS synchronization is required before camera synchronization."
        }), 409

    attempted = datetime.now(timezone.utc)
    reference = SimpleNamespace(
        datetime_utc=attempted,
        datetime_local=attempted + timedelta(minutes=utc_offset_minutes),
        timezone_name=gps_state.get("timezone_name"),
        utc_offset_minutes=utc_offset_minutes,
        gps_synced=(gps_state.get("synced") is True and not gps_state.get("gps_sync_running")),
    )

    try:
        runtime = get_camera_worker_runtime(log_fn=log.info)
        runtime.reconcile(load_rig_configuration())
        worker = runtime.get_for_rig(rig_id)
        if worker is None:
            raise RuntimeError("camera worker is unavailable")
        result = worker.sync_datetime(reference)
    except Exception as exc:
        log.warning("Camera time sync unavailable for rig %s: %s", rig_id, exc)
        return jsonify({
            "error": "camera unavailable",
            "code": "CAMERA_UNAVAILABLE",
            "rig_id": rig_id,
        }), 404

    return jsonify(result)

@app.route("/api/camera/sync_time", methods=["POST"])
def api_camera_sync_time():
    """Compatibility endpoint: synchronize RIG 1 through its USB owner.

    The legacy implementation instantiated a standalone CameraService while
    the persistent RIG worker could already own the same USB device.  All
    camera I/O must instead pass through that single serialized worker.
    """
    guarded = _camera_trigger_conflict(1)
    if guarded is not None:
        return guarded

    if not _camera_sync_lock.acquire(blocking=False):
        return jsonify({"error": "Camera synchronization is already in progress."}), 409

    try:
        gps_state = _state_store.snapshot("gps") or {}
        utc_offset_minutes = gps_state.get("utc_offset_minutes")
        if utc_offset_minutes is None:
            return jsonify({
                "error": "GPS synchronization is required before camera synchronization."
            }), 409

        attempted = datetime.now(timezone.utc)
        reference = SimpleNamespace(
            datetime_utc=attempted,
            datetime_local=attempted + timedelta(minutes=utc_offset_minutes),
            timezone_name=gps_state.get("timezone_name"),
            utc_offset_minutes=utc_offset_minutes,
            gps_synced=(gps_state.get("synced") is True and not gps_state.get("gps_sync_running")),
        )
        try:
            runtime = get_camera_worker_runtime(log_fn=log.info)
            runtime.reconcile(load_rig_configuration())
            worker = runtime.get_for_rig(1)
            if worker is None:
                raise RuntimeError("camera worker is unavailable")
            result = worker.sync_datetime(reference)
        except Exception as exc:
            log.warning(
                "Camera time sync unavailable for rig 1: %s",
                exc,
            )
            return jsonify({
                "error": "camera unavailable",
                "code": "CAMERA_UNAVAILABLE",
                "rig_id": 1,
            }), 404

        persisted_result = dict(result)
        persisted_result.update({
            "attempted_at": attempted.isoformat(),
            "completed_at": datetime.now(timezone.utc).isoformat(),
        })
        _state_store.update_section(
            "camera", {"time_sync": persisted_result}, persist=True
        )
        return jsonify(result)
    finally:
        _camera_sync_lock.release()

@app.route("/api/eclipse/supported")
def api_eclipse_supported():
    """Liste des dates d'éclipse présentes dans le registre canonique."""
    return jsonify({"dates": eclipse_loader.list_supported_eclipses()})


@app.route("/api/eclipse/calculate", methods=["POST"])
def api_eclipse_calculate():
    global _calc_proc

    data    = request.json or {}
    lat     = data.get("lat")
    lon     = data.get("lon")
    alt     = data.get("alt", 0)
    eclipse = data.get("eclipse", "auto")

    if lat is None or lon is None:
        return jsonify({"error": "lat and lon are required"}), 400

    if eclipse == "auto" or not eclipse:
        try:
            today = datetime.now(timezone.utc).date()
            supported = eclipse_loader.list_supported_eclipses()
            eclipse_dates = sorted(
                datetime.strptime(date_iso, "%Y-%m-%d").date()
                for date_iso in supported
            )
            future = [date_value for date_value in eclipse_dates if date_value >= today]
            eclipse_date = (future[0] if future else eclipse_dates[-1]).isoformat()
        except (IndexError, TypeError, ValueError) as e:
            _append_log(
                f"Python calculator: automatic selection failed: {e}",
                "error", "calculator"
            )
            return jsonify({"error": "No supported eclipse date"}), 500
    else:
        eclipse_date = eclipse

    tz_used = calculate_timezone_from_coords(lat, lon, eclipse_date=eclipse_date)
    sign = '+' if tz_used >= 0 else ''
    val = int(tz_used) if tz_used == int(tz_used) else tz_used
    tz_str_dst = f"UTC{sign}{val}"
    _append_log(
        f"Automatic eclipse timezone: {tz_str_dst} "
        f"(eclipse date: {eclipse_date})",
        "info", "calculator"
    )

    # Claim the calculator slot in the request thread, before the worker
    # thread exists.  _calc_proc is assigned only after Popen(), so checking
    # that variable alone leaves a double-click/two-client race window.
    if not _calc_lock.acquire(blocking=False):
        return jsonify({"error": "Calculation is already in progress."}), 409
    if _calc_proc and _calc_proc.poll() is None:
        _calc_lock.release()
        return jsonify({"error": "Calculation is already in progress."}), 409

    def _run():
        global _calc_proc

        try:
            _append_log(
                f"▶ Python calculator: lat={lat} lon={lon} alt={alt} "
                f"tz=+{tz_used} date={eclipse_date} (automatic timezone)",
                "info",
                "calculator",
            )

            with _state_lock:
                _state["calc_running"] = True

            # Émettre la timezone calculée au client avant le calcul
            socketio.emit("state_update", {"timezone_override": tz_str_dst})

            cmd = [
                sys.executable,
                str(CALC_SCRIPT),
                "--lat",
                str(lat),
                "--lon",
                str(lon),
                "--alt",
                str(alt),
                "--tz",
                str(tz_used),
                "--date",
                eclipse_date,
                "--output",
                str(JSON_FILE),
                "--parent-pid",
                str(os.getpid()),
            ]

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                cwd=str(TRIGGER_DIR),
            )
            _calc_proc = proc

            if proc.stdout is None:
                raise RuntimeError("calculator stdout pipe is unavailable")

            for line in proc.stdout:
                line = line.rstrip()
                if not line:
                    continue
                level = _ansi_to_level(line)
                line = _clean(line)
                if line:
                    _append_log(line, level, "calculator")

            proc.wait()
            rc = proc.returncode

            if rc == 0 and JSON_FILE.exists():
                result = _load_eclipse_json()
                with _state_lock:
                    _state["eclipse"] = result
                _save_state()

                payload = {
                    "status": "success",
                    "data": result,
                    "timezone_override": tz_str_dst,
                }
                socketio.emit("eclipse_calculated", payload)
                _append_log(
                    "✅ Calculation completed — todayeclipse.json generated.",
                    "success",
                    "calculator",
                )
            else:
                socketio.emit(
                    "eclipse_calculated",
                    {"status": "error", "data": None},
                )
                _append_log(
                    f"❌ Calculation failed (code {rc}).",
                    "error",
                    "calculator",
                )

        except Exception:
            app.logger.exception("Python eclipse calculation failed")
            socketio.emit(
                "eclipse_calculated",
                {"status": "error", "data": None},
            )
            _append_log(
                "❌ Python calculator failed unexpectedly.",
                "error",
                "calculator",
            )

        finally:
            with _state_lock:
                _state["calc_running"] = False
            _calc_proc = None
            _calc_lock.release()

    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        _calc_lock.release()
        raise
    return jsonify({"status": "started"})


@app.route("/api/system/erase-persistent-data-and-reboot", methods=["POST"])
def api_system_erase_persistent_data_and_reboot():
    payload = request.get_json(silent=True) or {}

    if payload.get("confirmation") != "RESET ECLIPSE DATA & REBOOT":
        return jsonify({
            "error": "Explicit confirmation is required.",
            "code": "CONFIRMATION_REQUIRED",
        }), 400

    # The portal performs admission only.  The destructive phase runs in the
    # installed root helper, which acquires the persistent maintenance flock
    # before erasing shared var data and then reboots.  A Gunicorn worker crash
    # therefore cannot strand the machine between erase and reboot.
    from backend.runtime_interlock import (
        TriggerActiveError,
        start_maintenance_if_trigger_idle,
    )
    from backend.system_maintenance import JOB, RELEASE_HELPER

    def admit_cleanup():
        if (_sony_usb_characterization_job.running or _sony_usb_validation_job.running
                or _calc_lock.locked()):
            raise RuntimeError("Camera characterization, validation or calculation is running.")
        if runtime_client_enabled():
            from backend.camera_characterization_routes import remote_sony_characterization_status
            if remote_sony_characterization_status()["running"]:
                raise RuntimeError("Sony characterization is running.")
        return JOB.start("reset-eclipse-reboot",
                         ["sudo", "-n", RELEASE_HELPER, "reset-eclipse-reboot"])

    try:
        start_maintenance_if_trigger_idle(_trigger_active_or_starting, admit_cleanup)
    except TriggerActiveError:
        return jsonify({
            "error": "Eclipse data cannot be cleared while a trigger is active or starting.",
            "code": "TRIGGER_RUNNING",
        }), 409
    except RuntimeError as exc:
        return jsonify({
            "error": str(exc),
            "code": "SYSTEM_MAINTENANCE_RUNNING",
        }), 409

    return jsonify({
        "status": "rebooting",
        "message": "Eclipse data cleanup and reboot scheduled.",
    })


@app.route("/api/eclipse/current")
def api_eclipse_current():
    # Priorité à l'éclipse restaurée depuis l'état persistant.
    with _state_lock:
        mem = _state.get("eclipse", "unset")
    if mem is None:
        return jsonify({"error": "No calculation available"}), 404
    # Priorité : état mémoire → fichier todayeclipse.json
    if mem and mem != "unset":
        return jsonify(mem)
    data = _load_eclipse_json()
    if data:
        return jsonify(data)
    return jsonify({"error": "No calculation available"}), 404

@app.route("/api/eclipse/override", methods=["POST"])
def api_eclipse_override():
    """
    Met à jour todayeclipse.json avec les valeurs saisies dans l'UI.
    Seuls les champs fournis sont mis à jour (merge partiel).
    """
    updates = request.json or {}
    if not updates:
        return jsonify({"error": "No data"}), 400

    # Charger le fichier existant
    data = _load_eclipse_json()
    if not data:
        with _state_lock:
            data = _state.get("eclipse") or {}

    # Appliquer les mises à jour (merge profond pour les sous-objets)
    for key, val in updates.items():
        if isinstance(val, dict) and key in data and isinstance(data[key], dict):
            data[key].update(val)
        else:
            data[key] = val

    # Synchroniser les clés plates lues par eclipse_trigger.py
    # depuis les sous-objets mis à jour par l'UI
    if "phase1a" in data:
        p1a = data["phase1a"]
        if "interval_s"   in p1a: data["interval_partial"]         = int(p1a["interval_s"])
        if "speed_denom"  in p1a: data["shutterspeed_partial"]      = f"1/{p1a['speed_denom']}"
    if "diamond_ring" in data:
        dr = data["diamond_ring"]
        if "interval_s"   in dr:  data["interval_diamond_ring"]     = int(dr["interval_s"])
        if "duration_s"   in dr:  data["duree_diamond_ring"]        = int(dr["duration_s"])
        if "speed_denom"  in dr:  data["shutterspeed_diamondring"]  = f"1/{dr['speed_denom']}"
    if "phase3b" in data:
        p3b = data["phase3b"]
        if "interval_s"   in p3b: data["interval_partial"]         = int(p3b["interval_s"])
        if "speed_denom"  in p3b: data["shutterspeed_partial"]     = f"1/{p3b['speed_denom']}"

    # Sauvegarder
    try:
        JSON_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(JSON_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
        with _state_lock:
            _state["eclipse"] = data
        _save_state()
        _append_log(f"⚙ Parameters updated manually.", "info", "override")
        socketio.emit("eclipse_calculated", {"status": "success", "data": data})
        meta = {
            key: data[key]
            for key in ("_date", "_date_utc", "title", "_type")
            if key in data
        }
        phases_local = {
            phase: data[f"{phase}_local"]
            for phase in ("C1", "C2", "TMAX", "C3", "C4")
            if f"{phase}_local" in data
        }
        if phases_local:
            meta["phases_local"] = phases_local
        circumstances = _state_store.update_section(
            "circumstances",
            {"loaded": True, "active_file": JSON_FILE.name, "meta": meta},
            persist=True,
        )
        socketio.emit("status_update", _status_update_payload({
            "circumstances": circumstances,
        }))
        return jsonify({"status": "ok", "circumstances": circumstances})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ── Routes configs JSON ──────────────────────────────────────────────────────
# Mutable configurations generated by the UI/runtime.
# Product configuration files live under PRODUCT_CONFIGS_DIR and are read-only.
CONFIGS_DIR = GENERATED_DIR
CONFIGS_DIR.mkdir(parents=True, exist_ok=True)

def _unique_config_files(*patterns):
    """Retourne, par nom, les JSON trouvés par les motifs indiqués."""
    files = {}
    for pattern in patterns:
        for path in CONFIGS_DIR.glob(pattern):
            if path.is_file():
                files.setdefault(path.name, path)
    return [files[name] for name in sorted(files)]

def _is_circumstances_config(path):
    """Écarte les fichiers réservés à la capture, au debug ou aux modèles."""
    name = path.name.lower()
    stem = path.stem.lower()
    return (not name.startswith("camera_")
            and "debug" not in name
            and not stem.startswith("template")
            and not stem.startswith("_"))

def _resolve_config_file(filename, subdirectory):
    """Résout une config dans les emplacements indiqués puis à la racine."""
    root_path = CONFIGS_DIR / filename
    if isinstance(subdirectory, str):
        if root_path.is_file():
            return root_path
        subdirectories = (subdirectory,)
    else:
        subdirectories = subdirectory
    for directory in subdirectories:
        subdirectory_path = CONFIGS_DIR / directory / filename
        if subdirectory_path.is_file():
            return subdirectory_path
    return root_path

@app.route("/api/configs/list", methods=["GET"])
def api_configs_list():
    """Retourne la liste des fichiers .json dans le dossier configs/."""
    try:
        files = sorted([f.name for f in CONFIGS_DIR.glob("*.json")])
        return jsonify({"files": files})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/configs/list_eclipse", methods=["GET"])
def api_configs_list_eclipse():
    """Retourne uniquement les fichiers de circonstances éclipse."""
    try:
        active_file = _state_store.snapshot("circumstances").get("active_file")
        circumstances_root = (CONFIGS_DIR / "circumstances").resolve()
        files_by_name = {}

        def add_file(path, source_dir, allowed_root):
            if path.name.startswith(("debug_operator_", "dryrun_operator_", "debug_rig_", "debug_sony_", "trigger_runtime_rig_")):
                return
            try:
                resolved = path.resolve()
                if (resolved.parent != allowed_root
                        or resolved.suffix.lower() != ".json"):
                    return
                with open(resolved, encoding="utf-8") as f:
                    json.load(f)
            except (OSError, ValueError, TypeError):
                return
            files_by_name.setdefault(path.name, {
                "name": path.name,
                "dir": source_dir,
                "active": path.name == active_file,
            })

        if JSON_FILE.is_file():
            add_file(
                JSON_FILE,
                "trigger",
                JSON_FILE.parent.resolve(),
            )

        for path in _unique_config_files("circumstances/*.json"):
            if not _is_circumstances_config(path):
                continue
            add_file(path, "circumstances", circumstances_root)

        return jsonify({"files": [files_by_name[name]
                                  for name in sorted(files_by_name)]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/configs/circumstances/clean", methods=["POST"])
def api_configs_circumstances_clean():
    """Supprime les fichiers JSON de premier niveau des circonstances."""
    base_dir = CONFIGS_DIR / "circumstances"
    deleted = 0
    errors = []

    if not base_dir.exists():
        return jsonify({"status": "ok", "deleted": deleted, "errors": errors})

    for entry in base_dir.iterdir():
        if (entry.is_symlink()
                or not entry.is_file()
                or entry.suffix.lower() != ".json"):
            continue
        try:
            entry.unlink()
            deleted += 1
        except OSError as err:
            errors.append({"file": entry.name, "error": str(err)})

    return jsonify({"status": "ok", "deleted": deleted, "errors": errors})


@app.route("/api/configs/list_photo", methods=["GET"])
def api_configs_list_photo():
    """List generated Photo Setup files plus the bundled default."""
    try:
        base_dir = CONFIGS_DIR / "photo_cfg"
        files = {
            path.name
            for path in base_dir.glob("*.json")
            if path.is_file()
        }

        bundled_default = (
            PRODUCT_CONFIGS_DIR
            / "photo_cfg"
            / "photo_default.json"
        )
        if bundled_default.is_file():
            files.add(bundled_default.name)

        return jsonify({"files": sorted(files)})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/configs/load_photo/<filename>", methods=["GET"])
def api_configs_load_photo(filename):
    """Load one Photo Setup configuration."""
    try:
        filename = Path(filename).name
        path = CONFIGS_DIR / "photo_cfg" / filename

        if (
            not path.is_file()
            and filename == "photo_default.json"
        ):
            path = (
                PRODUCT_CONFIGS_DIR
                / "photo_cfg"
                / "photo_default.json"
            )

        if not path.is_file() or path.suffix.lower() != ".json":
            return jsonify({"error": "File not found"}), 404

        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)

        if not isinstance(data, dict):
            return jsonify({"error": "Invalid Photo Setup configuration"}), 400

        config_type = data.get("config_type")
        if config_type not in (None, "photo_setup"):
            return jsonify({"error": "Invalid Photo Setup configuration type"}), 400

        return jsonify(data)

    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/configs/save_photo", methods=["POST"])
def api_configs_save_photo():
    """Save one Photo Setup configuration into photo_cfg/."""
    body = request.get_json(silent=True) or {}
    requested = str(body.get("filename", "")).strip()
    data = body.get("data")

    if not requested:
        return jsonify({"error": "Missing filename"}), 400
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid configuration"}), 400

    data = deepcopy(data)
    data["config_type"] = "photo_setup"

    # Exposure optimization must never leak into Photo Setup files.
    data.pop("exposure_correction", None)
    data.pop("atmospheric_attenuation_enabled", None)
    data.pop("rigs", None)

    shutter_speeds = [
        "8", "4", "2", "1", "1/2", "1/4", "1/8", "1/15", "1/30",
        "1/60", "1/125", "1/250", "1/500", "1/1000", "1/2000",
        "1/4000", "1/8000",
    ]
    shutter_indices = {
        speed: index for index, speed in enumerate(shutter_speeds)
    }

    phases = data.get("phases")
    if not isinstance(phases, dict):
        return jsonify({"error": "Invalid or missing phases"}), 400

    sequence_margin = data.get("sequence_margin_min")
    if (
        isinstance(sequence_margin, bool)
        or not isinstance(sequence_margin, (int, float))
        or sequence_margin < 0
    ):
        return jsonify({"error": "Invalid sequence_margin_min"}), 400

    for phase_name in ("partial", "diamond_ring", "totality"):
        phase = phases.get(phase_name)
        if not isinstance(phase, dict):
            return jsonify({
                "error": f"Invalid or missing phase: {phase_name}"
            }), 400

        shutter_min = phase.get("shutter_min")
        shutter_max = phase.get("shutter_max")

        if shutter_min not in shutter_indices or shutter_max not in shutter_indices:
            return jsonify({
                "error": f"Invalid shutter speed: {phase_name}"
            }), 400

        if shutter_indices[shutter_min] > shutter_indices[shutter_max]:
            return jsonify({
                "error": f"Reversed shutter-speed range: {phase_name}"
            }), 400

        if "step_ev" in phase and phase["step_ev"] != 1.0:
            return jsonify({
                "error": f"Invalid step_ev: {phase_name}"
            }), 400

        phase.setdefault("step_ev", 1.0)

    diamond = phases["diamond_ring"]
    overlap = diamond.get("totality_overlap_s")
    if (
        isinstance(overlap, bool)
        or not isinstance(overlap, (int, float))
        or overlap < 2
    ):
        return jsonify({
            "error": "Diamond Ring totality_overlap_s must be at least 2 s"
        }), 400

    filename = requested
    if not filename.endswith(".json"):
        filename += ".json"
    if not filename.startswith("photo_"):
        filename = "photo_" + filename
    filename = Path(filename).name

    try:
        base_dir = CONFIGS_DIR / "photo_cfg"
        base_dir.mkdir(parents=True, exist_ok=True)

        destination = base_dir / filename
        if destination.exists() and body.get("overwrite") is not True:
            return jsonify({
                "error": "File already exists",
                "filename": filename,
            }), 409

        with open(destination, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=4, ensure_ascii=False)

        return jsonify({
            "status": "ok",
            "filename": filename,
            "saved": {"filename": filename, "data": data},
        })

    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/configs/photo_cfg/clean", methods=["POST"])
def api_configs_photo_clean():
    """Delete all Photo Setup JSON files."""
    base_dir = CONFIGS_DIR / "photo_cfg"
    deleted = 0
    errors = []

    if not base_dir.exists():
        return jsonify({
            "status": "ok",
            "deleted": 0,
            "errors": [],
        })

    for entry in base_dir.iterdir():
        if (
            entry.is_symlink()
            or not entry.is_file()
            or entry.suffix.lower() != ".json"
        ):
            continue

        try:
            entry.unlink()
            deleted += 1
        except OSError as exc:
            errors.append({
                "file": entry.name,
                "error": str(exc),
            })

    return jsonify({
        "status": "ok",
        "deleted": deleted,
        "errors": errors,
    })


@app.route("/api/configs/list_exposure_opt", methods=["GET"])
def api_configs_list_exposure_opt():
    """List Exposure Optimization configurations."""
    try:
        base_dir = CONFIGS_DIR / "exposure_opt"
        files = sorted(
            path.name
            for path in base_dir.glob("*.json")
            if path.is_file()
        )
        return jsonify({"files": files})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/configs/load_exposure_opt/<filename>", methods=["GET"])
def api_configs_load_exposure_opt(filename):
    """Load one Exposure Optimization configuration."""
    try:
        filename = Path(filename).name
        path = CONFIGS_DIR / "exposure_opt" / filename

        if not path.exists() or not path.is_file() or path.suffix.lower() != ".json":
            return jsonify({"error": "File not found"}), 404

        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)

        if (
            not isinstance(data, dict)
            or data.get("config_type") != "exposure_optimization"
        ):
            return jsonify({
                "error": "Invalid Exposure Optimization configuration"
            }), 400

        return jsonify(data)

    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/configs/save_exposure_opt", methods=["POST"])
def api_configs_save_exposure_opt():
    """Save one Exposure Optimization configuration."""
    body = request.get_json(silent=True) or {}
    requested = str(body.get("filename", "")).strip()
    data = body.get("data")

    if not requested:
        return jsonify({"error": "Missing filename"}), 400
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid configuration"}), 400

    data = deepcopy(data)
    data["schema_version"] = 1
    data["config_type"] = "exposure_optimization"

    rigs = data.get("rigs")
    if not isinstance(rigs, list) or len(rigs) != 4:
        return jsonify({
            "error": "Exposure Optimization must contain exactly 4 RIGs"
        }), 400

    seen = set()

    try:
        for rig in rigs:
            if not isinstance(rig, dict):
                raise ValueError("Invalid RIG entry")

            rig_id = rig.get("rig_id")
            if (
                not isinstance(rig_id, int)
                or isinstance(rig_id, bool)
                or not 1 <= rig_id <= 4
                or rig_id in seen
            ):
                raise ValueError("Invalid or duplicate rig_id")

            seen.add(rig_id)

            # Optics belongs to the canonical RIG configuration.
            # Accept legacy Exposure Optimization payloads but never
            # persist their optics section.
            rig.pop("optics", None)

            photo = rig.get("photo", {})

            if not isinstance(photo, dict):
                raise ValueError(f"Invalid RIG {rig_id} configuration")

            tolerance = photo.get("motion_tolerance_px")
            if tolerance is not None:
                _validate_positive_number(
                    tolerance,
                    f"rigs[{rig_id}].photo.motion_tolerance_px",
                )

            iso_max = photo.get("iso_max")
            if iso_max is not None:
                _validate_positive_number(
                    iso_max,
                    f"rigs[{rig_id}].photo.iso_max",
                    integer=True,
                )

            for field in (
                "anti_trailing_enabled",
                "iso_compensation_enabled",
            ):
                if field in photo and not isinstance(photo[field], bool):
                    raise ValueError(
                        f"rigs[{rig_id}].photo.{field} must be a boolean"
                    )

        if not isinstance(
            data.get("atmospheric_attenuation_enabled"),
            bool,
        ):
            raise ValueError(
                "atmospheric_attenuation_enabled must be a boolean"
            )

        data.setdefault(
            "atmospheric_attenuation_replace_exposures",
            False,
        )
        if not isinstance(
            data.get(
                "atmospheric_attenuation_replace_exposures"
            ),
            bool,
        ):
            raise ValueError(
                "atmospheric_attenuation_replace_exposures "
                "must be a boolean"
            )

    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    filename = requested
    if not filename.endswith(".json"):
        filename += ".json"
    if not filename.startswith("expo_"):
        filename = "expo_" + filename
    filename = Path(filename).name

    try:
        base_dir = CONFIGS_DIR / "exposure_opt"
        base_dir.mkdir(parents=True, exist_ok=True)

        destination = base_dir / filename

        if destination.exists() and body.get("overwrite") is not True:
            return jsonify({
                "error": "File already exists",
                "filename": filename,
            }), 409

        with open(destination, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=4, ensure_ascii=False)

        return jsonify({
            "status": "ok",
            "filename": filename,
            "saved": {"filename": filename, "data": data},
        })

    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/configs/exposure_opt/clean", methods=["POST"])
def api_configs_exposure_opt_clean():
    """Delete all Exposure Optimization JSON files."""
    base_dir = CONFIGS_DIR / "exposure_opt"
    deleted = 0
    errors = []

    if not base_dir.exists():
        return jsonify({
            "status": "ok",
            "deleted": 0,
            "errors": [],
        })

    for entry in base_dir.iterdir():
        if (
            entry.is_symlink()
            or not entry.is_file()
            or entry.suffix.lower() != ".json"
        ):
            continue

        try:
            entry.unlink()
            deleted += 1
        except OSError as exc:
            errors.append({
                "file": entry.name,
                "error": str(exc),
            })

    return jsonify({
        "status": "ok",
        "deleted": deleted,
        "errors": errors,
    })


@app.route("/api/configs/load_circumstances/<filename>", methods=["GET"])
def api_configs_load_circumstances(filename):
    """Load one circumstances file without changing the active eclipse."""
    try:
        filename = Path(filename).name
        path = _resolve_config_file(filename, "circumstances")

        if (
            not path.exists()
            or not path.is_file()
            or path.suffix.lower() != ".json"
        ):
            return jsonify({"error": "File not found"}), 404

        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)

        if not isinstance(data, dict):
            return jsonify({"error": "Invalid circumstances configuration"}), 400

        required = ("TSTART", "C1", "C4", "TEND")
        missing = [field for field in required if not data.get(field)]

        c2 = data.get("C2")
        c3 = data.get("C3")

        if (c2 is None) != (c3 is None):
            missing.append("C2/C3 pair")

        if missing:
            return jsonify({
                "error": "Invalid circumstances configuration",
                "missing": missing,
            }), 400

        return jsonify(data)

    except Exception as exc:
        return jsonify({"error": str(exc)}), 500













@app.route("/api/configs/list_camera_timing", methods=["GET"])
def api_configs_list_camera_timing():
    """List calibrated camera timing profiles."""
    try:
        base_dir = PRODUCT_CONFIGS_DIR / "camera_timing"
        files = sorted(
            path.name
            for path in base_dir.glob("*.json")
            if path.is_file()
        )
        return jsonify({"files": files})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/configs/list_sequence", methods=["GET"])
def api_configs_list_sequence():
    """List saved Sequencer configurations."""
    try:
        base_dir = CONFIGS_DIR / "sequence"
        files = sorted(
            path.name
            for path in base_dir.glob("*.json")
            if path.is_file()
        )
        return jsonify({"files": files})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/configs/load_sequence/<filename>", methods=["GET"])
def api_configs_load_sequence(filename):
    """Load one Sequencer configuration."""
    try:
        filename = Path(filename).name
        path = CONFIGS_DIR / "sequence" / filename

        if (
            not path.exists()
            or not path.is_file()
            or path.suffix.lower() != ".json"
        ):
            return jsonify({"error": "File not found"}), 404

        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)

        if (
            not isinstance(data, dict)
            or data.get("config_type") != "sequence"
        ):
            return jsonify({
                "error": "Invalid Sequencer configuration"
            }), 400

        return jsonify(data)

    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/configs/save_sequence", methods=["POST"])
def api_configs_save_sequence():
    """Save one Sequencer configuration."""
    body = request.get_json(silent=True) or {}
    requested = str(body.get("filename", "")).strip()
    data = body.get("data")

    if not requested:
        return jsonify({"error": "Missing filename"}), 400

    if not isinstance(data, dict):
        return jsonify({"error": "Invalid configuration"}), 400

    requested_path = Path(requested)

    if (
        requested_path.is_absolute()
        or "/" in requested
        or "\\" in requested
        or ".." in requested_path.parts
    ):
        return jsonify({"error": "Invalid filename"}), 400

    filename = requested
    if not filename.endswith(".json"):
        filename += ".json"

    filename = Path(filename).name

    data = deepcopy(data)
    data["schema_version"] = 1
    data["config_type"] = "sequence"

    required_fields = (
        "circumstances_file",
        "photo_setup_file",
        "exposure_opt_file",
    )

    for field in required_fields:
        value = data.get(field)

        if not isinstance(value, str) or not value.strip():
            return jsonify({
                "error": f"Missing Sequencer input: {field}"
            }), 400

        data[field] = Path(value.strip()).name

    margin_min = data.get("sequence_margin_min", 60)

    if (
        isinstance(margin_min, bool)
        or not isinstance(margin_min, (int, float))
        or margin_min < 0
    ):
        return jsonify({
            "error": "Invalid sequence_margin_min"
        }), 400

    data["sequence_margin_min"] = margin_min

    base_dir = CONFIGS_DIR / "sequence"
    base_dir.mkdir(parents=True, exist_ok=True)

    destination = base_dir / filename

    try:
        if destination.resolve().parent != base_dir.resolve():
            return jsonify({"error": "Invalid filename"}), 400

        if destination.exists() and body.get("overwrite") is not True:
            return jsonify({
                "error": "File already exists",
                "filename": filename,
            }), 409

        with open(destination, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")

        return jsonify({
            "status": "ok",
            "filename": filename,
            "saved": {
                "filename": filename,
                "data": data,
            },
        })

    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/configs/sequence/clean", methods=["POST"])
def api_configs_sequence_clean():
    """Delete all saved Sequencer JSON files."""
    base_dir = CONFIGS_DIR / "sequence"
    deleted = 0
    errors = []

    if not base_dir.exists():
        return jsonify({
            "status": "ok",
            "deleted": 0,
            "errors": [],
        })

    for entry in base_dir.iterdir():
        if (
            entry.is_symlink()
            or not entry.is_file()
            or entry.suffix.lower() != ".json"
        ):
            continue

        try:
            entry.unlink()
            deleted += 1
        except OSError as exc:
            errors.append({
                "file": entry.name,
                "error": str(exc),
            })

    return jsonify({
        "status": "ok",
        "deleted": deleted,
        "errors": errors,
    })


@app.route("/api/configs/list_camera", methods=["GET"])
def api_configs_list_camera():
    """Retourne les configurations appareil photo de camera_cfg/."""
    try:
        camera_configs_dir = CONFIGS_DIR / "camera_cfg"
        files = sorted(
            path.name for path in camera_configs_dir.glob("*.json")
            if path.is_file()
        )
        return jsonify({"files": files})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/configs/camera_cfg/clean", methods=["POST"])
def api_configs_camera_clean():
    """Supprime les fichiers JSON de premier niveau de camera_cfg/."""
    base_dir = CONFIGS_DIR / "camera_cfg"
    deleted = 0
    errors = []

    if not base_dir.exists():
        return jsonify({"status": "ok", "deleted": deleted, "errors": errors})

    for entry in base_dir.iterdir():
        if (entry.is_symlink()
                or not entry.is_file()
                or entry.suffix.lower() != ".json"):
            continue
        try:
            entry.unlink()
            deleted += 1
        except OSError as err:
            errors.append({"file": entry.name, "error": str(err)})

    return jsonify({"status": "ok", "deleted": deleted, "errors": errors})

@app.route("/api/configs/load/<filename>", methods=["GET"])
def api_configs_load(filename):
    """Charge un fichier config JSON et le retourne."""
    try:
        path = CONFIGS_DIR / filename
        if not path.exists() or path.suffix != ".json":
            return jsonify({"error": "File not found"}), 404
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/configs/load_camera/<filename>", methods=["GET"])
def api_configs_load_camera(filename):
    """Charge un fichier de configuration appareil photo."""
    try:
        filename = Path(filename).name
        path = _resolve_config_file(filename, ("camera_cfg", "capture"))
        if not path.exists() or path.suffix != ".json":
            return jsonify({"error": "File not found"}), 404
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/configs/save_camera", methods=["POST"])
def api_configs_save_camera():
    """Sauvegarde un fichier de configuration appareil photo."""
    body = request.json or {}
    filename = body.get("filename", "").strip()
    data     = body.get("data", {})
    if not filename:
        return jsonify({"error": "Missing filename"}), 400
    if not filename.endswith(".json"):
        filename += ".json"
    if not filename.startswith("camera_"):
        filename = "camera_" + filename
    filename = Path(filename).name

    shutter_speeds = [
        "8", "4", "2", "1", "1/2", "1/4", "1/8", "1/15", "1/30",
        "1/60", "1/125", "1/250", "1/500", "1/1000", "1/2000",
        "1/4000", "1/8000",
    ]
    shutter_indices = {speed: index for index, speed in enumerate(shutter_speeds)}
    phases = data.get("phases") if isinstance(data, dict) else None
    for phase_name in ("partial", "diamond_ring", "totality"):
        phase = phases.get(phase_name) if isinstance(phases, dict) else None
        if not isinstance(phase, dict):
            return jsonify({"error": f"Invalid or missing phase: {phase_name}"}), 400
        shutter_min = phase.get("shutter_min")
        shutter_max = phase.get("shutter_max")
        if shutter_min not in shutter_indices or shutter_max not in shutter_indices:
            return jsonify({"error": f"Invalid shutter speed: {phase_name}"}), 400
        # The canonical list is slowest to fastest, so min must precede max.
        if shutter_indices[shutter_min] > shutter_indices[shutter_max]:
            return jsonify({"error": f"Reversed shutter-speed range: {phase_name}"}), 400
        if "step_ev" in phase and phase["step_ev"] != 1.0:
            return jsonify({"error": f"Invalid step_ev: {phase_name}"}), 400
        phase.setdefault("step_ev", 1.0)

    try:
        destination_dir = CONFIGS_DIR / "camera_cfg"
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / filename
        overwriting = destination.exists()
        if overwriting and body.get("overwrite") is not True:
            return jsonify({"error": "File already exists", "filename": filename}), 409
        with open(destination, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
        _append_log(f"💾 Camera configuration saved: {filename}", "success", "system")

        capture = _state_store.snapshot("capture")
        if (overwriting and body.get("overwrite") is True
                and capture.get("active_file") == filename):
            meta = {
                key: data[key]
                for key in ("_type", "_comment")
                if key in data
            }
            capture = _state_store.update_section(
                "capture",
                {"loaded": True, "active_file": filename, "meta": meta},
                persist=True,
            )
            socketio.emit("status_update", _status_update_payload({
                "capture": capture,
            }))
            return jsonify({"status": "ok", "filename": filename, "capture": capture})

        return jsonify({
            "status": "ok",
            "filename": filename,
            "saved": {"filename": filename, "data": data},
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/configs/save", methods=["POST"])
def api_configs_save():
    """Sauvegarde le contenu courant de todayeclipse.json sous un nouveau nom."""
    body = request.json or {}
    requested = body.get("filename", "").strip()
    if not requested:
        return jsonify({"error": "Missing filename"}), 400
    requested_path = Path(requested)
    if (requested_path.is_absolute()
            or "/" in requested
            or os.sep in requested
            or (os.altsep and os.altsep in requested)
            or ".." in requested_path.parts):
        return jsonify({"error": "Invalid filename"}), 400
    filename = requested
    if not filename.endswith(".json"):
        filename += ".json"
    data = _load_eclipse_json()
    if not data:
        return jsonify({"error": "No active configuration"}), 400
    try:
        CONFIGS_DIR.mkdir(parents=True, exist_ok=True)
        destination_dir = (
            CONFIGS_DIR if filename == "todayeclipse.json"
            else CONFIGS_DIR / "circumstances"
        )
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / filename
        if destination.resolve().parent != destination_dir.resolve():
            return jsonify({"error": "Invalid filename"}), 400
        filename = destination.resolve().name
        overwriting = destination.exists()
        if overwriting and body.get("overwrite") is not True:
            return jsonify({"error": "File already exists", "filename": filename}), 409
        with open(destination, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
        _append_log(f"💾 Configuration saved: {filename}", "success", "system")

        circumstances = _state_store.snapshot("circumstances")
        if (overwriting and body.get("overwrite") is True
                and circumstances.get("active_file") == filename):
            meta = {
                key: data[key]
                for key in ("_date", "_date_utc", "title", "_type")
                if key in data
            }
            phases_local = {
                phase: data[f"{phase}_local"]
                for phase in ("C1", "C2", "TMAX", "C3", "C4")
                if f"{phase}_local" in data
            }
            if phases_local:
                meta["phases_local"] = phases_local
            circumstances = _state_store.update_section(
                "circumstances",
                {"loaded": True, "active_file": filename, "meta": meta},
                persist=True,
            )
            socketio.emit("status_update", _status_update_payload({
                "circumstances": circumstances,
            }))
            return jsonify({
                "status": "ok",
                "filename": filename,
                "circumstances": circumstances,
            })

        return jsonify({
            "status": "ok",
            "filename": filename,
            "saved": {"filename": filename, "data": data},
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/eclipse/reset", methods=["POST"])
def api_eclipse_reset():
    try:
        if JSON_FILE.exists():
            JSON_FILE.unlink()
        with _state_lock:
            _state["eclipse"] = None
        circumstances = _state_store.update_section(
            "circumstances",
            {"loaded": False, "active_file": None, "meta": {}},
            persist=True,
        )
        _append_log("🗑 todayeclipse.json deleted.", "warning", "debug")
        socketio.emit("status_update", _status_update_payload({
            "circumstances": circumstances,
        }))
        return jsonify({"status": "ok", "circumstances": circumstances})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ══════════════════════════════════════════════════════════════════════════════

@app.route("/api/configs/list_trigger", methods=["GET"])
def api_configs_list_trigger():
    """Retourne la liste des JSON de circonstances disponibles pour le trigger :
    - todayeclipse.json (actif dans TRIGGER_DIR)
    - tous les *.json de CONFIGS_DIR qui ne sont pas camera_* ni debug_* ni template*
    """
    files = []
    # Fichier actif en premier
    if JSON_FILE.exists():
        files.append({"name": "todayeclipse.json", "active": True, "dir": "trigger"})
    # Fichiers configs circonstances uniquement
    try:
        for f in _unique_config_files("*.json", "circumstances/*.json"):
            if not _is_circumstances_config(f) or f.name in {item["name"] for item in files}:
                continue
            source_dir = "circumstances" if f.parent == CONFIGS_DIR / "circumstances" else "configs"
            files.append({"name": f.name, "active": False, "dir": source_dir})
    except Exception:
        pass
    return jsonify({"files": files})

@app.route("/api/trigger/select", methods=["POST"])
def api_trigger_select():
    """Charge un fichier JSON et l'applique comme todayeclipse.json actif."""
    body = request.json or {}
    filename = body.get("filename", "").strip()
    source_dir = body.get("dir", "configs")

    if not filename or not filename.endswith(".json"):
        return jsonify({"error": "Invalid filename"}), 400
    filename = Path(filename).name  # sécurité anti-traversal

    if source_dir == "trigger":
        src = JSON_FILE
    elif source_dir == "circumstances":
        src = CONFIGS_DIR / "circumstances" / filename
    else:
        src = _resolve_config_file(filename, "circumstances")

    if not src.exists():
        return jsonify({"error": f"File not found: {filename}"}), 404

    try:
        with open(src, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return jsonify({"error": f"Unreadable JSON: {e}"}), 400

    # Copier comme todayeclipse.json si ce n'est pas déjà lui
    if src != JSON_FILE:
        import shutil as _shutil
        JSON_FILE.parent.mkdir(parents=True, exist_ok=True)
        _shutil.copy2(src, JSON_FILE)

    with _state_lock:
        _state["eclipse"] = data
    _save_state()

    meta = {
        key: data[key]
        for key in ("_date", "_date_utc", "title", "_type")
        if key in data
    }
    phases_local = {
        phase: data[f"{phase}_local"]
        for phase in ("C1", "C2", "TMAX", "C3", "C4")
        if f"{phase}_local" in data
    }
    if phases_local:
        meta["phases_local"] = phases_local

    circumstances = _state_store.update_section(
        "circumstances",
        {"loaded": True, "active_file": filename, "meta": meta},
        persist=True,
    )
    socketio.emit("eclipse_calculated", {"status": "success", "data": data})
    socketio.emit("status_update", _status_update_payload({
        "circumstances": circumstances,
    }))
    _append_log(f"📂 Configuration loaded: {filename}", "info", "trigger")
    return jsonify({"status": "ok", "data": data, "circumstances": circumstances})

@app.route("/api/trigger/select_camera", methods=["POST"])
def api_trigger_select_camera():
    """Sélectionne un fichier de configuration appareil photo."""
    body = request.json or {}
    filename = body.get("filename", "").strip()
    if not filename or not filename.endswith(".json"):
        return jsonify({"error": "Invalid filename"}), 400
    filename = Path(filename).name
    path = _resolve_config_file(filename, ("camera_cfg", "capture"))
    if not path.exists():
        return jsonify({"error": f"File not found: {filename}"}), 404
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return jsonify({"error": f"Unreadable JSON: {e}"}), 400

    meta = {
        key: data[key]
        for key in ("_type", "_comment")
        if key in data
    }
    with _state_lock:
        _state["camera_config_file"] = filename
    capture = _state_store.update_section(
        "capture",
        {"loaded": True, "active_file": filename, "meta": meta},
        persist=True,
    )
    socketio.emit("status_update", _status_update_payload({
        "capture": capture,
    }))
    _append_log(f"📷 Camera configuration: {filename}", "info", "trigger")
    return jsonify({"status": "ok", "filename": filename, "capture": capture})

def _trigger_start_guarded(callback):
    from backend.camera_characterization import JOB as CHARACTERIZATION_JOB
    from backend.camera_validation import JOB as VALIDATION_JOB
    from backend.runtime_interlock import MaintenanceActiveError, trigger_start_section
    from backend.system_maintenance import JOB, maintenance_helper_running

    def maintenance_running():
        return bool(
            JOB.snapshot().get("running")
            or maintenance_helper_running()
            or CHARACTERIZATION_JOB.running
            or VALIDATION_JOB.running
        )

    try:
        with trigger_start_section(maintenance_running):
            return callback()
    except MaintenanceActiveError as exc:
        raise TriggerValidationError(
            "System maintenance is running.",
            "SYSTEM_MAINTENANCE_RUNNING",
        ) from exc


def _runtime_outcome_unknown_response(exc, *, rig_id=None):
    payload = {
        "status": "outcome_unknown",
        "error": (
            "Runtime command acknowledgement was lost; "
            "the command may already be executing."
        ),
        "code": "RPC_OUTCOME_UNKNOWN",
        "request_id": exc.request_id,
        "operation": exc.operation,
    }
    if rig_id is not None:
        payload["rig_id"] = rig_id
    return jsonify(payload), 202


@app.route("/api/trigger/totality_only", methods=["POST"])
def api_trigger_totality_only():
    """Emergency Totality: preempt active photos or start immediately."""
    payload = request.get_json(silent=True) or {}
    rig_id = payload.get("rig_id", 1)

    try:
        action = _trigger_start_guarded(
            lambda: _trigger_service.start_totality_only(rig_id=rig_id)
        )
    except TriggerValidationError as exc:
        return jsonify({
            "error": str(exc),
            "code": exc.code,
            "rig_id": rig_id,
        }), 409 if exc.code == "SYSTEM_MAINTENANCE_RUNNING" else 400
    except RuntimeOutcomeUnknownError as exc:
        return _runtime_outcome_unknown_response(exc, rig_id=rig_id)
    if not action:
        return jsonify({
            "error": f"Totality sequence for RIG {rig_id} is already starting.",
            "code": "TRIGGER_STARTING",
            "rig_id": rig_id,
        }), 409

    return jsonify({
        "status": "ok",
        "mode": "totality_override",
        "action": action,
        "rig_id": rig_id,
        "audio_preserved": action == "preempted",
    })

def _emit_trigger(event, payload):
    socketio.emit(event, payload, namespace="/")

if runtime_client_enabled():
    # Production: TriggerService and the camera runtime live in the dedicated
    # systemd process. Gunicorn is only an HTTP/Socket.IO adapter and can be
    # restarted without changing trigger/camera ownership.
    _trigger_service = RemoteTriggerService(_state_store)
else:
    # Development/tests retain the in-process service unless explicitly opted
    # into the standalone runtime.
    _trigger_service = TriggerService(
        _state_store,
        TRIGGER_SCRIPT,
        JSON_FILE,
        CONFIGS_DIR,
        log_fn=_append_log,
        emit_fn=_emit_trigger,
        line_level_fn=_ansi_to_level,
        line_clean_fn=_clean,
        product_configs_dir=PRODUCT_CONFIGS_DIR,
    )

def _trigger_preflight_identity(rig_id, selected):
    config = load_rig_configuration()
    rig = next(
        (
            deepcopy(item)
            for item in config.get("rigs", ())
            if isinstance(item, dict) and item.get("rig_id") == rig_id
        ),
        None,
    )
    gps = _state_store.snapshot("gps") or {}
    selected = selected if isinstance(selected, dict) else {}
    return {
        "rig_id": rig_id,
        "photo_file": str(selected.get("photo_file") or ""),
        "exposure_opt_file": str(selected.get("exposure_opt_file") or ""),
        "camera_preflight_state": _camera_preflight_state_from_selection(
            selected
        ),
        "gps": {
            key: gps.get(key)
            for key in (
                "sync_time",
                "lat",
                "lon",
                "alt",
                "utc_offset_minutes",
            )
        },
        "rig": rig,
    }


def _prune_trigger_preflight_tokens_locked(now):
    stale = [
        token
        for token, entry in _trigger_preflight_tokens.items()
        if float(entry.get("expires_at", 0.0)) <= now
    ]
    for token in stale:
        _trigger_preflight_tokens.pop(token, None)


def _issue_trigger_preflight_tokens(rig_ids, selected):
    now = time.monotonic()
    issued = {}
    with _trigger_preflight_lock:
        _prune_trigger_preflight_tokens_locked(now)
        for rig_id in rig_ids:
            token = os.urandom(24).hex()
            _trigger_preflight_tokens[token] = {
                "expires_at": now + _TRIGGER_PREFLIGHT_TTL_S,
                "identity": _trigger_preflight_identity(rig_id, selected),
            }
            issued[str(rig_id)] = token
    _append_log(
        "TRIGGER_PREFLIGHT tokens issued "
        f"rigs={list(rig_ids)} ttl_s={_TRIGGER_PREFLIGHT_TTL_S:g}",
        "info",
        "trigger",
    )
    return issued


def _consume_trigger_preflight_token(token, rig_id, selected):
    if not isinstance(token, str) or not token:
        _append_log(
            f"TRIGGER_PREFLIGHT token absent rig={rig_id}",
            "warning",
            "trigger",
            rig_id=rig_id,
        )
        return False

    _append_log(
        f"TRIGGER_PREFLIGHT token consume begin rig={rig_id}",
        "info",
        "trigger",
        rig_id=rig_id,
    )
    now = time.monotonic()
    with _trigger_preflight_lock:
        _prune_trigger_preflight_tokens_locked(now)
        entry = _trigger_preflight_tokens.pop(token, None)

    if not isinstance(entry, dict):
        raise TriggerValidationError(
            f"RIG {rig_id} hardware preflight is missing or expired.",
            "TRIGGER_PREFLIGHT_REQUIRED",
        )

    expected = entry.get("identity")
    actual = _trigger_preflight_identity(rig_id, selected)
    if expected != actual:
        _append_log(
            f"TRIGGER_PREFLIGHT token stale rig={rig_id}",
            "error",
            "trigger",
            rig_id=rig_id,
        )
        raise TriggerValidationError(
            f"RIG {rig_id} hardware/GPS configuration changed after preflight.",
            "TRIGGER_PREFLIGHT_STALE",
        )
    _append_log(
        f"TRIGGER_PREFLIGHT token consumed rig={rig_id}",
        "success",
        "trigger",
        rig_id=rig_id,
    )
    return True


def _camera_preflight_state_from_selection(selected):
    selected = selected if isinstance(selected, dict) else {}
    photo_name = str(selected.get("photo_file") or "").strip()
    if (
        not photo_name
        or Path(photo_name).name != photo_name
        or Path(photo_name).suffix.lower() != ".json"
    ):
        raise TriggerValidationError(
            "Select a valid Photo Setup file.",
            "TRIGGER_INPUTS_NOT_LOADED",
        )

    photo_path = CONFIGS_DIR / "photo_cfg" / photo_name
    if not photo_path.is_file():
        bundled = PRODUCT_CONFIGS_DIR / "photo_cfg" / photo_name
        if bundled.is_file():
            photo_path = bundled
    if not photo_path.is_file():
        raise TriggerValidationError(
            "Selected Photo Setup cannot be loaded.",
            "TRIGGER_INPUTS_NOT_LOADED",
        )

    try:
        photo_setup = json.loads(photo_path.read_text(encoding="utf-8"))
        partial = photo_setup.get("phases", {}).get("partial", {})
        if not isinstance(partial, dict):
            raise ValueError("Photo Setup partial phase is invalid")
    except Exception as exc:
        raise TriggerValidationError(
            f"Selected Photo Setup cannot be loaded: {exc}",
            "TRIGGER_INPUTS_NOT_LOADED",
        ) from exc

    required = {
        "iso": str(partial.get("iso", "100")),
    }
    aperture = partial.get("aperture", "f/8")
    if aperture is not None:
        required["f-number"] = aperture
    return required


def _validate_sequence_gps_first():
    """Run before every other sequence-start validation."""
    return validate_trigger_gps_state(
        _state_store.snapshot("gps") or {}
    )


def _run_trigger_hardware_preflight(rig_id, selected, *, reserved=False):
    """GPS-first hardware preparation shared by every Trigger launch."""
    return prepare_trigger_hardware(
        rig_id=rig_id,
        state_store=_state_store,
        rig_config_loader=load_rig_configuration,
        camera_runtime=get_camera_worker_runtime(log_fn=log.info),
        mount_runtime=get_mount_worker_runtime(
            log_fn=log.info,
            state_path=STATE_FILE,
        ),
        camera_required_state_loader=lambda: (
            _camera_preflight_state_from_selection(selected)
        ),
        trigger_active_fn=None if reserved else _trigger_active_or_starting,
        log_fn=lambda log_rig_id, message: _append_log(
            message,
            "success",
            "trigger",
            rig_id=log_rig_id,
        ),
    )


def _run_trigger_hardware_preflight_batch(rig_ids, selected):
    """Preflight all active RIGs with camera and mount phase barriers."""
    return prepare_trigger_hardware_batch(
        rig_ids=rig_ids,
        state_store=_state_store,
        rig_config_loader=load_rig_configuration,
        camera_runtime=get_camera_worker_runtime(log_fn=log.info),
        mount_runtime=get_mount_worker_runtime(
            log_fn=log.info,
            state_path=STATE_FILE,
        ),
        camera_required_state_loader=lambda: (
            _camera_preflight_state_from_selection(selected)
        ),
        trigger_active_fn=_trigger_active_or_starting,
        log_fn=lambda log_rig_id, message: _append_log(
            message,
            "success",
            "trigger",
            rig_id=log_rig_id,
        ),
    )


def _trigger_runtime_configs_dir():
    """Return the config root used by the active Trigger service."""
    service_root = getattr(_trigger_service, "configs_dir", None)
    if service_root is not None:
        return Path(service_root)
    return CONFIGS_DIR


def _prepare_trigger_runtime_circumstances(rig_id, selected):
    """Prepare circumstances for the validated Trigger engine.

    The selected eclipse date is UI metadata only.  Execution keeps every
    original UTC contact time and replaces only the calendar date with the
    current system UTC date before calling the unchanged Trigger engine.
    """
    selected = selected if isinstance(selected, dict) else {}
    source_name = str(selected.get("circumstances_file") or "").strip()
    if (
        not source_name
        or Path(source_name).name != source_name
        or Path(source_name).suffix.lower() != ".json"
    ):
        raise TriggerValidationError(
            "Select the circumstances, Photo Setup and Exposure Optimization files.",
            "TRIGGER_INPUTS_NOT_LOADED",
        )

    configs_dir = _trigger_runtime_configs_dir()
    source_path = configs_dir / "circumstances" / source_name
    if not source_path.is_file():
        raise TriggerValidationError(
            "Select the circumstances, Photo Setup and Exposure Optimization files.",
            "TRIGGER_INPUTS_NOT_LOADED",
        )

    try:
        source = json.loads(source_path.read_text(encoding="utf-8"))
        if not isinstance(source, dict):
            raise ValueError("circumstances root must be an object")
        now_utc = datetime.now(timezone.utc)
        prepared = generate_dryrun_today(source, now_utc)
        # This file is generated now, even when the source eclipse metadata
        # comes from another date.  Keep scheduler logs/recovery metadata
        # consistent with the actual prepared input.
        prepared["_generated_utc"] = now_utc.isoformat()
    except TriggerValidationError:
        raise
    except Exception as exc:
        raise TriggerValidationError(
            f"Selected circumstances cannot be prepared for Trigger: {exc}",
            "TRIGGER_INPUTS_INVALID",
        ) from exc

    destination_dir = configs_dir / "circumstances"
    destination_dir.mkdir(parents=True, exist_ok=True)
    filename = (
        f"trigger_runtime_rig_{rig_id}_"
        f"{now_utc.strftime('%Y%m%d_%H%M%S_%f')}.json"
    )
    destination_path = destination_dir / filename
    tmp_path = destination_path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(prepared, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, destination_path)

    effective = dict(selected)
    effective["circumstances_file"] = filename
    return destination_path, effective, source_name, prepared["_date"]


def _start_trigger_with_hardware_preflight(
    *,
    rig_id,
    selected=None,
):
    """Single hardware Trigger entrypoint for every prepared input set."""
    selected = selected if isinstance(selected, dict) else {}
    token = selected.get("preflight_token")
    _append_log(
        "TRIGGER_START handoff begin "
        f"rig={rig_id} "
        f"circumstances={selected.get('circumstances_file')!r} "
        f"photo={selected.get('photo_file')!r} "
        f"exposure_opt={selected.get('exposure_opt_file')!r} "
        f"preflight_token={'yes' if token else 'no'}",
        "info",
        "trigger",
        rig_id=rig_id,
    )
    if token:
        _consume_trigger_preflight_token(token, rig_id, selected)
    else:
        _append_log(
            f"TRIGGER_START hardware preflight fallback begin rig={rig_id}",
            "warning",
            "trigger",
            rig_id=rig_id,
        )
        _run_trigger_hardware_preflight(rig_id, selected)
        _append_log(
            f"TRIGGER_START hardware preflight fallback OK rig={rig_id}",
            "success",
            "trigger",
            rig_id=rig_id,
        )
    started = _trigger_service.start(
        rig_id=rig_id,
        simulate=False,
        selected=selected,
    )
    _append_log(
        f"TRIGGER_START service returned rig={rig_id} started={bool(started)}",
        "success" if started else "warning",
        "trigger",
        rig_id=rig_id,
    )
    return started


# The runtime owns prepared inputs and START reservations. The portal retains
# its existing mount ownership, so it performs the hardware preflight between
# reservation and handoff, never asking the browser to coordinate that work.
_local_trigger_operator = None


def _operator_command(action, payload=None):
    global _local_trigger_operator
    payload = payload or {}
    remote = getattr(_trigger_service, "operator_command", None)
    if callable(remote):
        return remote(action, payload)
    from backend.trigger_operator import TriggerOperator
    if _local_trigger_operator is None or _local_trigger_operator.trigger is not _trigger_service:
        _local_trigger_operator = TriggerOperator(_trigger_service, _append_log)
    operator = _local_trigger_operator
    if action == "status":
        return {**operator.snapshot(), "trigger": _state_store.snapshot("trigger"),
                "gps": _state_store.snapshot("gps")}
    if action in ("clean", "stop_all"):
        return getattr(operator, action)()
    return getattr(operator, action)(payload)


@app.route("/api/trigger/operator", methods=["GET"])
def api_trigger_operator_status():
    try:
        return jsonify(_operator_command("status"))
    except RuntimeRpcError as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/api/trigger/operator/<action>", methods=["POST"])
def api_trigger_operator_action(action):
    if action not in {"apply", "start", "override", "clean", "stop_all"}:
        return jsonify({"error": "Unknown Trigger command"}), 404
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid Trigger command"}), 400
    rig_id = payload.get("rig_id")
    try:
        if action not in ("start", "override"):
            if action == "stop_all":
                return jsonify(_operator_command(action))
            return jsonify(_trigger_start_guarded(lambda: _operator_command(action, payload)))

        import uuid
        token = uuid.uuid4().hex
        error = None
        try:
            # Reserve under the short cross-process maintenance interlock.
            # The runtime then advertises this reservation as active, so
            # destructive operations remain excluded throughout preflight
            # without serializing other RIGs behind slow hardware calls.
            reserve_action = "reserve" if action == "start" else "reserve_override"
            reservation = _trigger_start_guarded(
                lambda: _operator_command(reserve_action, {**payload, "token": token}))
            def run():
                _operator_command("check", {"rig_id": rig_id, "token": token})
                if action == "start":
                    _run_trigger_hardware_preflight(rig_id, reservation["selected"], reserved=True)
                return _operator_command("commit", {"rig_id": rig_id, "token": token})
            return jsonify(run())
        except Exception as exc:
            error = str(exc)
            raise
        finally:
            # A successful COMMIT consumed the reservation. A cancelled or
            # failed preflight releases it without launching any capture.
            try:
                _operator_command("release", {"rig_id": rig_id, "token": token, "error": error})
            except RuntimeRpcError:
                app.logger.exception("Unable to release Trigger START reservation")
    except TriggerValidationError as exc:
        if action in ("start", "override") and type(rig_id) is int and 1 <= rig_id <= 4:
            _append_log(f"{action.upper()} rejected [{exc.code}]: {exc}", "error", "trigger", rig_id=rig_id)
        return jsonify({"error": str(exc), "code": exc.code, "rig_id": rig_id}), 409
    except RuntimeOutcomeUnknownError as exc:
        return _runtime_outcome_unknown_response(exc, rig_id=rig_id)
    except RuntimeRpcError as exc:
        return jsonify({"error": str(exc)}), 503
    except Exception as exc:
        app.logger.exception("Trigger operator command %s failed", action)
        return jsonify({"error": str(exc), "code": "TRIGGER_OPERATOR_FAILED"}), 500


@app.route("/api/trigger/preflight", methods=["POST"])
def api_trigger_preflight():
    """GPS-first hardware preflight for all RIGs before any sequence starts."""
    payload = request.get_json(silent=True) or {}
    _append_log(
        "TRIGGER_PREFLIGHT request "
        f"rigs={payload.get('rig_ids')!r} "
        f"circumstances={payload.get('circumstances_file')!r} "
        f"photo={payload.get('photo_file')!r} "
        f"exposure_opt={payload.get('exposure_opt_file')!r}",
        "info",
        "trigger",
    )

    try:
        # Explicit contract: GPS is the first verification, even before the
        # requested RIG list or selected Photo Setup is validated.
        _validate_sequence_gps_first()

        raw_rig_ids = payload.get("rig_ids")
        if not isinstance(raw_rig_ids, list) or not raw_rig_ids:
            raise TriggerValidationError(
                "Select at least one active RIG.",
                "RIG_ID_INVALID",
            )
        if any(
            not isinstance(rig_id, int)
            or isinstance(rig_id, bool)
            or not 1 <= rig_id <= 4
            for rig_id in raw_rig_ids
        ):
            raise TriggerValidationError(
                "RIG ids must be integers from 1 to 4.",
                "RIG_ID_INVALID",
            )
        rig_ids = tuple(dict.fromkeys(raw_rig_ids))

        def run_all():
            _append_log(
                f"TRIGGER_PREFLIGHT hardware begin rigs={list(rig_ids)}",
                "info",
                "trigger",
            )
            _run_trigger_hardware_preflight_batch(
                rig_ids,
                payload,
            )
            _append_log(
                f"TRIGGER_PREFLIGHT hardware OK rigs={list(rig_ids)}",
                "success",
                "trigger",
            )
            # Do not issue any token until every RIG has passed.  Therefore a
            # camera/mount failure can never leave an earlier RIG sequence
            # already running.
            tokens = _issue_trigger_preflight_tokens(rig_ids, payload)
            return {
                "status": "ok",
                "rig_ids": list(rig_ids),
                "tokens": tokens,
            }

        return jsonify(_trigger_start_guarded(run_all))

    except TriggerValidationError as exc:
        _append_log(
            "TRIGGER_PREFLIGHT FAILED "
            f"code={exc.code} error={type(exc).__name__}: {exc}",
            "error",
            "trigger",
        )
        return jsonify({
            "error": str(exc),
            "code": exc.code,
        }), 409 if exc.code == "SYSTEM_MAINTENANCE_RUNNING" else 400
    except RuntimeOutcomeUnknownError as exc:
        _append_log(
            f"TRIGGER_PREFLIGHT OUTCOME_UNKNOWN error={type(exc).__name__}: {exc}",
            "warning",
            "trigger",
        )
        return _runtime_outcome_unknown_response(exc)
    except Exception as exc:
        app.logger.exception("Trigger hardware preflight failed")
        _append_log(
            f"TRIGGER_PREFLIGHT ERROR error={type(exc).__name__}: {exc}",
            "error",
            "trigger",
        )
        return jsonify({
            "error": "Trigger hardware preflight failed.",
            "code": "TRIGGER_PREFLIGHT_FAILED",
        }), 500


@app.route("/api/trigger/start", methods=["POST"])
def api_trigger_start():
    """Prepare inputs, then call the unchanged hardware Trigger engine."""
    payload = request.get_json(silent=True) or {}
    rig_id = payload.get("rig_id", 1)
    generated_path = None
    preserve_generated = False

    try:
        _validate_sequence_gps_first()
        (
            generated_path,
            effective_payload,
            source_name,
            runtime_date,
        ) = _prepare_trigger_runtime_circumstances(rig_id, payload)

        _append_log(
            "TRIGGER_INPUT prepared "
            f"rig={rig_id} source={source_name!r} "
            f"runtime_date={runtime_date} UTC_times=unchanged",
            "info",
            "trigger",
            rig_id=rig_id if isinstance(rig_id, int) else None,
        )

        if not _trigger_start_guarded(
            lambda: _start_trigger_with_hardware_preflight(
                rig_id=rig_id,
                selected=effective_payload,
            )
        ):
            return jsonify({
                "error": f"Trigger RIG {rig_id} is already running.",
                "rig_id": rig_id,
            }), 409

        return jsonify({
            "status": "started",
            "mode": "real",
            "rig_id": rig_id,
        })

    except TriggerValidationError as exc:
        return jsonify({
            "error": str(exc),
            "code": exc.code,
            "rig_id": rig_id,
        }), 409 if exc.code == "SYSTEM_MAINTENANCE_RUNNING" else 400
    except RuntimeOutcomeUnknownError as exc:
        # The runtime may already have consumed/snapshotted this prepared input.
        # Preserve it rather than racing an ambiguous remote START outcome.
        preserve_generated = True
        return _runtime_outcome_unknown_response(exc, rig_id=rig_id)

    except Exception:
        app.logger.exception(
            "Trigger start failed for RIG %s",
            rig_id,
        )
        return jsonify({
            "error": "Trigger start failed.",
            "code": "TRIGGER_START_FAILED",
            "rig_id": rig_id,
        }), 500
    finally:
        if generated_path is not None and not preserve_generated:
            try:
                generated_path.unlink(missing_ok=True)
            except OSError as exc:
                _append_log(
                    f"Trigger runtime circumstances cleanup warning: {exc}",
                    "warning",
                    "trigger",
                    rig_id=rig_id if isinstance(rig_id, int) else None,
                )

@app.route("/api/trigger/simulate", methods=["POST"])
def api_trigger_simulate():
    """Simulation explicite : le moteur reçoit --simulate et n'accède à aucun matériel caméra."""
    payload = request.get_json(silent=True) or {}
    rig_id = payload.get("rig_id", 1)
    speed = payload.get("speed", 60.0)
    try:
        if not _trigger_start_guarded(lambda: _trigger_service.start(
            rig_id=rig_id,
            simulate=True,
            speed=speed,
            selected=payload,
        )):
            return jsonify({"error": "Trigger is already running."}), 409
        return jsonify({"status": "started", "mode": "simulation", "speed": float(speed)})
    except TriggerValidationError as exc:
        if exc.code in ("CIRCUMSTANCES_NOT_LOADED", "CAPTURE_NOT_LOADED"):
            return jsonify({"error": exc.code, "message": str(exc)}), 409
        return jsonify({"error": str(exc), "code": exc.code}), (
            409 if exc.code == "SYSTEM_MAINTENANCE_RUNNING" else 400
        )
    except RuntimeOutcomeUnknownError as exc:
        return _runtime_outcome_unknown_response(exc, rig_id=rig_id)
    except Exception:
        app.logger.exception("Trigger simulation failed for RIG %s", rig_id)
        return jsonify({
            "error": "Trigger simulation failed.",
            "code": "TRIGGER_SIMULATION_FAILED",
            "rig_id": rig_id,
        }), 500

@app.route("/api/trigger/debug/clean", methods=["POST"])
def api_trigger_debug_clean():
    """Compatibility entrypoint: use the same safe generated-file cleanup."""
    try:
        return jsonify(_operator_command("clean"))
    except TriggerValidationError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), 409
    except RuntimeRpcError as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/api/trigger/debug", methods=["POST"])
def api_trigger_debug():
    """Generate and immediately start the short DEBUG scenario on one RIG."""
    payload = request.get_json(silent=True) or {}
    rig_id = payload.get("rig_id", 1)

    # GPS synchronization is deliberately the first validation for DEBUG too.
    try:
        _validate_sequence_gps_first()
    except TriggerValidationError as exc:
        return jsonify({
            "error": str(exc),
            "code": exc.code,
            "rig_id": rig_id,
        }), 400
    photo_name = str(payload.get("photo_file", "")).strip()
    exposure_name = str(payload.get("exposure_opt_file", "")).strip()
    if (not isinstance(rig_id, int) or isinstance(rig_id, bool) or not 1 <= rig_id <= 4):
        return jsonify({"error": "Invalid RIG id", "code": "RIG_ID_INVALID"}), 400
    if (not photo_name or Path(photo_name).name != photo_name or not exposure_name or Path(exposure_name).name != exposure_name):
        return jsonify({"error": "Select valid Photo Setup and Exposure Optimization files", "code": "TRIGGER_INPUTS_NOT_LOADED"}), 400
    photo_path = CONFIGS_DIR / "photo_cfg" / photo_name
    if not photo_path.is_file() and photo_name == "photo_default.json":
        photo_path = PRODUCT_CONFIGS_DIR / "photo_cfg" / photo_name
    exposure_path = CONFIGS_DIR / "exposure_opt" / exposure_name
    if not photo_path.is_file() or not exposure_path.is_file():
        return jsonify({"error": "Select valid Photo Setup and Exposure Optimization files", "code": "TRIGGER_INPUTS_NOT_LOADED"}), 400

    try:
        with open(photo_path, encoding="utf-8") as handle:
            debug_photo_setup = json.load(handle)
    except Exception:
        return jsonify({
            "error": "Selected Photo Setup cannot be loaded",
            "code": "TRIGGER_INPUTS_NOT_LOADED",
            "rig_id": rig_id,
        }), 400

    diamond_duration = None
    try:
        candidate = (
            debug_photo_setup
            .get("phases", {})
            .get("diamond_ring", {})
            .get("duration_s")
        )
        if (
            isinstance(candidate, (int, float))
            and not isinstance(candidate, bool)
            and candidate >= 0
        ):
            diamond_duration = float(candidate)
    except Exception:
        diamond_duration = None

    destination_path = None
    try:
        raw_anchor = payload.get("debug_anchor_utc")
        if raw_anchor is None:
            now_utc = datetime.now(timezone.utc)
        else:
            if not isinstance(raw_anchor, str) or not raw_anchor.strip():
                return jsonify({
                    "error": "Invalid DEBUG anchor.",
                    "code": "DEBUG_ANCHOR_INVALID",
                    "rig_id": rig_id,
                }), 400
            try:
                now_utc = datetime.fromisoformat(
                    raw_anchor.strip().replace("Z", "+00:00")
                )
                if now_utc.tzinfo is None or now_utc.utcoffset() is None:
                    raise ValueError("timezone required")
                now_utc = now_utc.astimezone(timezone.utc)
            except Exception:
                return jsonify({
                    "error": "Invalid DEBUG anchor.",
                    "code": "DEBUG_ANCHOR_INVALID",
                    "rig_id": rig_id,
                }), 400

            # The UI generates one anchor for the whole DEBUG ALL operation.
            # Reject stale/replayed anchors while allowing sequential per-RIG
            # requests and normal browser/network jitter.
            if abs(
                (datetime.now(timezone.utc) - now_utc).total_seconds()
            ) > 30:
                return jsonify({
                    "error": "DEBUG anchor is stale.",
                    "code": "DEBUG_ANCHOR_STALE",
                    "rig_id": rig_id,
                }), 400

        generated = generate_debug_now(now_utc)
        if diamond_duration is not None:
            generated["_diamond_ring_duration_s"] = diamond_duration
        destination_dir = CONFIGS_DIR / "circumstances"
        destination_dir.mkdir(parents=True, exist_ok=True)
        filename = f"debug_rig_{rig_id}_{now_utc.strftime('%Y%m%d_%H%M%S_%f')}.json"
        destination_path = destination_dir / filename
        destination_path.write_text(json.dumps(generated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        selected = {
            "circumstances_file": filename,
            "photo_file": photo_name,
            "exposure_opt_file": exposure_name,
            "preflight_token": payload.get("preflight_token"),
        }
        if not _trigger_start_guarded(
            lambda: _start_trigger_with_hardware_preflight(
                rig_id=rig_id,
                selected=selected,
            )
        ):
            destination_path.unlink(missing_ok=True)
            return jsonify({"error": f"Trigger RIG {rig_id} is already running.", "code": "TRIGGER_ALREADY_RUNNING", "rig_id": rig_id}), 409
        with _state_lock:
            _state["eclipse"] = generated
        _save_state()
        circumstances = _state_store.update_section("circumstances", {"loaded": True, "active_file": filename, "meta": {"_date": generated["_date"], "_date_utc": generated["_date_utc"], "title": generated["title"], "_type": generated["_type"], "_debug_scenario": True}}, persist=True)
        socketio.emit("eclipse_calculated", {"status": "success", "data": generated})
        socketio.emit("status_update", _status_update_payload({"circumstances": circumstances}))
        _append_log(f"🧪 DEBUG started on RIG {rig_id}: {filename}", "warning", "trigger", rig_id=rig_id)
        return jsonify({"status": "started", "mode": "debug", "rig_id": rig_id, "filename": filename, "circumstances": generated})
    except TriggerValidationError as exc:
        if destination_path is not None: destination_path.unlink(missing_ok=True)
        return jsonify({"error": str(exc), "code": exc.code, "rig_id": rig_id}), (
            409 if exc.code == "SYSTEM_MAINTENANCE_RUNNING" else 400
        )
    except RuntimeOutcomeUnknownError as exc:
        # Do not delete the generated DEBUG circumstances: the runtime may
        # already have snapshotted and started it.
        return _runtime_outcome_unknown_response(exc, rig_id=rig_id)
    except Exception:
        if destination_path is not None:
            try:
                destination_path.unlink(missing_ok=True)
            except OSError:
                app.logger.exception(
                    "Unable to remove failed DEBUG circumstances file for RIG %s",
                    rig_id,
                )
        app.logger.exception("DEBUG start failed for RIG %s", rig_id)
        return jsonify({
            "error": "DEBUG start failed.",
            "code": "DEBUG_START_FAILED",
            "rig_id": rig_id,
        }), 500

@app.route("/api/trigger/stop", methods=["POST"])
def api_trigger_stop():
    payload = request.get_json(silent=True) or {}
    rig_id = payload.get("rig_id", 1)
    force = payload.get("force", False)
    if not isinstance(force, bool):
        return jsonify({"error": "force must be boolean"}), 400
    try:
        operator = globals().get("_local_trigger_operator")
        owner = operator if operator is not None and operator.trigger is _trigger_service else _trigger_service
        return jsonify(owner.stop(rig_id=rig_id, force=force))
    except RuntimeOutcomeUnknownError as exc:
        return _runtime_outcome_unknown_response(exc, rig_id=rig_id)

@app.route("/api/trigger/status")
def api_trigger_status():
    return jsonify(_state_store.snapshot("trigger"))

# ══════════════════════════════════════════════════════════════════════════════
from backend.system_maintenance_routes import register_system_maintenance_routes
register_system_maintenance_routes(
    app,
    lambda: _state_store.snapshot('trigger'),
    trigger_busy=_trigger_service.any_active_or_starting,
)

# SOCKETIO — CONNEXION CLIENT
# ══════════════════════════════════════════════════════════════════════════════

@socketio.on("connect")
def on_connect(auth=None):
    if runtime_client_enabled():
        try:
            _sync_runtime_relay()
        except Exception:
            pass
    """
    À chaque (re)connexion d'un client :
    1. Envoie l'état complet (GPS, éclipse, trigger, heure)
    2. Envoie les N dernières lignes de log (historique)
    """
    with _state_lock:
        gps     = dict(_state["gps"])
        trigger = dict(_state["trigger"])
        eclipse = _state.get("eclipse")

    # Si eclipse pas en mémoire, tenter le fichier
    if not eclipse:
        eclipse = _load_eclipse_json()

    # État complet
    emit("status_update", _status_update_payload({
        "gps":              gps,
        "trigger":          trigger,
        "eclipse":          eclipse,
        "circumstances":    _state_store.snapshot("circumstances"),
        "capture":          _state_store.snapshot("capture"),
        "rigs":             normalize_rigs_for_ui(get_rig_manager()),
        "camera_config_file": _state.get("camera_config_file"),
    }))

    # Éclipse séparément pour forcer le rendu des contacts
    if eclipse:
        emit("eclipse_calculated", {"status": "success", "data": eclipse})

    # Historique des logs
    with _log_lock:
        history = list(_log_buffer)
    if history:
        emit("log_history", history)

_STATUS_BROADCAST_ERROR_LOG_INTERVAL_S = 60.0
_status_broadcast_last_error_log_at = None


def _status_broadcast_once():
    sync_state = getattr(_trigger_service, "sync_state", None)
    if callable(sync_state):
        # Reattach after a portal restart: the autonomous runtime is
        # authoritative, never the portal's boot-reset trigger state.
        sync_state(best_effort=True)
    with _state_lock:
        gps = dict(_state["gps"])
        trigger = dict(_state["trigger"])
    socketio.emit(
        "status_update",
        _status_update_payload({
            "gps": gps,
            "trigger": trigger,
        }),
    )


def _log_status_broadcast_error(exc):
    global _status_broadcast_last_error_log_at

    now = time.monotonic()
    last = _status_broadcast_last_error_log_at
    if (
        last is None
        or now - last >= _STATUS_BROADCAST_ERROR_LOG_INTERVAL_S
    ):
        message = (
            f"Status broadcast failed: {type(exc).__name__}: {exc}"
        )
        log.warning("%s", message)
        # Keep the failure visible in the portal's persistent log too.
        # EventLog.append() already isolates emit/file errors, so this
        # observability path can never break the broadcast loop itself.
        try:
            _append_log(message, "warning", "system")
        except Exception:
            pass
        _status_broadcast_last_error_log_at = now


def _thread_status_broadcast():
    """Diffuse heure locale + UTC + état système toutes les secondes."""
    while True:
        try:
            _status_broadcast_once()
        except Exception as exc:
            _log_status_broadcast_error(exc)
        time.sleep(1)

def _thread_camera_poll():
    """Only Sony Wi-Fi needs an autonomous startup owner; USB stays on-demand."""
    if runtime_client_enabled():
        return  # The autonomous runtime already reconciles at startup.
    try:
        from backend.sony_worker_binding import is_sony_sdk
        config = load_rig_configuration()
        runtime = get_camera_worker_runtime(log_fn=log.info)
        if (not _trigger_active_or_starting()
                and any(is_sony_sdk((r.get("devices") or {}).get("camera")) for r in config.get("rigs", []))):
            runtime.reconcile(config)
    except Exception:
        log.warning("Sony startup reconciliation failed")

def _restore_persisted_trigger_selections():
    """Réactive au boot les sélections persistées uniquement si elles sont valides."""

    circumstances = _state_store.snapshot("circumstances") or {}
    circumstances_loaded = False

    if circumstances.get("active_file") and JSON_FILE.exists():
        try:
            data = json.loads(JSON_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                circumstances_loaded = True
        except Exception:
            pass

    _state_store.update_section(
        "circumstances",
        {"loaded": circumstances_loaded},
        persist=False,
    )

    capture = _state_store.snapshot("capture") or {}
    camera_config_file = _state_store.get("camera_config_file")
    capture_loaded = False

    if camera_config_file:
        filename = Path(camera_config_file).name
        path = _resolve_config_file(filename, ("camera_cfg", "capture"))

        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    capture_loaded = True
            except Exception:
                pass

    _state_store.update_section(
        "capture",
        {"loaded": capture_loaded},
        persist=False,
    )


# ══════════════════════════════════════════════════════════════════════════════
# DÉMARRAGE
# ══════════════════════════════════════════════════════════════════════════════


_background_threads_lock = threading.Lock()
_background_threads_started = False
_background_thread_roles_started = set()


def _warm_configured_mounts_at_startup():
    """Connect every configured pilotable mount without waiting for the UI."""
    try:
        config = load_rig_configuration()
        runtime = get_mount_worker_runtime(
            log_fn=log.info,
            state_path=STATE_FILE,
        )
        runtime.reconcile(config)
    except Exception as exc:
        log.warning("Mount startup reconciliation failed: %s", exc)
        return

    for rig in config.get("rigs", []):
        if not isinstance(rig, dict):
            continue
        rig_id = rig.get("rig_id")
        if not isinstance(rig_id, int) or isinstance(rig_id, bool):
            continue
        worker = runtime.get_for_rig(rig_id)
        if worker is None:
            continue
        try:
            ready = worker.warmup()
        except Exception as exc:
            log.warning("RIG %s mount startup warmup failed: %s", rig_id, exc)
            continue
        if ready:
            log.info("RIG %s mount connected during backend startup", rig_id)
        else:
            log.warning("RIG %s mount startup warmup did not connect", rig_id)


def start_background_threads():
    """Start each application background role at most once per process."""
    global _background_threads_started

    with _background_threads_lock:
        if _background_threads_started:
            return False

        roles = [
            (
                "mount-startup-warmup",
                _warm_configured_mounts_at_startup,
            ),
            (
                "status-broadcast",
                _thread_status_broadcast,
            ),
            (
                "camera-poll",
                _thread_camera_poll,
            ),
        ]
        if runtime_client_enabled():
            roles.append(
                (
                    "runtime-relay",
                    _thread_runtime_relay,
                )
            )
        roles.append(
            (
                "log-trimmer",
                _trim_log_file,
            )
        )

        try:
            for role, target in roles:
                if role in _background_thread_roles_started:
                    continue
                thread = threading.Thread(
                    target=target,
                    daemon=True,
                    name=role,
                )
                thread.start()
                # Thread.start() is the ownership boundary.  Record the role
                # only after Python confirms the thread was started so a later
                # retry can safely fill any startup gap without duplicating
                # earlier roles.
                _background_thread_roles_started.add(role)
        except BaseException:
            _background_threads_started = False
            raise

        _background_threads_started = True

    log.info("Background threads started.")
    return True

# Init au démarrage
_state = _load_state()
_load_log_buffer()
_state_store.reset_boot_sensitive()
_restore_persisted_trigger_selections()

# A fresh Gunicorn process starts with boot-sensitive local state cleared. In
# standalone-runtime mode immediately replace only the Trigger section with
# the live runtime snapshot; an in-flight eclipse therefore reappears in the
# UI instead of being reported as idle until the next operator action.
if runtime_client_enabled():
    try:
        # A validation job is portal-owned. If the previous Gunicorn process
        # died mid-validation its RPC-created camera lease cannot have a live
        # owner anymore; revoke only those portal leases. Trigger leases are
        # daemon-local and are deliberately untouched.
        get_camera_worker_runtime(log_fn=log.info).revoke_portal_sessions()
    except Exception as exc:
        log.warning("Unable to revoke stale portal camera leases: %s", exc)
    _trigger_service.sync_state(best_effort=True)
    try:
        _sync_runtime_relay(initial=True)
    except Exception as exc:
        log.warning("Unable to recover runtime logs: %s", exc)

_append_log("🚀 SolarEclipse Portal started.", "success", "system")
_append_log(f"🐍 Python: {sys.executable}", "info", "system")

if __name__ == "__main__":
    start_background_threads()
    socketio.run(app, host="0.0.0.0", port=5000, debug=False)
