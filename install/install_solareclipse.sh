#!/bin/bash
# ============================================================
#   SolarEclipse — Script d'installation complet
#   Raspberry Pi 3B / Raspberry Pi OS (Debian Bookworm)
#   Version : 6.1.0
# ============================================================
#
#   Usage :
#     chmod +x install_solareclipse.sh
#     sudo ./install_solareclipse.sh
#
#   Ce script installe et configure :
#     0. Mise à jour système
#     1. Renommage machine + mDNS (accès HTTPS via <hostname>.local)
#     2. Réseau WiFi local (navigateurs iPad/iPhone/PC et Sony Wi-Fi compatibles)
#        Hotspot Pi recommandé pour le mode terrain avec GPS smartphone hors ligne.
#     3. Dépendances système (Python, gphoto2, pygame, gpsd...)
#     3b. libgphoto2 2.5.34 compilée (support Sony A7V / ILCE-7M5)
#     3c. SDK ZWO EAF pour focuseur (optionnel, depuis vendor/eaf_sdk/)
#     3d. SDK Sony Camera Remote (optional, local licensed archive)
#     4. Scripts SolarEclipse + backend/services/plugins
#     5. Flask + Nginx + gunicorn/gthread (HTTPS local + WebSocket)
#     6. GPS (USB gpsd/chrony + source smartphone via navigateur HTTPS)
#     7. Scripts raccourcis ~/bin/
# ============================================================

set -e

# ── Couleurs ──────────────────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[1;36m'
NC='\033[0m'

info()    { echo -e "${BLUE}[INFO]${NC}    $1"; }
success() { echo -e "${GREEN}[OK]${NC}      $1"; }
warning() { echo -e "${YELLOW}[WARN]${NC}    $1"; }
error()   { echo -e "${RED}[ERROR]${NC}  $1"; exit 1; }
step()    { echo -e "\n${CYAN}══════════════════════════════════════════════════${NC}"
            echo -e "${CYAN}  $1${NC}"
            echo -e "${CYAN}══════════════════════════════════════════════════${NC}"; }

# ── Vérification root ─────────────────────────────────────────────────────────
if [ "$(id -u)" -ne 0 ]; then
    error "This script must be run as root: sudo ./install_solareclipse.sh"
fi

CURRENT_USER=${SUDO_USER:-$USER}
USER_HOME=$(eval echo "~$CURRENT_USER")
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PACKAGE_DIR="$(dirname "$SCRIPT_DIR")"   # dossier parent = solareclipse_package/
source "$SCRIPT_DIR/datasets_sync.sh"

BUILD_COMMIT=""

if command -v git >/dev/null 2>&1; then
    BUILD_COMMIT=$(git -C "$PACKAGE_DIR" rev-parse HEAD 2>/dev/null || true)
fi

if [ -z "$BUILD_COMMIT" ] && [ -f "$PACKAGE_DIR/BUILD_COMMIT" ]; then
    BUILD_COMMIT=$(tr -d '[:space:]' < "$PACKAGE_DIR/BUILD_COMMIT")
fi

# ── Layout versionné + données partagées ─────────────────────────────────────
# solar-eclipse-trigger-prod est TOUJOURS le symlink actif. Les releases sont
# immuables ; var/ et venv/ survivent aux updates et aux rollbacks.
INSTALL_BASE="$USER_HOME/solartrigger"
RELEASES_DIR="$INSTALL_BASE/releases"
ACTIVE_LINK="$USER_HOME/solar-eclipse-trigger-prod"
VAR_DIR="$INSTALL_BASE/var"
VENV_DIR="$INSTALL_BASE/venv"

if [ -n "$BUILD_COMMIT" ]; then
    INITIAL_RELEASE_VERSION="bootstrap-${BUILD_COMMIT:0:12}"
else
    INITIAL_RELEASE_VERSION="bootstrap-$(date -u +%Y%m%d-%H%M%S)"
fi

RELEASE_DIR="$RELEASES_DIR/$INITIAL_RELEASE_VERSION"
APP_DIR="$ACTIVE_LINK"
SCRIPTS_DIR="$APP_DIR/scripts"
CONFIGS_DIR="$APP_DIR/configs"
SOUNDS_DIR="$APP_DIR/Sounds"

DOMAIN="eclipse.local"
FLASK_PORT=5000

echo -e "${CYAN}"
echo "  ╔════════════════════════════════════════════════════╗"
echo "  ║   SolarEclipse — Raspberry Pi Installation      ║"
echo "  ║   User: $CURRENT_USER"
echo "  ╚════════════════════════════════════════════════════╝"
echo -e "${NC}"
info "Package directory    : $PACKAGE_DIR"
info "Application directory: $APP_DIR"
echo ""

# ════════════════════════════════════════════════════════════
# STEP 0 — System update
# ════════════════════════════════════════════════════════════
step "STEP 0 — System update"
apt update && apt upgrade -y
apt autoremove -y
success "System updated."

# ════════════════════════════════════════════════════════════
# ÉTAPE 1 — Renommage de la machine + mDNS
# ════════════════════════════════════════════════════════════
step "STEP 1 — Hostname"
DEFAULT_HOSTNAME="solareclipse"
REBOOT_NEEDED=false

read -p "Rename the machine? (y/n) [default: y]: " RENAME_HOSTNAME
RENAME_HOSTNAME=${RENAME_HOSTNAME:-y}
if [ "$RENAME_HOSTNAME" = "y" ]; then
    read -p "New hostname [$DEFAULT_HOSTNAME] : " NEW_HOSTNAME
    NEW_HOSTNAME=${NEW_HOSTNAME:-$DEFAULT_HOSTNAME}
    CURRENT_HOSTNAME=$(hostname)
    if [ "$NEW_HOSTNAME" != "$CURRENT_HOSTNAME" ]; then
        hostnamectl set-hostname "$NEW_HOSTNAME"
        echo "$NEW_HOSTNAME" | tee /etc/hostname > /dev/null
        if grep -q "^127\.0\.1\.1" /etc/hosts; then
            sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t$NEW_HOSTNAME/" /etc/hosts
        else
            echo -e "127.0.1.1\t$NEW_HOSTNAME" >> /etc/hosts
        fi
        REBOOT_NEEDED=true
        success "Machine renamed to '$NEW_HOSTNAME'."
    else
        success "Nom '$NEW_HOSTNAME' already set; no reboot required."
    fi
else
    NEW_HOSTNAME=$(hostname)
    info "Hostname unchanged: $NEW_HOSTNAME"
fi

# mDNS — permet l'accès http://<hostname>.local depuis l'iPhone sans IP fixe
apt install -y avahi-daemon 2>/dev/null || true
systemctl enable avahi-daemon
systemctl start avahi-daemon
success "mDNS enabled → portal hostname: $NEW_HOSTNAME.local"

# ════════════════════════════════════════════════════════════
# STEP 2 — WiFi hotspot Pi (optionnel)
# ════════════════════════════════════════════════════════════
step "STEP 2 — WiFi hotspot"
echo ""
echo -e "  ${YELLOW}Note:${NC} Two field network modes are supported:"
echo -e "  - Pi hotspot: offline local control network for iPad/iPhone/PC and compatible Sony Wi-Fi cameras."
echo -e "    Recommended offline mode when using smartphone GPS through the HTTPS portal, if available on the device."
echo -e "  - External LAN/router: connect the Pi and all Wi-Fi clients to the same local network."
echo -e "  Use Ethernet for Internet access during installation and system updates."
echo ""
read -p "Configure a WiFi hotspot on the Pi? (y/n) [default: n]: " SETUP_HOTSPOT
WIFI_SSID="(not configured)"
WIFI_PASS="(not configured)"

