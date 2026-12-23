import json
from pathlib import Path
import zipfile

from backend.system_maintenance import validate_release_zip
from scripts import build_release_package


def _fake_repo(tmp_path):
    root = tmp_path / "repo"
    for directory in build_release_package.COPY_TREES:
        if directory == "jubier_files":
            continue
        (root / directory).mkdir(parents=True, exist_ok=True)

    for name in build_release_package.SONY_SOURCE_FILES:
        source = root / "native/sony_sdk" / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("test source\n", encoding="utf-8")
    (root / "install/build_sony_runtime.py").write_text("print('build')\n", encoding="utf-8")
    # Local compiler and SDK output must not leak even outside a Git checkout.
    output = root / "native/sony_sdk/build-native/sony-sdk-bridge"
    output.parent.mkdir()
    output.write_bytes(b"do not distribute")
    (output.parent / "libCr_Core.so").write_bytes(b"proprietary")

    (root / "backend" / "runtime_daemon.py").write_text(
        "print('runtime')\n",
        encoding="utf-8",
    )
    (root / "services" / "__init__.py").write_text("", encoding="utf-8")
    (root / "plugins" / "__init__.py").write_text("", encoding="utf-8")
    (root / "scripts").mkdir()
    for script_name in build_release_package.RUNTIME_SCRIPTS:
        (root / "scripts" / script_name).write_text(
            "print('runtime')\n",
            encoding="utf-8",
        )
    (root / "scripts" / "measure_camera_wakeup.py").write_text(
        "print('dev only')\n",
        encoding="utf-8",
    )
    (root / "configs" / "photo_cfg").mkdir()
    (root / "configs" / "photo_cfg" / "photo_default.json").write_text(
        "{}\n",
        encoding="utf-8",
    )
    (root / "Sounds" / "contact.wav").write_bytes(b"RIFF")
    # Product characterization fixtures exercise the required ZIP paths.
    for relative in (
        "configs/camera_profiles/nikon_nikon_dsc_d850_8769b3e7.json",
        "configs/camera_timing/nikon_nikon_dsc_d850_8769b3e7.json",
        "configs/camera_timing/nikon_d850.json",
        "configs/camera_profiles/sony_sony_alpha_a6600_pc_control_842dd38c.json",
        "configs/camera_timing/sony_sony_alpha_a6600_pc_control_842dd38c.json",
        "configs/camera_profiles/sony_sony_ilce_7m5_pc_control_f5c04507.json",
        "configs/camera_timing/sony_sony_ilce_7m5_pc_control_f5c04507.json",
        "configs/camera_timing/sony_ilce_7m5.json",
        "configs/sony_wifi_references/models/99b98b54c1e0b383068925800387faede366bf32f6a80a5257ebf4b665b97f39.json",
    ):
        source = root / relative
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"{}")
    (root / "install" / "solartrigger-release-update").write_text(
        "#!/bin/sh\n",
        encoding="utf-8",
    )
    (root / "install" / "install_zwo_eaf_hid.sh").write_text(
        "#!/bin/bash\nexit 0\n",
        encoding="utf-8",
    )
    (root / "data" / "sample.dat").write_text("data\n", encoding="utf-8")
    (root / "vendor" / "README").write_text("vendor\n", encoding="utf-8")

    flask = root / "flask_app"
    (flask / "templates").mkdir(parents=True)
    (flask / "static" / "js").mkdir(parents=True)
    (flask / "static" / "css").mkdir(parents=True)
    (flask / "app.py").write_text("app = object()\n", encoding="utf-8")
    (flask / "templates" / "index.html").write_text(
        "<html></html>\n",
        encoding="utf-8",
    )
    (flask / "static" / "js" / "solartrigger.js").write_text(
        "console.log('ok');\n",
        encoding="utf-8",
    )
    (flask / "static" / "css" / "solartrigger.css").write_text(
        "body{}\n",
        encoding="utf-8",
    )
    (flask / "static" / "SolarTrigger_icon.png").write_bytes(b"test icon")
    return root


