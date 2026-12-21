#!/usr/bin/env bash
# Install or repair the GPS USB hot-plug configuration on a SolarTrigger Pi.
# Run as root only when no eclipse sequence or GPS sync is active.
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
    echo "ERROR: run as root (sudo)." >&2
    exit 1
fi

# Debian's packaged unit binds gpsdctl to the actual tty device. It adds
# the device on arrival and removes it when the device unit disappears.
# Fail before modifying configuration if that mechanism is unavailable.
command -v gpsdctl >/dev/null
command -v gpspipe >/dev/null
systemctl cat gpsdctl@.service >/dev/null
systemctl cat gpsd.socket >/dev/null

config=/etc/default/gpsd
rule=/etc/udev/rules.d/99-gps-bu353n5.rules

# Retain the original installation configuration for manual rollback.
for file in "$config" "$rule"; do
    if [[ -f "$file" && ! -e "$file.solartrigger-before-hotplug" ]]; then
        cp -a -- "$file" "$file.solartrigger-before-hotplug"
    fi
done

# No static device: gpsd can start without the receiver, and must not open
# /dev/gps0 a second time alongside /dev/ttyUSBn registered by gpsdctl.
cat > "$config" <<'GPSD'
START_DAEMON="true"
GPSD_OPTIONS="-n"
DEVICES=""
USBAUTO="true"
GPSD_SOCKET="/run/gpsd.sock"
GPSD

cat > "$rule" <<'UDEVRULE'
# SolarTrigger GlobalSat BU-353N5 (Prolific 067b:23a3)
ACTION=="add", SUBSYSTEM=="tty", ATTRS{idVendor}=="067b", ATTRS{idProduct}=="23a3", \
    SYMLINK+="gps0", TAG+="systemd", ENV{SYSTEMD_WANTS}+="gpsdctl@%k.service"
UDEVRULE

chmod 0644 "$config" "$rule"
udevadm control --reload-rules

# Migrate the live daemon from static /dev/gps0 to dynamic registration.
# This is a one-time installer operation, not a hot-plug operation.
systemctl disable gpsd.service
systemctl enable --now gpsd.socket
systemctl stop gpsd.service

# Replay only the identified receiver, never mount/console tty ports.
# Walk the USB parent hierarchy just as udev ATTRS does.
receivers=()
for tty in /sys/class/tty/ttyUSB*; do
    [[ -e "$tty" ]] || continue
    parent="$(readlink -f "$tty")"
    while [[ "$parent" == /sys/* ]]; do
        if [[ -r "$parent/idVendor" && -r "$parent/idProduct" ]]; then
            if [[ "$(cat "$parent/idVendor")" == 067b && "$(cat "$parent/idProduct")" == 23a3 ]]; then
                receivers+=("${tty##*/}")
                udevadm trigger --action=add "$tty"
            fi
            break
        fi
        parent="$(dirname "$parent")"
    done
done
udevadm settle --timeout=15

# SYSTEMD_WANTS is acted on when the device first becomes active, so replay
# alone is not enough on an already-connected receiver after migration.
for receiver in "${receivers[@]}"; do
    [[ -c "/dev/$receiver" ]] || continue
    systemctl restart "gpsdctl@$receiver.service"
done

# Verify registration, without requiring satellite reception or a GPS fix.
# gpspipe starts with VERSION and DEVICES; an empty device list is a failure.
if [[ -e /dev/gps0 ]]; then
    receiver_path="$(readlink -f /dev/gps0)"
    if ! reports="$(timeout 10s gpspipe -w -n 2)" ||
       ! grep -Fq "\"path\":\"$receiver_path\"" <<< "$reports"; then
        echo "ERROR: GPS USB is present but not registered with gpsd: $receiver_path" >&2
        exit 1
    fi
    echo "GPS USB registered: $receiver_path"
else
    echo "No GPS USB connected; registration will occur on hot-plug."
fi

echo "GPS hot-plug configured. Smartphone synchronization is unchanged."