if [ "$SETUP_HOTSPOT" = "y" ]; then
    # Configurer le pays WiFi
    DEFAULT_COUNTRY="FR"
    read -p "WiFi country code [$DEFAULT_COUNTRY] : " WIFI_COUNTRY
    WIFI_COUNTRY=${WIFI_COUNTRY:-$DEFAULT_COUNTRY}
    raspi-config nonint do_wifi_country "$WIFI_COUNTRY" 2>/dev/null || true
    iw reg set "$WIFI_COUNTRY" 2>/dev/null || true
    success "WiFi country configured: $WIFI_COUNTRY"

    DEFAULT_SSID="solareclipse"
    read -p "WiFi hotspot SSID [$DEFAULT_SSID] : " WIFI_SSID
    WIFI_SSID=${WIFI_SSID:-$DEFAULT_SSID}

    DEFAULT_PASS="solareclipse"
    while true; do
        read -p "WiFi password [$DEFAULT_PASS] : " WIFI_PASS
        WIFI_PASS=${WIFI_PASS:-$DEFAULT_PASS}
        if [ ${#WIFI_PASS} -ge 8 ] && [ ${#WIFI_PASS} -le 63 ]; then
            break
        else
            echo -e "  ${RED}[ERROR]${NC}  WPA2 password must be between 8 and 63 characters (current: ${#WIFI_PASS})."
        fi
    done

    # ── Installer hostapd + dnsmasq (méthode fiable sur Pi OS Bookworm) ────────
    # NetworkManager en mode AP bug systématiquement avec 802.1X sur wlan0.
    # hostapd + dnsmasq est la méthode native recommandée sur Raspberry Pi.
    apt install -y hostapd dnsmasq

    # Désactiver la gestion de wlan0 par NetworkManager (évite les conflits)
    cat > /etc/NetworkManager/conf.d/99-unmanaged-wlan0.conf <<EOF
[keyfile]
unmanaged-devices=interface-name:wlan0
EOF
    systemctl reload NetworkManager 2>/dev/null || true

    # Adresse IP statique pour wlan0 via systemd-networkd
    # dhcpcd n'est pas installé sur Pi OS Bookworm Lite — on utilise systemd-networkd
    cat > /etc/systemd/network/10-wlan0-static.network <<EOF
[Match]
Name=wlan0

[Network]
Address=192.168.50.1/24
ConfigureWithoutCarrier=yes
EOF
    systemctl enable systemd-networkd
    systemctl restart systemd-networkd
    # Appliquer immédiatement sans redémarrer
    ip addr flush dev wlan0 2>/dev/null || true
    ip addr add 192.168.50.1/24 dev wlan0 2>/dev/null || true
    ip link set wlan0 up 2>/dev/null || true

    # Configuration hostapd
    cat > /etc/hostapd/hostapd.conf <<EOF
interface=wlan0
driver=nl80211
ssid=$WIFI_SSID
hw_mode=g
channel=6
wmm_enabled=0
macaddr_acl=0
auth_algs=1
ignore_broadcast_ssid=0
wpa=2
wpa_passphrase=$WIFI_PASS
wpa_key_mgmt=WPA-PSK
wpa_pairwise=TKIP
rsn_pairwise=CCMP
country_code=$WIFI_COUNTRY
EOF
    # Pointer hostapd vers sa config
    sed -i 's|^#\?DAEMON_CONF=.*|DAEMON_CONF="/etc/hostapd/hostapd.conf"|' /etc/default/hostapd

    # Configuration dnsmasq — DHCP sur wlan0 uniquement
    # Sauvegarder l'original si pas déjà fait
    [ -f /etc/dnsmasq.conf.orig ] || cp /etc/dnsmasq.conf /etc/dnsmasq.conf.orig
    cat > /etc/dnsmasq.d/solareclipse-hotspot.conf <<EOF
interface=wlan0
dhcp-range=192.168.50.10,192.168.50.50,255.255.255.0,24h
domain=local
address=/solareclipse.local/192.168.50.1
EOF

    # Activer et démarrer les services
    # hostapd est masqué par défaut sur Debian — unmask obligatoire avant enable
    systemctl unmask hostapd
    systemctl enable hostapd
    systemctl enable dnsmasq
    systemctl restart dnsmasq
    systemctl restart hostapd \
        && success "Hotspot '$WIFI_SSID' active (192.168.50.1)." \
        || {
            warning "hostapd did not start on first attempt (normal if wlan0 is not ready yet)."
            info "Reboot the Pi — the hotspot will start automatically at boot."
            info "For diagnostics: journalctl -u hostapd -n 30"
        }

    success "Hotspot '$WIFI_SSID' configured (password: $WIFI_PASS) — Pi IP: 192.168.50.1"
else
    info "Pi hotspot skipped — connect the Pi and browser/camera clients to the same external LAN."
fi

# ════════════════════════════════════════════════════════════
# ÉTAPE 3 — Dépendances système
# ════════════════════════════════════════════════════════════
step "STEP 3 — Install system dependencies"

apt install -y \
    python3 python3-pip python3-venv python3-dev \
    build-essential cmake pkg-config git libusb-1.0-0 libudev1 \
    gphoto2 libgphoto2-dev \
    screen curl wget \
    gpsd gpsd-clients chrony socat \
    nginx \
    openssl \
    usbutils \
    psmisc procps

apt install -y indi-bin indi-eqmod

# Optional third-party INDI package for ZWO astronomy hardware.
if apt-cache show indi-asi >/dev/null 2>&1; then
    apt install -y indi-asi
else
    warning "Package indi-asi is unavailable; ZWO EAF will keep the SDK fallback."
fi

success "System dependencies installed."

# Droits matériels du compte de service : série/INDI, audio local et USB.
for HARDWARE_GROUP in dialout audio video plugdev; do
    if ! getent group "$HARDWARE_GROUP" >/dev/null 2>&1; then
        continue
    fi
    if id -nG "$CURRENT_USER" | grep -qw "$HARDWARE_GROUP"; then
        success "User '$CURRENT_USER' already belongs to $HARDWARE_GROUP."
    else
        usermod -aG "$HARDWARE_GROUP" "$CURRENT_USER"
        success "User '$CURRENT_USER' added to $HARDWARE_GROUP."
        REBOOT_NEEDED=true
    fi
done

# ── Empêcher gvfsd de monter automatiquement la caméra (libère l'USB pour gphoto2)
info "Disabling GVFS automatic camera mounting..."
cat > /etc/udev/rules.d/90-camera-noautomount.rules << 'UDEVRULES'
# Empêche gvfsd-gphoto2 de prendre le contrôle des appareils photo USB
# afin que gphoto2 puisse accéder directement au device
ENV{ID_GPHOTO2}=="1", ENV{GVFS_IGNORE}="1"
UDEVRULES
udevadm control --reload-rules
success "Camera udev rule → GVFS_IGNORE=1"

# ════════════════════════════════════════════════════════════
# ÉTAPE 3b — libgphoto2 2.5.34 (support Sony A7V / ILCE-7M5)
# ════════════════════════════════════════════════════════════
# Le Sony A7V (annoncé fin 2025) n'est PAS reconnu par la libgphoto2 des dépôts
# apt (2.5.31). On compile la 2.5.34 depuis les sources officielles, installée
# dans /usr/local (prioritaire sur la version système). Sans cela, le plugin
# caméra Sony ne fonctionne pas. Les Nikon (D850...) marchent avec les deux.
step "STEP 3b — Build libgphoto2 from git (Sony A7V)"

GPHOTO_VERSION="2.5.34"
GPHOTO_SO="/usr/local/lib/libgphoto2.so"

# STEP 3b runs before the Python venv exists. Check camera support directly
# from native libgphoto2 tables instead of importing python-gphoto2.
local_a7v_supported() {
    local camlibs
    camlibs=$(find /usr/local/lib/libgphoto2 -maxdepth 1 -mindepth 1 -type d 2>/dev/null | sort -V | tail -1)
    [ -n "$camlibs" ] || return 1
    [ -x /usr/local/lib/libgphoto2/print-camera-list ] || return 1
    LD_LIBRARY_PATH=/usr/local/lib \
        CAMLIBS="$camlibs" \
        /usr/local/lib/libgphoto2/print-camera-list human-readable 2>/dev/null \
        | grep -q 'Sony ILCE-7M5 (PC Control)'
}

system_a7v_supported() {
    gphoto2 --list-cameras 2>/dev/null \
        | grep -q 'Sony ILCE-7M5 (PC Control)'
}

if [ -f "$GPHOTO_SO" ] && local_a7v_supported; then
    success "libgphoto2 with Sony A7V support already installed in /usr/local — step skipped."
else
    # Décision apt vs compilation, par NUMÉRO DE VERSION.
    # Le support du Sony A7V (ILCE-7M5) n'est présent qu'à partir d'une release
    # POSTÉRIEURE à 2.5.34 (aujourd'hui : uniquement dans le git). Donc :
    #   - si apt propose une version > 2.5.34  -> on installe via apt (simple, propre)
    #   - sinon                                -> on compile depuis git
    GPHOTO_THRESHOLD="2.5.34"   # latest release WITHOUT A7V support
    APT_VER=$(apt-cache policy libgphoto2-dev 2>/dev/null | awk '/Candidate:/ {print $2}' \
        | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)
    [ -z "$APT_VER" ] && APT_VER=$(apt-cache policy libgphoto2 2>/dev/null | awk '/Candidate:/ {print $2}' \
        | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)

    USE_APT="no"
    if [ -n "$APT_VER" ]; then
        # apt convient si sa version est STRICTEMENT supérieure au seuil
        NEWEST=$(printf '%s\n%s\n' "$APT_VER" "$GPHOTO_THRESHOLD" | sort -V | tail -1)
        if [ "$APT_VER" != "$GPHOTO_THRESHOLD" ] && [ "$NEWEST" = "$APT_VER" ]; then
            USE_APT="yes"
        fi
    fi

    if [ "$USE_APT" = "yes" ]; then
        info "apt provides libgphoto2 $APT_VER (> $GPHOTO_THRESHOLD) — installation via apt (pas de compilation)."
        apt install -y libgphoto2-dev libgphoto2-6 gphoto2
        # Verify the apt camera table natively; python-gphoto2 is installed later.
        if system_a7v_supported; then
            success "libgphoto2 $APT_VER (apt) installed — Sony A7V support CONFIRMED. No build required."
        else
            warning "libgphoto2 $APT_VER (apt) installed but A7V NOT detected — switching to git build."
            USE_APT="no"
        fi
    else
        [ -n "$APT_VER" ] && info "apt provides libgphoto2 $APT_VER (≤ $GPHOTO_THRESHOLD, without A7V) — build required."
    fi

    if [ "$USE_APT" = "yes" ]; then
        DO_GPHOTO="n"       # apt a suffi, on saute la compilation
    else
        read -p "Build libgphoto2 (git) for the Sony A7V? (~10-15 min) (y/n) [default: y]: " DO_GPHOTO
        DO_GPHOTO=${DO_GPHOTO:-y}
    fi
    if [ "$DO_GPHOTO" = "y" ]; then
        info "Installing build dependencies..."
        apt install -y \
            build-essential autoconf automake libtool pkg-config gettext \
            autopoint libltdl-dev libusb-1.0-0-dev libexif-dev libpopt-dev \
            libjpeg-dev libgd-dev git

        BUILD_DIR="/tmp/libgphoto2_build"
        rm -rf "$BUILD_DIR" && mkdir -p "$BUILD_DIR"
        cd "$BUILD_DIR"

        # IMPORTANT : le support du Sony A7V (ILCE-7M5) n'est PAS dans la release
        # tarball 2.5.34 — il a été ajouté dans le dépôt git APRÈS. On compile
        # donc depuis git (le git n'a pas de ./configure pré-généré : autoreconf).
        info "Cloning libgphoto2 git repository (Sony A7V support)..."
        if git clone --depth 1 https://github.com/gphoto/libgphoto2.git 2>/tmp/gphoto_clone.log; then
            cd libgphoto2
            info "Generating configure script (autoreconf)..."
            autoreconf -is >/tmp/gphoto_autoreconf.log 2>&1 \
                || error "autoreconf failed (see /tmp/gphoto_autoreconf.log)"
            info "Configuration..."
            ./configure --prefix=/usr/local >/tmp/gphoto_configure.log 2>&1 \
                || error "libgphoto2 configure failed (see /tmp/gphoto_configure.log)"
            info "Compilation (peut prendre 10-15 min sur Pi 3B)..."
            make -j"$(nproc)" >/tmp/gphoto_make.log 2>&1 \
                || error "libgphoto2 make failed (see /tmp/gphoto_make.log)"
            make install >/tmp/gphoto_install.log 2>&1 \
                || error "libgphoto2 make install failed (see /tmp/gphoto_install.log)"

            # Verify the freshly installed native camera table directly.
            # python-gphoto2 is installed only in STEP 5.
            ldconfig
            NEWVER=$(/usr/local/bin/gphoto2-config --version 2>/dev/null || true)
            if local_a7v_supported; then
                success "libgphoto2 $NEWVER built — Sony A7V (ILCE-7M5) support CONFIRMED."
                info "The Flask venv will use it through LD_LIBRARY_PATH (configured in step 5)."
            else
                warning "libgphoto2 built (version '$NEWVER') but A7V support is NOT confirmed."
                info "Check /tmp/gphoto_*.log — Nikon cameras still work."
            fi
        else
            warning "Failed to clone the libgphoto2 git repository — Sony is not supported."
            info "Check the internet connection (voir /tmp/gphoto_clone.log)."
        fi
        cd "$PACKAGE_DIR"
    elif [ "$USE_APT" = "yes" ]; then
        : # apt a déjà installé le support A7V ; rien à compiler (message déjà affiché)
    else
        info "libgphoto2 compilation skipped — Sony A7V will not be recognized."
        info "Nikon cameras (D850...) work with the system libgphoto2."
    fi
fi

# ════════════════════════════════════════════════════════════
# STEP 3c — ZWO EAF SDK (focuser, optional)
# ════════════════════════════════════════════════════════════
# Le focuseur ZWO EAF utilise le SDK propriétaire ZWO (libEAFFocuser.so), qui
# ne peut être redistribué. Il doit être déposé dans vendor/eaf_sdk/ (voir le
# README de ce dossier). Absent -> le focuseur n'est pas disponible, sans bloquer
# le reste de l'installation.
step "STEP 3c — ZWO EAF SDK (focuser, optional)"

EAF_VENDOR="$PACKAGE_DIR/vendor/eaf_sdk"
# Chercher la lib armv8 et la règle udev à plusieurs emplacements plausibles
EAF_LIB=$(find "$EAF_VENDOR" -path "*armv8*" -name "libEAFFocuser.so.*" 2>/dev/null | head -1)
EAF_RULES=$(find "$EAF_VENDOR" -name "eaf.rules" 2>/dev/null | head -1)

if [ -n "$EAF_LIB" ]; then
    info "EAF SDK found: $EAF_LIB"
    cp "$EAF_LIB" /usr/local/lib/
    EAF_SOname=$(basename "$EAF_LIB")            # ex: libEAFFocuser.so.1.8.1
    ln -sf "/usr/local/lib/$EAF_SOname" /usr/local/lib/libEAFFocuser.so
    # /usr/local/lib est déjà prioritaire (000-local.conf créé plus haut si Sony
    # compilé ; sinon on le crée ici aussi pour être sûr)
    [ -f /etc/ld.so.conf.d/000-local.conf ] || echo "/usr/local/lib" > /etc/ld.so.conf.d/000-local.conf
    ldconfig

    # Règle udev : accès USB à l'EAF sans root (VID 03c3, PID 1f10)
    if [ -n "$EAF_RULES" ]; then
        cp "$EAF_RULES" /etc/udev/rules.d/99-eaf.rules
    else
        # Règle par défaut si le fichier eaf.rules n'était pas fourni
        cat > /etc/udev/rules.d/99-eaf.rules << 'EAFUDEV'
# ZWO FOCUSER EAF
ACTION=="add", ATTRS{idVendor}=="03c3", ATTRS{idProduct}=="1f10", GROUP="users", MODE="0666"
EAFUDEV
    fi
    udevadm control --reload-rules 2>/dev/null || true

    # Some Raspberry Pi kernels enumerate 03c3:1f10 as HID but leave its
    # interface unbound. Install the SolarTrigger hot-plug rule and repair an
    # already-connected EAF without touching unrelated HID devices.
    if [ -f "$SCRIPT_DIR/install_zwo_eaf_hid.sh" ]; then
        bash "$SCRIPT_DIR/install_zwo_eaf_hid.sh"
    else
        warning "EAF HID binding helper missing: $SCRIPT_DIR/install_zwo_eaf_hid.sh"
    fi

    if ldconfig -p | grep -q libEAFFocuser; then
        success "ZWO EAF SDK installed (library + udev rule). Unplug/replug the EAF."
    else
        warning "libEAFFocuser not visible to ldconfig — check the installation."
    fi
else
    warning "ZWO EAF SDK missing from vendor/eaf_sdk/ — the ZWO focuser will not be available."
    info "To enable it: place the SDK in vendor/eaf_sdk/ (see its README), then rerun the installer."
fi


# ════════════════════════════════════════════════════════════
# STEP 3d — Sony Wi-Fi SDK (optional)
# ════════════════════════════════════════════════════════════
step "STEP 3d — Sony Camera Remote SDK (Wi-Fi, optional)"
SONY_SDK_ROOT="/opt/solartrigger/sony-sdk/SimpleCli"
SONY_SDK_ARCHIVE_NAME="CrSDK_v2.02.00_20260610a_Linux64ARMv8.zip"
SONY_SDK_HELPER="$PACKAGE_DIR/install/prepare_sony_sdk.py"
SONY_WIFI_ENABLED=false
if [ -e "$SONY_SDK_ROOT" ] || [ -L "$SONY_SDK_ROOT" ]; then
    /usr/bin/python3 -I "$SONY_SDK_HELPER" --check
    SONY_WIFI_ENABLED=true
else
    info "Sony Wi-Fi camera control requires a separately licensed Sony SDK."
    info "USB cameras and browser Wi-Fi do not require this SDK."
    info "Obtain the SDK from Sony and accept its licence before continuing:"
    info "https://support.d-imaging.sony.co.jp/app/sdk/licenseagreement_d/en.html"
    SONY_ARCH=$(uname -m)
    info "Host architecture: $SONY_ARCH"
    SONY_ARCHIVE_DEFAULT=""
    SONY_DEFAULT=n
    if [ "$SONY_ARCH" = "aarch64" ]; then
        SONY_ARCHIVE_DEFAULT="$USER_HOME/$SONY_SDK_ARCHIVE_NAME"
        if [ ! -f "$SONY_ARCHIVE_DEFAULT" ] && [ -f "$PACKAGE_DIR/$SONY_SDK_ARCHIVE_NAME" ]; then
            SONY_ARCHIVE_DEFAULT="$PACKAGE_DIR/$SONY_SDK_ARCHIVE_NAME"
        fi
        if [ -f "$SONY_ARCHIVE_DEFAULT" ]; then
            SONY_DEFAULT=y
        fi
    fi
    read -r -p "Enable Sony Wi-Fi camera control? (y/n) [default: $SONY_DEFAULT]: " DO_SONY_WIFI
    DO_SONY_WIFI=${DO_SONY_WIFI:-$SONY_DEFAULT}
    case "$DO_SONY_WIFI" in
        y|Y)
            read -r -p "Local licensed Sony SDK ZIP [$SONY_ARCHIVE_DEFAULT]: " SONY_ARCHIVE
            SONY_ARCHIVE=${SONY_ARCHIVE:-$SONY_ARCHIVE_DEFAULT}
            if [[ "$SONY_ARCHIVE" == "~/"* ]]; then
                SONY_ARCHIVE="$USER_HOME/${SONY_ARCHIVE:2}"
            fi
            if [ ! -f "$SONY_ARCHIVE" ]; then
                if [ "$SONY_ARCH" != "aarch64" ] || [ "$SONY_ARCHIVE" != "$USER_HOME/$SONY_SDK_ARCHIVE_NAME" ]; then
                    error "Sony SDK ZIP not found: $SONY_ARCHIVE"
                fi
                info "The pinned ARM64 archive is available from the SolarTrigger project mirror:"
                info "https://maison.erwanermel.com/solartrigger/$SONY_SDK_ARCHIVE_NAME"
                info "Only this download may retry without certificate validation if TLS verification fails; the fixed SHA-256 must match."
                read -r -p "Have you accepted Sony's licence and authorize downloading this SDK from the mirror? (y/n) [default: n]: " DO_SONY_DOWNLOAD
                case "$DO_SONY_DOWNLOAD" in
                    y|Y)
                        sudo -u "$CURRENT_USER" -H /usr/bin/python3 -I "$SONY_SDK_HELPER" \
                            --download-arm64 "$SONY_ARCHIVE"
                        ;;
                    *)
                        error "SDK download declined. Supply a licensed local ZIP or select USB-only installation."
                        ;;
                esac
            fi
            if [ "$SONY_ARCH" = "aarch64" ] && [ "$(basename "$SONY_ARCHIVE")" = "$SONY_SDK_ARCHIVE_NAME" ]; then
                info "The tested ARM64 archive is checked against its recorded SHA-256."
                /usr/bin/python3 -I "$SONY_SDK_HELPER" "$SONY_ARCHIVE"
            else
                read -r -p "Trusted archive SHA-256 (64 hexadecimal digits): " SONY_SHA256
                /usr/bin/python3 -I "$SONY_SDK_HELPER" "$SONY_ARCHIVE" --sha256 "$SONY_SHA256"
            fi
            SONY_WIFI_ENABLED=true
            ;;
        n|N)
            info "Sony Wi-Fi camera SDK skipped by operator."
            ;;
        *)
            error "Invalid Sony Wi-Fi installation choice (expected y or n)."
            ;;
    esac
