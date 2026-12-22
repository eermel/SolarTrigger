from tests.frontend_source import frontend_source
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX = frontend_source()
APP = (ROOT / "flask_app/app.py").read_text(encoding="utf-8")
HELPER = (
    ROOT / "install" / "solartrigger-release-update"
).read_text(encoding="utf-8")


def test_devices_panel_has_vertical_spacing():
    assert ".devices-section {" in INDEX
    assert "flex-direction: column;" in INDEX
    assert "gap: 12px;" in INDEX


def test_devices_refresh_and_reset_use_shared_button_height():
    assert "--btn-h:     30px;" in INDEX
    assert ".btn {" in INDEX
    assert "height: var(--btn-h); min-height: var(--btn-h);" in INDEX

    assert "#devices-rescan," in INDEX
    assert "#erase-persistent-data-reboot {" in INDEX
    assert "padding: 0 10px;" in INDEX
    assert "font-size: 11px;" in INDEX


def test_devices_has_destructive_persistent_reset_button():
    assert 'id="erase-persistent-data-reboot"' in INDEX
    assert "Clear eclipse data &amp; reboot" in INDEX
    assert 'onclick="erasePersistentDataAndReboot()"' in INDEX


def test_reset_requires_confirmation():
    assert "function erasePersistentDataAndReboot()" in INDEX
    assert "confirm(" in INDEX
    assert "RESET ECLIPSE DATA" in INDEX
    assert "REBOOT" in INDEX


def test_backend_has_reset_and_reboot_endpoint():
    assert '@app.route("/api/system/erase-persistent-data-and-reboot"' in APP
    assert '"reset-eclipse-reboot"' in APP
    assert "RELEASE_HELPER" in APP
    assert '["sudo", "-n", "/usr/bin/systemctl", "reboot"]' not in APP


def test_reset_targets_only_shared_application_var_in_root_helper():
    assert 'reset_persistent_data_and_reboot()' in HELPER
    assert '[[ "$SHARED_VAR" == "$BASE/var" ]]' in HELPER
    assert '("circumstances", "photo_cfg", "camera_cfg", "exposure_opt", "sequence")' in HELPER
    assert "shutil.rmtree" not in HELPER.split("<<'PYRESET'", 1)[1].split("\nPYRESET", 1)[0]
    assert 'TRIGGER_DIR / "configs" / "rig"' not in APP
    assert 'path.name == "dryrun_short.json"' not in APP


def test_cleanup_preserves_characterizations_and_unrelated_state(tmp_path):
    import json
    import subprocess
    import sys

    root = tmp_path / "var"
    def put(name, value="keep"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        return path

    deleted = [put(f"generated/{name}/test.json")
               for name in ("circumstances", "photo_cfg", "camera_cfg", "exposure_opt", "sequence")]
    deleted.extend([put("generated/todayeclipse.json"), put("state/trigger_state.json"),
                    put("state/trigger_inputs/" + "a" * 32 + "/photo.json")])
    kept = [put(name) for name in (
        "generated/camera_profiles/model.json", "generated/camera_timing/model.json",
        "generated/camera_characterization/validation/result.json",
        "state/sony_cameras/registry.json", "generated/rig/rig.json",
        "tls/key.pem", "generated/unknown/file.json", "generated/sequence/notes.txt",
        "logs/rig_traces.jsonl")]
    outside = tmp_path / "outside.json"
    outside.write_text("untouched")
    (root / "generated/circumstances/link.json").symlink_to(outside)
    state = put("state/state.json", json.dumps({
        "eclipse": {}, "circumstances": {}, "capture": {}, "camera_config_file": "a",
        "gps": {"synced": True}, "ui_config": {"logs_visible": False},
    }))
    logs = put("logs/logs_buffer.jsonl", '\n'.join(json.dumps({"source": source})
               for source in ("trigger", "debug", "calculator", "exposure_opt", "gps_sync", "system")) + '\n')
    program = HELPER.split("<<'PYRESET'\n", 1)[1].split("\nPYRESET", 1)[0]
    subprocess.run([sys.executable, "-c", program, str(root)], check=True)
    assert all(not path.exists() for path in deleted)
    assert all(path.read_text() == "keep" for path in kept)
    assert outside.read_text() == "untouched"
    assert (root / "generated/circumstances/link.json").is_symlink()
    assert json.loads(state.read_text()) == {"gps": {"synced": True}, "ui_config": {"logs_visible": False}}
    assert [json.loads(line)["source"] for line in logs.read_text().splitlines()] == ["gps_sync", "system"]


def test_cleanup_refuses_redirected_generated_directory(tmp_path):
    import subprocess
    import sys

    root = tmp_path / "var"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "todayeclipse.json").write_text("keep")
    (root / "generated").symlink_to(outside, target_is_directory=True)
    program = HELPER.split("<<'PYRESET'\n", 1)[1].split("\nPYRESET", 1)[0]
    result = subprocess.run([sys.executable, "-c", program, str(root)], capture_output=True)
    assert result.returncode != 0
    assert (outside / "todayeclipse.json").read_text() == "keep"
