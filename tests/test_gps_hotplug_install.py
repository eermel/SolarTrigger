"""Regression contract for the USB GPS system migration (no physical GPS in CI)."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "install" / "install_gps_hotplug.sh"


def test_hotplug_helper_uses_debian_device_lifecycle_and_no_static_device():
    source = HELPER.read_text()
    assert 'DEVICES=""' in source
    assert 'USBAUTO="true"' in source
    assert 'DEVICES="/dev/gps0"' not in source
    rules = source.split("<<'UDEVRULE'\n", 1)[1].split("\nUDEVRULE", 1)[0]
    assert 'ATTRS{idVendor}=="067b", ATTRS{idProduct}=="23a3"' in rules
    assert 'SYMLINK+="gps0"' in rules
    assert 'TAG+="systemd"' in rules
    assert 'ENV{SYSTEMD_WANTS}+="gpsdctl@%k.service"' in rules
    assert 'gpsd.service' not in rules
    assert 'RUN+=' not in rules


def test_repair_registers_already_connected_receiver_without_waiting_for_a_fix():
    source = HELPER.read_text()
    assert 'systemctl enable --now gpsd.socket' in source
    assert source.index('systemctl stop gpsd.service') < source.index('udevadm trigger --action=add "$tty"')
    assert source.index('udevadm settle --timeout=15') < source.index('systemctl restart "gpsdctl@$receiver.service"')
    assert '[[ "$(cat "$parent/idVendor")" == 067b && "$(cat "$parent/idProduct")" == 23a3 ]]' in source
    assert 'timeout 10s gpspipe -w -n 2' in source
    assert 'GPS USB is present but not registered' in source
    assert 'No GPS USB connected' in source


def test_installer_and_deploy_include_same_repair_helper():
    installer = (ROOT / "install/install_solareclipse.sh").read_text()
    deploy = (ROOT / "tools/deploy-prod.sh").read_text()
    builder = (ROOT / "tools/build_fresh_install_package.py").read_text()
    assert 'bash "$SCRIPT_DIR/install_gps_hotplug.sh"' in installer
    assert 'DEVICES="/dev/gps0"' not in installer
    assert '"$SRC/install/install_gps_hotplug.sh"' in deploy
    assert '"$DST_HOST:$DST/install/install_gps_hotplug.sh"' in deploy
    assert '"install/install_gps_hotplug.sh"' in builder
    for script in (HELPER, ROOT / "install/install_solareclipse.sh", ROOT / "tools/deploy-prod.sh"):
        subprocess.run(["bash", "-n", str(script)], check=True)