fi

# ════════════════════════════════════════════════════════════
# STEP 4 — Install SolarEclipse runtime
# ════════════════════════════════════════════════════════════
step "STEP 4 — Install SolarEclipse runtime"

mkdir -p "$INSTALL_BASE" "$RELEASES_DIR"

# STEP 5 creates the persistent venv as CURRENT_USER. The installer itself is
# root, so the persistent container must be writable before sudo -u is used.
chown "$CURRENT_USER:$CURRENT_USER" "$INSTALL_BASE"
chmod 755 "$INSTALL_BASE"

if [ -e "$ACTIVE_LINK" ] || [ -L "$ACTIVE_LINK" ]; then
    if [ ! -L "$ACTIVE_LINK" ] ||        [ "$(readlink -f "$ACTIVE_LINK")" != "$(readlink -m "$RELEASE_DIR")" ]; then
        error "An existing SolarTrigger installation is already present at $ACTIVE_LINK. Use the web update/rollback mechanism instead of the fresh installer."
    fi
    info "Resuming bootstrap installation in $RELEASE_DIR"
else
    mkdir -p "$RELEASE_DIR"
    ln -s "$RELEASE_DIR" "$ACTIVE_LINK"
fi

mkdir -p "$RELEASE_DIR" "$VAR_DIR"