def test_build_release_package_matches_runtime_layout(tmp_path):
    root = _fake_repo(tmp_path)
    output = tmp_path / "solartrigger-1.2.zip"

    result = build_release_package.build_release(
        root,
        output,
        "1.2",
        build_commit="c" * 40,
    )

    assert result == output.resolve()
    manifest = validate_release_zip(output)
    assert manifest["version"] == "1.2"
    assert manifest["build_commit"] == "c" * 40

    with zipfile.ZipFile(output) as archive:
        names = set(archive.namelist())
        assert "payload/app.py" in names
        assert "payload/wsgi.py" in names
        assert "payload/templates/index.html" in names
        assert "payload/static/js/solartrigger.js" in names
        assert archive.read("payload/static/SolarTrigger_icon.png") == b"test icon"
        assert "payload/static/sounds/contact.wav" in names
        for relative in (
            "configs/camera_profiles/nikon_nikon_dsc_d850_8769b3e7.json",
            "configs/camera_timing/nikon_nikon_dsc_d850_8769b3e7.json",
            "configs/camera_timing/nikon_d850.json",
            "configs/camera_profiles/sony_sony_alpha_a6600_pc_control_842dd38c.json",
            "configs/camera_timing/sony_sony_alpha_a6600_pc_control_842dd38c.json",
            "configs/camera_profiles/sony_sony_ilce_7m5_pc_control_f5c04507.json",
            "configs/camera_timing/sony_sony_ilce_7m5_pc_control_f5c04507.json",
            "configs/camera_timing/sony_ilce_7m5.json",
            "configs/sony_wifi_references/models/99b98b54c1e0b383068925800387faede366bf32f6a80a5257ebf4b665b97f39.json",
        ):
            assert archive.read("payload/" + relative) == (root / relative).read_bytes()
        assert "payload/BUILD_COMMIT" in names
        assert "payload/flask_app/app.py" not in names
        assert "payload/scripts/measure_camera_wakeup.py" not in names
        assert "payload/jubier_files/" not in names
        assert "payload/native/sony_sdk/src/bridge.cpp" in names
        assert "payload/install/build_sony_runtime.py" in names
        assert not any("build-native/" in name or "libCr_Core.so" in name for name in names)

        stored = json.loads(archive.read("manifest.json"))
        assert stored["schema_version"] == 2
        assert stored["files"]["app.py"]["size"] > 0


def test_build_release_rejects_unsafe_version(tmp_path):
    root = _fake_repo(tmp_path)

    try:
        build_release_package.build_release(
            root,
            tmp_path / "bad.zip",
            "../bad",
        )
    except ValueError as exc:
        assert "version" in str(exc)
    else:
        raise AssertionError("unsafe version was accepted")



def test_build_release_excludes_untracked_local_files(tmp_path, monkeypatch):
    root = _fake_repo(tmp_path)
    local_only = root / "configs" / "rig" / "default.json"
    local_only.parent.mkdir(parents=True)
    local_only.write_text('{"local": true}\n', encoding="utf-8")

    tracked = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path != local_only
    }
    monkeypatch.setattr(
        build_release_package,
        "_git_tracked_files",
        lambda _root: tracked,
    )

    output = tmp_path / "solartrigger-1.3.zip"
    build_release_package.build_release(
        root,
        output,
        "1.3",
        build_commit="d" * 40,
    )

    with zipfile.ZipFile(output) as archive:
        assert "payload/configs/rig/default.json" not in archive.namelist()


def test_real_update_package_embeds_validation_persistence_helper(tmp_path):
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "solartrigger-update-1.0.1.zip"

    build_release_package.build_release(
        root,
        output,
        "1.0.1",
        build_commit="e" * 40,
    )

    with zipfile.ZipFile(output) as archive:
        helper = archive.read(
            "payload/install/solartrigger-release-update"
        ).decode("utf-8")
        runtime_paths = archive.read(
            "payload/backend/runtime_paths.py"
        ).decode("utf-8")

    assert (
        'validation_dir="$SHARED_CAMERA_CHARACTERIZATION/validation"'
        in helper
    )
    assert (
        'CAMERA_VALIDATION_DIR = CAMERA_CHARACTERIZATION_DIR / "validation"'
        in runtime_paths
    )


def test_build_release_rejects_missing_application_icon(tmp_path):
    root = _fake_repo(tmp_path)
    (root / "flask_app/static/SolarTrigger_icon.png").unlink()
    output = tmp_path / "missing-icon.zip"
    try:
        build_release_package.build_release(root, output, "1.2")
    except FileNotFoundError as exc:
        assert "static/SolarTrigger_icon.png" in str(exc)
    else:
        raise AssertionError("release without its application icon was accepted")
    assert not output.exists()
