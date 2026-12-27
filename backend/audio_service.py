"""Thread-safe pygame audio lifecycle for the eclipse trigger."""

import os
import threading
import time


SOUNDS_ENABLED = False

# Shared between the Flask process and eclipse_trigger subprocesses.
# /tmp is intentionally ephemeral: after reboot audio defaults to enabled.
AUDIO_ENABLED_STATE_FILE = os.environ.get(
    "SET_AUDIO_ENABLED_STATE_FILE",
    "/tmp/solartrigger-audio-enabled",
)
AUDIO_VOLUME_STATE_FILE = os.environ.get(
    "SET_AUDIO_VOLUME_STATE_FILE",
    "/tmp/solartrigger-audio-volume",
)
DEFAULT_VOLUME = 0.8

pygame = None
_log_fn = None
_colors = None
_sounds_dir = ""
_pygame_lock = threading.Lock()
_mixer_ready = False
_stop_event = threading.Event()
_threads = []
_threads_lock = threading.Lock()


def _color(name):
    return getattr(_colors, name, "") if _colors is not None else ""


def _log(message):
    if _log_fn is not None:
        _log_fn(message)


def init(log_fn, colors=None, driver="alsa"):
    """Configure pygame for local audio and probe the requested SDL driver."""
    global SOUNDS_ENABLED, pygame, _log_fn, _colors, _mixer_ready

    _log_fn = log_fn
    _colors = colors
    SOUNDS_ENABLED = False
    _mixer_ready = False
    _stop_event.clear()
    os.environ["SDL_AUDIODRIVER"] = driver

    try:
        import pygame as pygame_module
    except ImportError:
        pygame = None
        _log("WARNING pygame is not installed — sounds disabled.")
        return

    pygame = pygame_module
    with _pygame_lock:
        try:
            pygame.mixer.pre_init(44100, -16, 1, 1024)
            pygame.mixer.init()
            pygame.mixer.quit()
            SOUNDS_ENABLED = True
            _log(f"Audio Jack OK (driver {driver.upper()} on jack output)")
        except Exception as exc:
            SOUNDS_ENABLED = False
            _log(f"pygame.mixer {driver.upper()} failed: {exc} — sounds disabled.")


def set_sounds_dir(path):
    """Set the directory from which WAV files are loaded."""
    global _sounds_dir
    _sounds_dir = os.fspath(path)


def _ensure_mixer():
    global _mixer_ready

    if _mixer_ready:
        return True
    try:
        pygame.mixer.pre_init(44100, -16, 1, 1024)
        pygame.mixer.init()
        _mixer_ready = True
        return True
    except Exception as exc:
        _log(f"{_color('YELLOW')}pygame.mixer init failed: {exc}{_color('RESET')}")
        return False


def is_enabled():
    """Return the global user audio switch shared across processes."""
    try:
        with open(AUDIO_ENABLED_STATE_FILE, encoding="utf-8") as handle:
            return handle.read().strip() != "0"
    except FileNotFoundError:
        return True
    except OSError:
        # Fail-open: an unavailable state file must never silently remove
        # eclipse timing announcements.
        return True


def set_enabled(enabled):
    """Set the global user audio switch shared across processes."""
    value = "1" if bool(enabled) else "0"
    tmp_path = (
        f"{AUDIO_ENABLED_STATE_FILE}."
        f"{os.getpid()}.{threading.get_ident()}.tmp"
    )

    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(value)

        os.replace(tmp_path, AUDIO_ENABLED_STATE_FILE)
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def get_volume():
    """Return the shared Pi/browser volume in the normalized 0..1 range."""
    try:
        with open(AUDIO_VOLUME_STATE_FILE, encoding="utf-8") as handle:
            value = float(handle.read().strip())
    except (FileNotFoundError, OSError, TypeError, ValueError):
        return DEFAULT_VOLUME
    return min(1.0, max(0.0, value))


def set_volume(volume):
    """Persist the normalized volume atomically for every audio process."""
    value = float(volume)
    if not 0.0 <= value <= 1.0:
        raise ValueError("volume must be between 0 and 1")

    tmp_path = (
        f"{AUDIO_VOLUME_STATE_FILE}."
        f"{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(f"{value:.6f}")
        os.replace(tmp_path, AUDIO_VOLUME_STATE_FILE)
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def play(filename, *, cancelled=None):
    """Play one WAV file synchronously, unless audio is disabled or stopped."""
    global _mixer_ready

    if (cancelled is not None and cancelled.is_set()) or not SOUNDS_ENABLED or pygame is None or not is_enabled():
        return
    path = os.path.join(_sounds_dir, filename)
    if not os.path.isfile(path):
        _log(f"WARNING {_color('YELLOW')}Sound file not found: {path}{_color('RESET')}")
        return

    with _pygame_lock:
        try:
            if cancelled is not None and cancelled.is_set():
                return
            if not _ensure_mixer():
                return
            pygame.mixer.music.load(path)
            pygame.mixer.music.set_volume(get_volume())
            pygame.mixer.music.play()
            _log(f"TRIGGER_AUDIO {filename}")
            while (pygame.mixer.music.get_busy() and not _stop_event.is_set()
                   and (cancelled is None or not cancelled.is_set())):
                time.sleep(0.1)
            if _stop_event.is_set() or (cancelled is not None and cancelled.is_set()):
                pygame.mixer.music.stop()
        except Exception as exc:
            _log(
                f"ERROR {_color('RED')}Audio error ({filename}) : "
                f"{exc}{_color('RESET')}"
            )
            _mixer_ready = False
            try:
                pygame.mixer.quit()
            except Exception:
                pass


def register_thread(th):
    """Register an audio thread to be joined during shutdown."""
    with _threads_lock:
        _threads.append(th)


def is_stopped():
    return _stop_event.is_set()


def wait_stop(timeout):
    return _stop_event.wait(timeout)


def shutdown(timeout=5.0):
    """Stop audio work and wait up to ``timeout`` seconds for its threads."""
    try:
        _stop_event.set()
        deadline = time.monotonic() + timeout
        with _threads_lock:
            threads = list(_threads)
        for thread in threads:
            if thread is threading.current_thread() or not thread.is_alive():
                continue
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)

        if pygame is not None and _mixer_ready:
            with _pygame_lock:
                try:
                    pygame.mixer.music.stop()
                except Exception:
                    pass
    except Exception:
        pass