if [ ! -L "$RELEASE_DIR/var" ]; then
    rm -rf "$RELEASE_DIR/var"
    ln -s "$VAR_DIR" "$RELEASE_DIR/var"
fi

# venv is created in STEP 5. The release always points to its persistent path.
if [ ! -L "$RELEASE_DIR/venv" ]; then
    rm -rf "$RELEASE_DIR/venv"
    ln -s "$VENV_DIR" "$RELEASE_DIR/venv"
fi

mkdir -p "$SOUNDS_DIR"
mkdir -p "$APP_DIR/templates"
mkdir -p "$APP_DIR/static/sounds" "$APP_DIR/static/js" "$APP_DIR/static/css"

# Données mutables SolarTrigger, communes à toutes les releases.
mkdir -p \
    "$VAR_DIR/state" \
    "$VAR_DIR/logs" \
    "$VAR_DIR/generated/rig" \
    "$VAR_DIR/generated/camera_cfg" \
    "$VAR_DIR/generated/circumstances" \
    "$VAR_DIR/generated/photo_cfg" \
    "$VAR_DIR/generated/exposure_opt" \
    "$VAR_DIR/generated/sequence" \
    "$VAR_DIR/generated/camera_profiles" \
    "$VAR_DIR/generated/camera_timing" \
    "$VAR_DIR/generated/camera_characterization" \
    "$VAR_DIR/generated/camera_characterization/validation"

# Scripts strictement nécessaires au runtime.
RUNTIME_SCRIPTS=(
    "__init__.py"
    "camera_ipc_client.py"
    "eclipse_calculator_py.py"
    "eclipse_trigger.py"
    "fanout_camera_adapter.py"
    "gps_sync.py"
)

# Valider le package complet avant de remplacer le runtime existant.
for script in "${RUNTIME_SCRIPTS[@]}"; do
    src="$PACKAGE_DIR/scripts/$script"
    if [ ! -f "$src" ]; then
        error "Missing runtime script: $src"
    fi
done

# scripts/ appartient entièrement au runtime : aucune relique DEV ne doit survivre.
rm -rf "$SCRIPTS_DIR"
mkdir -p "$SCRIPTS_DIR"

for script in "${RUNTIME_SCRIPTS[@]}"; do
    src="$PACKAGE_DIR/scripts/$script"
    cp "$src" "$SCRIPTS_DIR/$script"
done
success "Runtime scripts → $SCRIPTS_DIR"

# Couches applicatives Python.
for component in backend services plugins; do
    src="$PACKAGE_DIR/$component"
    if [ ! -d "$src" ]; then
        error "Missing runtime component: $src"
    fi

    rm -rf "$APP_DIR/$component"
    cp -r "$src" "$APP_DIR/"
    find "$APP_DIR/$component"         -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
done
success "Backend / services / plugins → $APP_DIR"

# Datasets d'éclipses nécessaires au moteur Python.
sync_eclipse_datasets "$PACKAGE_DIR" "$APP_DIR"

# Sons runtime et sons servis par Flask.
if [ -d "$PACKAGE_DIR/Sounds" ]; then
    cp -a "$PACKAGE_DIR/Sounds/." "$SOUNDS_DIR/"
    cp -a "$PACKAGE_DIR/Sounds/." "$APP_DIR/static/sounds/"
    success "Audio files → $SOUNDS_DIR + $APP_DIR/static/sounds"
else
    error "Sounds/ directory not found in $PACKAGE_DIR"
fi

