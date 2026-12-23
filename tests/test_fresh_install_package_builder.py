from pathlib import Path
import subprocess
import zipfile

from tools import build_fresh_install_package


ROOT = Path(__file__).resolve().parents[1]


def test_fresh_install_zip_embeds_validation_persistence_layout(tmp_path):
    output = tmp_path / "solartrigger-install-1.0.0.zip"

    build_fresh_install_package.build_fresh_install(
        ROOT,
        output,
        "1.0.0",
        build_commit="f" * 40,
    )

    prefix = "SolarTrigger-1.0.0/"
    with zipfile.ZipFile(output) as archive:
        names = archive.namelist()
        assert prefix + "native/sony_sdk/src/bridge.cpp" in names
        assert prefix + "install/build_sony_runtime.py" in names
        assert prefix + "install/prepare_sony_sdk.py" in names
        assert archive.read(prefix + "flask_app/static/SolarTrigger_icon.png") == (
            ROOT / "flask_app/static/SolarTrigger_icon.png"
        ).read_bytes()
        assert not any("build-native/" in name or "build-mock/" in name or "libCr_Core.so" in name for name in names)
        installer = archive.read(
            prefix + "install/install_solareclipse.sh"
        ).decode("utf-8")
        helper = archive.read(
            prefix + "install/solartrigger-release-update"
        ).decode("utf-8")
        runtime_paths = archive.read(
            prefix + "backend/runtime_paths.py"
        ).decode("utf-8")

    assert (
        '"$VAR_DIR/generated/camera_characterization/validation"'
        in installer
    )
    assert (
        'validation_dir="$SHARED_CAMERA_CHARACTERIZATION/validation"'
        in helper
    )
    assert (
        'CAMERA_VALIDATION_DIR = CAMERA_CHARACTERIZATION_DIR / "validation"'
        in runtime_paths
    )

def test_fresh_installer_copies_root_level_static_assets_without_losing_audio(tmp_path):
    package = tmp_path / "package"
    app = tmp_path / "release"
    flask = package / "flask_app"
    for path in ("templates", "static/js", "static/css", "static/images"):
        (flask / path).mkdir(parents=True)
    (flask / "app.py").write_text("app = None")
    (flask / "templates/index.html").write_text("<html></html>")
    (flask / "static/SolarTrigger_icon.png").write_bytes(b"icon")
    (flask / "static/images/example.png").write_bytes(b"other image")
    (app / "templates").mkdir(parents=True)
    (app / "static/sounds").mkdir(parents=True)
    (app / "static/sounds/contact.wav").write_bytes(b"existing audio")
    installer = (ROOT / "install/install_solareclipse.sh").read_text()
    block = installer.split("# Application Flask, template principal et assets frontend.", 1)[1]
    block = block.split("# Métadonnée logicielle unique", 1)[0]
    script = (
        'set -e\nPACKAGE_DIR="$1"\nAPP_DIR="$2"\n'
        'success() { :; }\nerror() { echo "$1" >&2; exit 1; }\n'
        + block
    )

    subprocess.run(["bash", "-c", script, "installer-test", str(package), str(app)], check=True)
    assert (app / "static/SolarTrigger_icon.png").read_bytes() == b"icon"
    assert (app / "static/images/example.png").read_bytes() == b"other image"
    assert (app / "static/sounds/contact.wav").read_bytes() == b"existing audio"

    # A missing icon in a malformed package must stop the installation,
    # even if a stale icon already happens to exist at the destination.
    (flask / "static/SolarTrigger_icon.png").unlink()
    result = subprocess.run(
        ["bash", "-c", script, "installer-test", str(package), str(app)],
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "Incomplete Flask runtime" in result.stderr