# Configurations produit livrées avec le package.  Les caractérisations caméra
# sont ensuite déplacées vers var/generated afin de survivre à toute release.
if [ -d "$PACKAGE_DIR/configs" ]; then
    rm -rf "$CONFIGS_DIR"
    mkdir -p "$CONFIGS_DIR"
    cp -a "$PACKAGE_DIR/configs/." "$CONFIGS_DIR/"

    for CAMERA_DATA_DIR in camera_profiles camera_timing camera_characterization; do
        SHARED_CAMERA_DIR="$VAR_DIR/generated/$CAMERA_DATA_DIR"
        mkdir -p "$SHARED_CAMERA_DIR"
        if [ -d "$CONFIGS_DIR/$CAMERA_DATA_DIR" ] && [ ! -L "$CONFIGS_DIR/$CAMERA_DATA_DIR" ]; then
            cp -an "$CONFIGS_DIR/$CAMERA_DATA_DIR/." "$SHARED_CAMERA_DIR/" 2>/dev/null || true
        fi
        rm -rf "$CONFIGS_DIR/$CAMERA_DATA_DIR"
        ln -s "$SHARED_CAMERA_DIR" "$CONFIGS_DIR/$CAMERA_DATA_DIR"
    done

    chown -hR "$CURRENT_USER:$CURRENT_USER" "$CONFIGS_DIR"
    chown -R "$CURRENT_USER:$CURRENT_USER" \
        "$VAR_DIR/generated/camera_profiles" \
        "$VAR_DIR/generated/camera_timing" \
        "$VAR_DIR/generated/camera_characterization"
    chmod 755 "$CONFIGS_DIR"
    success "Product configurations + persistent camera data → $CONFIGS_DIR"
else
    error "configs/ directory not found in $PACKAGE_DIR"
fi

# Application Flask, template principal et assets frontend.
if [ -f "$PACKAGE_DIR/flask_app/app.py" ] && \
   [ -f "$PACKAGE_DIR/flask_app/templates/index.html" ] && \
   [ -f "$PACKAGE_DIR/flask_app/static/SolarTrigger_icon.png" ] && \
   [ -d "$PACKAGE_DIR/flask_app/static/js" ] && \
   [ -d "$PACKAGE_DIR/flask_app/static/css" ]; then
    cp "$PACKAGE_DIR/flask_app/app.py" "$APP_DIR/app.py"
    cp "$PACKAGE_DIR/flask_app/templates/index.html" "$APP_DIR/templates/index.html"

    # Copy the complete frontend tree, including root-level images/icons.
    # Keep the canonical audio assets already deployed under static/sounds.
    rm -rf "$APP_DIR/static/js" "$APP_DIR/static/css"
    mkdir -p "$APP_DIR/static/js" "$APP_DIR/static/css"
    cp -a "$PACKAGE_DIR/flask_app/static/." "$APP_DIR/static/"

    success "app.py + index.html + frontend assets (including icon) → $APP_DIR"
else
    error "Incomplete Flask runtime in $PACKAGE_DIR/flask_app"
fi

# Métadonnée logicielle unique : commit source du build.
# Migration d'une éventuelle ancienne installation.
rm -f "$APP_DIR/VERSION"

if [ -n "$BUILD_COMMIT" ]; then
    printf '%s\n' "$BUILD_COMMIT" > "$APP_DIR/BUILD_COMMIT"
    success "Build commit → $BUILD_COMMIT"
else
    rm -f "$APP_DIR/BUILD_COMMIT"
    warning "Unable to determine build commit."
fi

BUILD_COMMIT_JSON="null"
if [ -n "$BUILD_COMMIT" ]; then
    BUILD_COMMIT_JSON="\"$BUILD_COMMIT\""
fi

cat > "$RELEASE_DIR/RELEASE_MANIFEST.json" <<EOF
{
  "package_type": "solartrigger-release",
  "schema_version": 2,
  "version": "$INITIAL_RELEASE_VERSION",
  "build_commit": $BUILD_COMMIT_JSON,
  "bootstrap_install": true,
  "files": {}
}
EOF

chown -hR "$CURRENT_USER:$CURRENT_USER" "$RELEASE_DIR"
chown -R "$CURRENT_USER:$CURRENT_USER" "$VAR_DIR"
chown -h "$CURRENT_USER:$CURRENT_USER" "$ACTIVE_LINK"

# ════════════════════════════════════════════════════════════
# ÉTAPE 5 — Flask + Nginx + gunicorn/gthread
# ════════════════════════════════════════════════════════════
step "STEP 5 — Configure Flask / Nginx / gunicorn"

chown -R "$CURRENT_USER:$CURRENT_USER" "$RELEASE_DIR" "$VAR_DIR"
chmod 644 "$APP_DIR/static/sounds/"*.wav 2>/dev/null || true
chmod 755 "$APP_DIR/static/sounds" "$APP_DIR/static" 2>/dev/null || true
# Nginx (www-data) doit pouvoir traverser le home directory
chmod o+x "/home/$CURRENT_USER"

# Environnement virtuel Python
info "Creating Python virtual environment..."
sudo -u "$CURRENT_USER" HOME="$USER_HOME" python3 -m venv "$VENV_DIR"
sudo -u "$CURRENT_USER" HOME="$USER_HOME" "$VENV_DIR/bin/pip" install --upgrade pip -q
# python-gphoto2 binary wheels bundle their own libgphoto2. Mixing that core
# library with CAMLIBS/IOLIBS from the newer /usr/local build is unsafe and can
# crash inside native widget/config calls. Build the binding from source against
# the same libgphoto2 installation that provides the camera drivers.
GPHOTO_PYTHON_VERSION="2.6.4"
GPHOTO_PKGCONFIG_DIR="/usr/local/lib/pkgconfig"
if [ ! -f "$GPHOTO_PKGCONFIG_DIR/libgphoto2.pc" ]; then
    # When STEP 3b selected a sufficiently recent distro libgphoto2, use the
    # system pkg-config metadata instead of forcing a nonexistent /usr/local one.
    GPHOTO_PKGCONFIG_DIR=""
fi

info "Installing python-gphoto2 $GPHOTO_PYTHON_VERSION from source against native libgphoto2..."
sudo -u "$CURRENT_USER" \
    HOME="$USER_HOME" \
    LD_LIBRARY_PATH="/usr/local/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" \
    PKG_CONFIG_PATH="${GPHOTO_PKGCONFIG_DIR}${GPHOTO_PKGCONFIG_DIR:+:}${PKG_CONFIG_PATH:-}" \
    "$VENV_DIR/bin/pip" install \
        --no-binary gphoto2 \
        "gphoto2==$GPHOTO_PYTHON_VERSION"

sudo -u "$CURRENT_USER" HOME="$USER_HOME" "$VENV_DIR/bin/pip" install \
    Flask \
    flask-socketio \
    simple-websocket \
    pygame \
    pyserial \
    gunicorn \
    pytz \
    timezonefinder

# Fail the installation rather than publish a venv whose Python extension is
# linked to a wheel-bundled libgphoto2 while runtime drivers come from /usr/local.
GPHOTO_CAMERA_SO=$(sudo -u "$CURRENT_USER" HOME="$USER_HOME" \
    "$VENV_DIR/bin/python3" - <<'PY'
import importlib.util
spec = importlib.util.find_spec("gphoto2._camera")
if spec is None or not spec.origin:
    raise SystemExit(1)
print(spec.origin)
PY
) || error "Unable to locate the native python-gphoto2 _camera extension."

if ldd "$GPHOTO_CAMERA_SO" | grep -q '/site-packages/gphoto2/libgphoto2/'; then
    error "python-gphoto2 is using a bundled libgphoto2; refusing unsafe mixed native/wheel stack."
fi

if [ -f /usr/local/lib/libgphoto2.so ] && \
   ! ldd "$GPHOTO_CAMERA_SO" | grep -q '/usr/local/lib/libgphoto2\.so'; then
    error "python-gphoto2 is not linked to the native /usr/local libgphoto2 build."
fi

success "python-gphoto2 native linkage verified."
success "Virtual environment → $VENV_DIR"

# Fichier wsgi.py
cat > "$APP_DIR/wsgi.py" <<EOL
from app import app, socketio, start_background_threads

start_background_threads()

if __name__ == "__main__":
    socketio.run(app)
EOL

# Compile from the project's sources after explicit SDK selection. No mock
# fallback: SDK, compilation or handshake failures are installation errors.
if [ "$SONY_WIFI_ENABLED" = true ]; then
    step "STEP 5b — Compile and verify Sony Wi-Fi native bridge"
    /usr/bin/python3 -I "$PACKAGE_DIR/install/build_sony_runtime.py" \
        "$PACKAGE_DIR" "$RELEASE_DIR" --require
    success "Sony Wi-Fi native runtime compiled and verified."
else
    info "Sony Wi-Fi camera control not installed (USB cameras and browser Wi-Fi remain available)."
fi

# Finaliser le manifeste de la release bootstrap et sceller le code.  Les
# répertoires caméra et var/venv sont des liens vers la persistance partagée et
# ne font donc pas partie de l'intégrité immuable de la release.
/usr/bin/python3 - "$RELEASE_DIR" "$INITIAL_RELEASE_VERSION" "$BUILD_COMMIT" <<'PY'
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1])
version = sys.argv[2]
commit = sys.argv[3] or None
manifest_path = root / "RELEASE_MANIFEST.json"
mutable_prefixes = (
    "configs/camera_profiles/",
    "configs/camera_timing/",
    "configs/camera_characterization/",
    "var/",
    "venv/",
)
files = {}
for path in sorted(root.rglob("*")):
    relative = path.relative_to(root).as_posix()
    if path.is_symlink() or not path.is_file():
        continue
    if any(relative.startswith(prefix) for prefix in mutable_prefixes):
        continue
    if path.name == "RELEASE_MANIFEST.json" or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
        continue
    data = path.read_bytes()
    files[relative] = {
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "mode": f"{stat.S_IMODE(path.stat().st_mode):04o}",
    }

required = {
    "app.py",
    "wsgi.py",
    "backend/runtime_daemon.py",
    "scripts/eclipse_trigger.py",
    "templates/index.html",
    "static/js/solartrigger.js",
    "static/SolarTrigger_icon.png",
    "configs/sony_wifi_references/models/99b98b54c1e0b383068925800387faede366bf32f6a80a5257ebf4b665b97f39.json",
}
if not required.issubset(files):
    missing = sorted(required - set(files))
    raise RuntimeError("bootstrap release incomplete: " + ", ".join(missing))

manifest_path.write_text(
    json.dumps(
        {
            "package_type": "solartrigger-release",
            "schema_version": 2,
            "version": version,
            "build_commit": commit,
            "bootstrap_install": True,
            "files": files,
        },
        indent=2,
        sort_keys=True,
    ) + "\n",
    encoding="utf-8",
)

for current, dirs, names in os.walk(root, topdown=False, followlinks=False):
    current_path = Path(current)
    for name in names:
        path = current_path / name
        if path.is_symlink():
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        path.chmod(mode & ~0o222)
        os.chown(path, 0, 0)
    for name in dirs:
        path = current_path / name
        if path.is_symlink():
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        path.chmod(mode & ~0o222)
        os.chown(path, 0, 0)
mode = stat.S_IMODE(root.stat().st_mode)
root.chmod(mode & ~0o222)
os.chown(root, 0, 0)
PY

success "Bootstrap release manifest finalized and immutable code sealed."

# TLS local SolarTrigger — CA persistante dans var/tls.
# iPhone/iPad peuvent accepter manuellement l’avertissement Safari sans installer
# la CA. L’installation de la CA reste recommandée pour supprimer cet avertissement.
# Le certificat serveur peut être régénéré sans changer la CA persistante.
TLS_DIR="$VAR_DIR/tls"
TLS_CA_KEY="$TLS_DIR/solartrigger-ca.key"
TLS_CA_CERT="$TLS_DIR/solartrigger-ca.crt"
TLS_SERVER_KEY="$TLS_DIR/solartrigger-server.key"
TLS_SERVER_CERT="$TLS_DIR/solartrigger-server.crt"
TLS_SERVER_CSR="$TLS_DIR/solartrigger-server.csr"
TLS_SERVER_EXT="$TLS_DIR/solartrigger-server.ext"

mkdir -p "$TLS_DIR"
chown root:root "$TLS_DIR"
chmod 711 "$TLS_DIR"

if [ ! -s "$TLS_CA_KEY" ] || [ ! -s "$TLS_CA_CERT" ]; then
    info "Generating persistent SolarTrigger local CA..."
    rm -f "$TLS_CA_KEY" "$TLS_CA_CERT" "$TLS_DIR/solartrigger-ca.srl"
    openssl req -x509 -newkey rsa:3072 -sha256 -nodes \
        -keyout "$TLS_CA_KEY" \
        -out "$TLS_CA_CERT" \
        -days 3650 \
        -subj "/CN=SolarTrigger Local CA" \
        -addext "basicConstraints=critical,CA:TRUE" \
        -addext "keyUsage=critical,keyCertSign,cRLSign" \
        -addext "subjectKeyIdentifier=hash"
    chmod 600 "$TLS_CA_KEY"
    chmod 644 "$TLS_CA_CERT"
    success "SolarTrigger local CA created."
else
    info "Existing SolarTrigger local CA retained."
fi

TLS_SAN="DNS:$NEW_HOSTNAME.local,DNS:$DOMAIN,IP:127.0.0.1,IP:192.168.50.1"
for CURRENT_IPV4 in $(hostname -I 2>/dev/null); do
    if [[ "$CURRENT_IPV4" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        case ",$TLS_SAN," in
            *",IP:$CURRENT_IPV4,"*) ;;
            *) TLS_SAN="$TLS_SAN,IP:$CURRENT_IPV4" ;;
        esac
    fi
done

cat > "$TLS_SERVER_EXT" <<EOF
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=$TLS_SAN
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid,issuer
EOF

openssl req -new -newkey rsa:2048 -sha256 -nodes \
    -keyout "$TLS_SERVER_KEY" \
    -out "$TLS_SERVER_CSR" \
    -subj "/CN=$NEW_HOSTNAME.local"

openssl x509 -req \
    -in "$TLS_SERVER_CSR" \
    -CA "$TLS_CA_CERT" \
    -CAkey "$TLS_CA_KEY" \
    -CAcreateserial \
    -out "$TLS_SERVER_CERT" \
    -days 825 \
    -sha256 \
    -extfile "$TLS_SERVER_EXT"

if ! openssl verify -CAfile "$TLS_CA_CERT" "$TLS_SERVER_CERT" >/dev/null 2>&1; then
    error "Generated HTTPS server certificate failed CA verification."
fi
success "HTTPS server certificate verified against SolarTrigger local CA."

chown root:root \
    "$TLS_DIR" \
    "$TLS_CA_KEY" \
    "$TLS_CA_CERT" \
    "$TLS_SERVER_KEY" \
    "$TLS_SERVER_CERT" \
    "$TLS_SERVER_EXT"
chmod 711 "$TLS_DIR"
chmod 600 "$TLS_CA_KEY" "$TLS_SERVER_KEY"
chmod 644 "$TLS_CA_CERT" "$TLS_SERVER_CERT" "$TLS_SERVER_EXT"
rm -f "$TLS_SERVER_CSR"

NGINX_SITE="/etc/nginx/sites-available/solareclipse"
NGINX_BACKUP=""
if [ -f "$NGINX_SITE" ]; then
    NGINX_BACKUP="$NGINX_SITE.before-https.$(date +%Y%m%d-%H%M%S)"
    cp -a "$NGINX_SITE" "$NGINX_BACKUP" || error "Unable to back up current Nginx configuration."
    info "Nginx backup → $NGINX_BACKUP"
fi

cat > "$NGINX_SITE" <<EOL
server {
    listen 80;
    server_name $DOMAIN $NEW_HOSTNAME.local _;

    location = /solartrigger-ca.crt {
        alias $TLS_CA_CERT;
        default_type application/x-x509-ca-cert;
        add_header Cache-Control "no-store";
        add_header Content-Disposition "attachment; filename=solartrigger-ca.crt";
    }

    location / {
        return 301 https://\$host\$request_uri;
    }
}

server {
    listen 443 ssl;
    server_name $DOMAIN $NEW_HOSTNAME.local _;

    # Allow offline release ZIP uploads with multipart headroom; the
    # application validator still enforces its 256 MiB package limit.
    client_max_body_size 300m;

    ssl_certificate     $TLS_SERVER_CERT;
    ssl_certificate_key $TLS_SERVER_KEY;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_session_cache shared:SSL:10m;
    ssl_session_timeout 10m;

    location /socket.io/ {
        proxy_pass         http://127.0.0.1:$FLASK_PORT/socket.io/;
        proxy_http_version 1.1;
        proxy_set_header   Upgrade \$http_upgrade;
        proxy_set_header   Connection "upgrade";
        proxy_set_header   Host \$host;
        proxy_set_header   X-Forwarded-Proto https;
        proxy_cache_bypass \$http_upgrade;
    }

    location / {
        proxy_pass         http://127.0.0.1:$FLASK_PORT;
        proxy_set_header   Host \$host;
        proxy_set_header   X-Real-IP \$remote_addr;
        proxy_set_header   X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto https;
        proxy_read_timeout 120s;
    }

    location /static/ {
        alias $APP_DIR/static/;
        expires 1h;
        add_header Cache-Control "public";
    }
}
EOL

NGINX_DEFAULT_WAS_ENABLED=false
if [ -e /etc/nginx/sites-enabled/default ]; then
    NGINX_DEFAULT_WAS_ENABLED=true
fi

rm -f /etc/nginx/sites-enabled/default
ln -sf "$NGINX_SITE" /etc/nginx/sites-enabled/solareclipse

restore_previous_nginx() {
    rm -f /etc/nginx/sites-enabled/solareclipse

    if [ -n "$NGINX_BACKUP" ] && [ -f "$NGINX_BACKUP" ]; then
        cp -a "$NGINX_BACKUP" "$NGINX_SITE"
        ln -sf "$NGINX_SITE" /etc/nginx/sites-enabled/solareclipse
        warning "Previous SolarTrigger Nginx configuration restored."
    else
        rm -f "$NGINX_SITE"
    fi

    if [ "$NGINX_DEFAULT_WAS_ENABLED" = true ] && [ -f /etc/nginx/sites-available/default ]; then
        ln -sf /etc/nginx/sites-available/default /etc/nginx/sites-enabled/default
    fi

    if nginx -t >/dev/null 2>&1; then
        systemctl restart nginx >/dev/null 2>&1 || true
    fi
}

if ! nginx -t; then
    warning "New Nginx HTTPS configuration is invalid."
    restore_previous_nginx
    error "HTTPS installation aborted because nginx -t failed."
fi

if ! systemctl restart nginx; then
    warning "Nginx configuration is valid but nginx restart failed."
    restore_previous_nginx
    error "HTTPS installation aborted because nginx restart failed."
fi

success "Nginx configured → HTTPS portal + HTTP CA bootstrap"

# Résoudre les chemins CAMLIBS / IOLIBS réels de la libgphoto2 compilée.
# L'accès caméra appartient au runtime autonome. Le portail reçoit les mêmes
# chemins par compatibilité avec les diagnostics/imports qui ne touchent pas
# directement le périphérique USB.
CAMLIBS_DIR=$(find /usr/local/lib/libgphoto2 \
    -maxdepth 1 -mindepth 1 -type d 2>/dev/null \
    | sort -V | tail -1)

IOLIBS_DIR=$(find /usr/local/lib/libgphoto2_port \
    -maxdepth 1 -mindepth 1 -type d 2>/dev/null \
    | sort -V | tail -1)

if [ -n "$CAMLIBS_DIR" ]; then
    CAMLIBS_ENV_LINE="Environment=\"CAMLIBS=$CAMLIBS_DIR\""
else
    CAMLIBS_ENV_LINE="# CAMLIBS not defined (using system libgphoto2)"
fi

if [ -n "$IOLIBS_DIR" ]; then
    IOLIBS_ENV_LINE="Environment=\"IOLIBS=$IOLIBS_DIR\""
else
    IOLIBS_ENV_LINE="# IOLIBS not defined (using system libgphoto2)"
fi

# Runtime autonome : propriétaire unique du Trigger, des workers caméra et
# du CameraIpcServer. Un restart de Gunicorn ne touche pas ce cgroup.
cat > /etc/systemd/system/solartrigger-runtime.service <<EOL
[Unit]
Description=SolarTrigger Autonomous Runtime
After=network.target local-fs.target solartrigger-indi.service
Wants=network.target solartrigger-indi.service

[Service]
Type=notify
NotifyAccess=main
WatchdogSec=60s
WatchdogSignal=SIGKILL
TimeoutStartSec=300s
User=root
Group=$CURRENT_USER
WorkingDirectory=$APP_DIR
RuntimeDirectory=solartrigger
RuntimeDirectoryMode=0770
RuntimeDirectoryPreserve=yes
Environment="PATH=$VENV_DIR/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
Environment="PYTHONUNBUFFERED=1"
Environment="PYTHONPATH=$APP_DIR"
Environment="LD_LIBRARY_PATH=/usr/local/lib"
Environment="SOLARTRIGGER_ROOT=$APP_DIR"
Environment="SOLARTRIGGER_RUNTIME_SOCKET=/run/solartrigger/runtime.sock"
Environment="SOLARTRIGGER_RUNTIME_SOCKET_GROUP=$CURRENT_USER"
Environment="SOLARTRIGGER_CAMERA_IPC_DIR=/run/solartrigger/camera-ipc"
${CAMLIBS_ENV_LINE}
${IOLIBS_ENV_LINE}
ExecStartPre=/usr/bin/install -d -o root -g $CURRENT_USER -m 0750 /run/solartrigger/camera-ipc
ExecStart=$VENV_DIR/bin/python -m backend.runtime_daemon \
    --root $APP_DIR \
    --socket /run/solartrigger/runtime.sock

Restart=on-failure
RestartSec=2
TimeoutStopSec=45
KillMode=control-group
StandardOutput=journal
StandardError=journal
SyslogIdentifier=solartrigger-runtime

[Install]
WantedBy=multi-user.target
EOL

# Repeated same-boot recovery must not hit systemd's start-burst limit.
# RestartSec in the runtime unit continues to bound restart frequency.
mkdir -p /etc/systemd/system/solartrigger-runtime.service.d
cat > /etc/systemd/system/solartrigger-runtime.service.d/runtime-recovery.conf <<EOF
[Unit]
StartLimitIntervalSec=0
EOF

# Portail web : client du runtime, jamais propriétaire du matériel caméra.
cat > /etc/systemd/system/solareclipse.service <<EOL
[Unit]
Description=SolarEclipse Portal
After=network.target local-fs.target solartrigger-indi.service solartrigger-runtime.service
# Keep the portal alive during autonomous runtime recovery.
Wants=network.target solartrigger-indi.service solartrigger-runtime.service

[Service]
Type=simple
User=$CURRENT_USER
Group=$CURRENT_USER
WorkingDirectory=$APP_DIR
Environment="PATH=$VENV_DIR/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
Environment="PYTHONUNBUFFERED=1"
Environment="PYTHONPATH=$APP_DIR"
Environment="LD_LIBRARY_PATH=/usr/local/lib"
Environment="SOLARTRIGGER_RUNTIME_CLIENT=1"
Environment="SOLARTRIGGER_RUNTIME_SOCKET=/run/solartrigger/runtime.sock"
Environment="SOLARTRIGGER_ADMISSION_LOCK=/run/solartrigger/admission.lock"
${CAMLIBS_ENV_LINE}
${IOLIBS_ENV_LINE}
ExecStart=$VENV_DIR/bin/gunicorn \
    --worker-class gthread \
    --workers 1 \
    --threads 4 \
    --bind 0.0.0.0:$FLASK_PORT \
    --timeout 120 \
    wsgi:app

Restart=on-failure
RestartSec=5
KillMode=control-group
StandardOutput=journal
StandardError=journal
SyslogIdentifier=solareclipse-portal

[Install]
WantedBy=multi-user.target
EOL

# Nettoyage de l'ancien nom de service trigger s'il existe encore.
systemctl disable --now solareclipse-trigger.service 2>/dev/null || true
rm -f /etc/systemd/system/solareclipse-trigger.service

# Central INDI service for astronomical equipment. SolarTrigger owns one
# indiserver. DSLR/mirrorless cameras stay on the characterized gphoto2 path.
RUNTIME_GROUP=$(id -gn "$CURRENT_USER")
cat > /etc/systemd/system/solartrigger-indi.service <<EOL
[Unit]
Description=SolarTrigger INDI astronomical equipment server
After=network.target local-fs.target

[Service]
Type=simple
User=$CURRENT_USER
Group=$RUNTIME_GROUP
WorkingDirectory=$APP_DIR
Environment="PATH=$VENV_DIR/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
Environment="PYTHONUNBUFFERED=1"
Environment="PYTHONPATH=$APP_DIR"
ExecStart=$VENV_DIR/bin/python -m backend.indi_server_daemon \
    --config $APP_DIR/configs/indi_default.json
Restart=on-failure
RestartSec=2
KillMode=control-group
StandardOutput=journal
StandardError=journal
SyslogIdentifier=solartrigger-indi

[Install]
WantedBy=multi-user.target
EOL

# Remove the previous EQMod-only unit if present.
systemctl disable --now indiserver-eqmod.service 2>/dev/null || true
rm -f /etc/systemd/system/indiserver-eqmod.service

# An earlier standalone migration may have added a strong requirement in a
# drop-in. Replacing the base unit alone would leave that requirement active.
legacy_portal_dropin=/etc/systemd/system/solareclipse.service.d/standalone-runtime.conf
if [[ -f "$legacy_portal_dropin" && ! -L "$legacy_portal_dropin" ]]; then
    sed -i 's/^Requires=solartrigger-runtime\.service$/Wants=solartrigger-runtime.service/' "$legacy_portal_dropin"
fi

# Supersede a watchdog override left by release rollback.
rm -f /etc/systemd/system/solartrigger-runtime.service.d/runtime-watchdog.conf
systemctl daemon-reload
systemctl enable solartrigger-indi.service
if systemctl restart solartrigger-indi.service; then
    success "solartrigger-indi service started and enabled at boot."
else
    warning "solartrigger-indi did not start — check installed INDI drivers."
fi

systemctl enable solartrigger-runtime.service
if systemctl restart solartrigger-runtime.service; then
    success "solartrigger-runtime service started/reloaded and enabled at boot."
else
    error "solartrigger-runtime service did not start — trigger/camera ownership unavailable."
fi

systemctl enable solareclipse.service
systemctl restart solareclipse.service && success "solareclipse service started/reloaded and enabled at boot." \
    || warning "solareclipse service did not start — check app.py in $APP_DIR"
# Le déclenchement photo continue dans solartrigger-runtime.service même si le
# portail Gunicorn redémarre ou disparaît.
# Override systemd nginx : démarrer après gunicorn
mkdir -p /etc/systemd/system/nginx.service.d
cat > /etc/systemd/system/nginx.service.d/after-solareclipse.conf <<EOF
[Unit]
After=solareclipse.service
Wants=solareclipse.service
EOF
systemctl daemon-reload
# Reload nginx maintenant que gunicorn est démarré
sleep 2 && systemctl reload nginx && success "Nginx reloaded → portal active."

# ════════════════════════════════════════════════════════════
# ÉTAPE 6 — GPS (gpsd + chrony + udev BU-353N5)
# ════════════════════════════════════════════════════════════
step "STEP 6 — Configure GPS (GlobalSat BU-353N5)"

# Configuration chrony — anti-doublon
grep -q "refclock SHM 0" /etc/chrony/chrony.conf || cat >> /etc/chrony/chrony.conf <<EOF

# ── SolarEclipse — GPS BU-353N5 comme source de temps ──
refclock SHM 0 offset 0.5 delay 0.2 refid GPS prefer
EOF

systemctl restart chronyd || warning "chronyd did not restart."
systemctl enable chronyd 2>/dev/null || true

# System-owned GPS hot-plug; also usable as a standalone migration helper.
bash "$SCRIPT_DIR/install_gps_hotplug.sh"

success "GPS (gpsd socket + chrony + udev) configured."
info "GPS time sync → web portal GPS tab, or: sudo $VENV_DIR/bin/python3 $SCRIPTS_DIR/gps_sync.py"

# ════════════════════════════════════════════════════════════
# ÉTAPE 7 — Scripts raccourcis ~/bin/
# ════════════════════════════════════════════════════════════
step "STEP 7 — Quick-launch scripts"

BIN_DIR="$USER_HOME/bin"
mkdir -p "$BIN_DIR"

cat > "$BIN_DIR/sync_gps.sh" <<EOL
#!/bin/bash
echo "Synchronisation GPS BU-353N5..."
sudo "$VENV_DIR/bin/python3" "$SCRIPTS_DIR/gps_sync.py" "\$@"
EOL

cat > "$BIN_DIR/calcul_eclipse.sh" <<EOL
#!/bin/bash
# Usage : calcul_eclipse.sh --lat XX.XXX --lon YY.YYY --alt ZZZ --tz 2 --eclipse 2026-08-12
"$VENV_DIR/bin/python3" "$SCRIPTS_DIR/eclipse_calculator_py.py" "\$@"
EOL

cat > "$BIN_DIR/start_portal.sh" <<EOL
#!/bin/bash
# Démarre le portail web SolarEclipse manuellement
sudo systemctl start solareclipse
echo "Portal started → https://$NEW_HOSTNAME.local"
EOL

cat > "$BIN_DIR/stop_portal.sh" <<EOL
#!/bin/bash
sudo systemctl stop solareclipse
echo "Portal stopped."
EOL

chmod +x "$BIN_DIR/"*.sh
chown "$CURRENT_USER:$CURRENT_USER" "$BIN_DIR/"*.sh

# Ajouter ~/bin au PATH
PROFILE="$USER_HOME/.bashrc"
grep -q 'export PATH="$HOME/bin:$PATH"' "$PROFILE" || \
    echo 'export PATH="$HOME/bin:$PATH"' >> "$PROFILE"

success "Launch scripts created in $BIN_DIR"

# ════════════════════════════════════════════════════════════
# ÉTAPE 7b — Règles sudoers SolarEclipse
# ════════════════════════════════════════════════════════════
# Le portail Flask tourne en non-root mais doit pouvoir :
# - synchroniser l'heure système via date / hwclock
# - libérer certains périphériques USB
# - arrêter certains processus caméra
# - rebooter la machine après effacement des données persistantes
step "STEP 7b — SolarEclipse sudoers configuration"

# Root helpers used by the non-root portal maintenance API.
for HELPER in solartrigger-system-update solartrigger-release-update; do
    if [ ! -f "$PACKAGE_DIR/install/$HELPER" ]; then
        error "Missing maintenance helper: $PACKAGE_DIR/install/$HELPER"
    fi
    install -o root -g root -m 0755 \
        "$PACKAGE_DIR/install/$HELPER" \
        "/usr/local/sbin/$HELPER"
done
success "SolarTrigger maintenance helpers installed in /usr/local/sbin."

SUDOERS_FILE="/etc/sudoers.d/solareclipse"

cat > "$SUDOERS_FILE" <<EOF
# SolarEclipse — synchronisation heure GPS
$CURRENT_USER ALL=(root) NOPASSWD: /bin/date
$CURRENT_USER ALL=(root) NOPASSWD: /usr/bin/date
$CURRENT_USER ALL=(root) NOPASSWD: /sbin/hwclock
$CURRENT_USER ALL=(root) NOPASSWD: /usr/sbin/hwclock

# SolarEclipse — libération USB appareil photo
$CURRENT_USER ALL=(root) NOPASSWD: /usr/bin/tee /sys/bus/usb/devices/*/authorized
$CURRENT_USER ALL=(root) NOPASSWD: /usr/bin/pkill

# SolarEclipse — maintenance contrôlée depuis l'IHM
$CURRENT_USER ALL=(root) NOPASSWD: /usr/bin/systemctl reboot
$CURRENT_USER ALL=(root) NOPASSWD: /usr/local/sbin/solartrigger-system-update
$CURRENT_USER ALL=(root) NOPASSWD: /usr/local/sbin/solartrigger-release-update *
EOF

chmod 440 "$SUDOERS_FILE"

if visudo -cf "$SUDOERS_FILE"; then
    success "SolarEclipse sudoers rules installed and validated."
else
    rm -f "$SUDOERS_FILE"
    error "Invalid sudoers syntax — installation aborted."
fi

if sudo -u "$CURRENT_USER" sudo -n -l /usr/bin/systemctl reboot >/dev/null 2>&1; then
    success "Non-interactive reboot allowed for '$CURRENT_USER'."
else
    error "sudo permission for /usr/bin/systemctl reboot is not operational."
fi

# ════════════════════════════════════════════════════════════
# RÉSUMÉ FINAL
# ════════════════════════════════════════════════════════════
echo ""
echo -e "${GREEN}╔══════════════════════════════════════════════════════════╗${NC}"
echo -e "${GREEN}║   SolarEclipse installation completed successfully!      ║${NC}"
echo -e "${GREEN}╚══════════════════════════════════════════════════════════╝${NC}"
echo ""
echo -e "  ${CYAN}Portail web${NC}     : ${YELLOW}https://$NEW_HOSTNAME.local${NC}"
echo -e "  ${CYAN}CA iPhone${NC}       : ${YELLOW}http://$NEW_HOSTNAME.local/solartrigger-ca.crt${NC}"
echo -e "  ${CYAN}iPhone/iPad${NC}     : open HTTPS directly and accept the Safari warning, or install the CA once to remove warnings."
if [ "$SETUP_HOTSPOT" = "y" ]; then
    echo -e "  ${CYAN}Offline field URL${NC}: ${YELLOW}https://192.168.50.1${NC}"
fi
echo -e "  ${CYAN}Hotspot WiFi${NC}    : ${YELLOW}$WIFI_SSID${NC} / ${YELLOW}$WIFI_PASS${NC}"
if [ "$SONY_WIFI_ENABLED" = true ]; then
    echo -e "  ${CYAN}Sony Wi-Fi cameras${NC}: ${GREEN}Native bridge verified; register and characterize cameras in System.${NC}"
else
    echo -e "  ${CYAN}Sony Wi-Fi cameras${NC}: Not installed (USB cameras and browser Wi-Fi available)."
fi
echo -e "  ${CYAN}Application${NC}     : ${YELLOW}$APP_DIR${NC}"
echo -e "  ${CYAN}Scripts runtime${NC} : ${YELLOW}$SCRIPTS_DIR${NC}"
echo -e "  ${CYAN}Fichiers audio${NC}  : ${YELLOW}$SOUNDS_DIR${NC}"
echo ""
echo -e "  ${CYAN}Commandes rapides :${NC}"
echo -e "    ${YELLOW}sync_gps.sh${NC}                                  # GPS time sync"
echo -e "    ${YELLOW}calcul_eclipse.sh --lat X --lon Y --tz 2${NC}    # Calcul C1..C4"
echo -e "    ${YELLOW}start_portal.sh${NC}  /  ${YELLOW}stop_portal.sh${NC}          # Portail web"
echo ""
echo -e "  ${YELLOW}➤  Lancer le portail : ${YELLOW}start_portal.sh${NC}"
echo ""

if [ "$REBOOT_NEEDED" = "true" ]; then
    echo -e "  ${YELLOW}⚠  Reboot required (hostname changed).${NC}"
    read -p "  Reboot now? (y/n): " DO_REBOOT
    [ "$DO_REBOOT" = "y" ] && reboot
fi
