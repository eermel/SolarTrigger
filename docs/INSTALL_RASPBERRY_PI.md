# Solar Trigger — Fresh Raspberry Pi installation

This is the production installation procedure, not the developer/demo
deployment. The Raspberry Pi runs the autonomous scheduler, hardware workers
and web server. The iPad, iPhone or computer is a browser-based command/display
terminal; closing the browser does not stop an admitted sequence.

## 1. Prepare the equipment and network

- A Raspberry Pi with a fresh **64-bit Raspberry Pi OS Lite** installation on
  a microSD card or other supported boot medium. A display/desktop environment
  is not required. The installer targets Raspberry Pi OS/Debian and systemd.
- Configure a normal user account with SSH access and sudo privileges. Use
  a reliable power supply and sufficient storage for system updates and
  compiling C++ on the Pi.
- Ethernet access to the Internet during installation (APT, Python packages,
  and, if required, libgphoto2 source compilation). Normal field operation
  does not need Internet access.
- USB cameras supported by libgphoto2, or compatible Sony Wi-Fi cameras
  supported by the Sony Camera Remote SDK. Wi-Fi camera control is **Sony
  only**; Wi-Fi browser access is available regardless of camera brand or
  transport.
- A supported USB GPS receiver for offline UTC and position synchronization.
  Optional: compatible INDI/OnStep mounts and ZWO EAF equipment. A normal
  photographic tripod or non-controlled mount is also usable by selecting
  **None** for mount control. Do not select an unconnected mount as a
  pilotable device.

### Local field network

The local Wi-Fi network has two independent purposes:

1. Operator access to the web interface from an iPad, iPhone or laptop.
2. Camera control for compatible Sony network cameras, if used.

The Pi can host its own access point, so no router or Internet service
is required in the field. The Pi hotspot is also the recommended offline
network mode when using a compatible smartphone's GPS through the HTTPS
portal. The smartphone must provide a valid location; browser access does
not by itself imply GPS availability.

```text
 Ethernet (installation / updates)       USB GPS / USB cameras / astro gear
                 |                                   |
                 +------------ Raspberry Pi ---------+
                        local Wi-Fi 192.168.50.1
                           /       |      \
                   iPad/iPhone     PC     Sony Wi-Fi camera(s)
```

With the built-in hotspot, clients receive addresses in the
`192.168.50.0/24` subnet. Use a unique WPA2 password and the correct regulatory
country for the observation location. The existing installer offers an
optional hotspot; it does not depend on having a Sony camera. The included
hotspot does not promise Internet forwarding.

Alternatively, use an external local router/access point and attach the Pi
and all devices to the same reachable LAN. Do not enable client isolation
between the Pi and the cameras or browsers. Do not use the same subnet for
both independent Ethernet and Wi-Fi networks. Do not expose Solar Trigger to
the public Internet.

## 2. Build the fresh installation ZIP on the development machine

Use the repository's `main` branch, with a clean working tree. A development
virtual environment or a running Flask server is not required for packaging.

```bash
cd ~/dev/solar-eclipse-trigger
git switch main
git pull --ff-only origin main
git status --short
```

If there are local changes, resolve them before building. Choose the actual
release version (a semantic version, not a Git commit hash):

```bash
read -r -p "Release version (e.g. 1.0.0-rc1): " VERSION
python3 tools/build_fresh_install_package.py "$VERSION"
ZIP="dist/solartrigger-install-$VERSION.zip"
sha256sum "$ZIP"
```

Transfer the ZIP to the Pi over Ethernet, for example:

```bash
scp "$ZIP" airone@trigger1:~/
```

Replace `airone@trigger1` with the account and hostname chosen when preparing
the new Pi. The ZIP is the application payload; it is not an OS image and
does not contain all system/Python dependencies or the proprietary Sony SDK.

## 3. Optional: obtain the Sony Camera Remote SDK ZIP

Skip this section when using only USB cameras. The local browser Wi-Fi network
will still work.

The Solar Trigger archive contains the project's bridge C++/CMake sources, not
a precompiled Sony executable or the proprietary SDK. Obtain the official SDK
separately from [Sony's SDK licence page](https://support.d-imaging.sony.co.jp/app/sdk/licenseagreement_d/en.html)
and accept the licence before using it. Select the matching Linux SDK for the
target architecture (`uname -m`; a 64-bit Pi typically reports `aarch64`).

The ARM64 archive used for the successful Pi 3 native build and IPC hello test is
`CrSDK_v2.02.00_20260610a_Linux64ARMv8.zip`. Either let STEP 3d download the
pinned archive from the Solar Trigger project mirror after explicit licence
and download confirmation, or copy the **original ZIP, without extracting
it**, into the operator's home directory on the Pi (or the extracted Solar
Trigger installation directory). For example:

```bash
scp CrSDK_v2.02.00_20260610a_Linux64ARMv8.zip airone@trigger1:~/
```

Its reference SHA-256, measured from the archive used for the Pi 3 test, is:

```text
556a80b237af4010da85e1f6280e8f57286d3cdbec498388624b3e43f50904f5
```

This digest is not a Sony signature. Other SDK files (including x86-64 Linux)
require a trusted SHA-256 supplied by the operator and matching 64-bit ELF
architecture. Different SDK versions and hardware still require qualification.

During STEP 3d, the installer:

- Reuses an existing root-owned SDK after verifying its layout and architecture.
- Otherwise offers to install the local Sony ZIP. If the tested ARM64 archive
  is already in the operator's home or package directory, the default is Yes.
  Enter the path of a different downloaded ZIP when appropriate.
- If the default ARM64 ZIP is absent and Sony Wi-Fi was selected, offers to
  download the pinned version from the project's mirror:
  `https://maison.erwanermel.com/solartrigger/CrSDK_v2.02.00_20260610a_Linux64ARMv8.zip`.
  Confirm that the Sony licence has been accepted and authorize the download.
  This optional download needs Internet access, runs without root privileges
  and first attempts normal HTTPS certificate validation. Only a certificate
  verification failure permits retrying that fixed URL without certificate
  validation; redirects are disabled and the fixed reference SHA-256 must
  match before the ZIP is published under its final name. No system-wide TLS
  setting is changed. The certificate should be renewed by the mirror owner.
- Verifies the SHA-256 again during installation, safely extracts the nested
  `SimpleCli.zip` and installs only the needed headers and complete SDK
  library/adapter directory under `/opt/solartrigger/sony-sdk/SimpleCli`.
  It never overwrites an existing SDK or a local archive.
- If the operator declines, installs without Sony Wi-Fi camera control.

STEP 5b compiles the native bridge on the target machine with one build job,
installs its SDK runtime libraries beside the bridge, and checks its native
IPC hello handshake without taking a photo. The generated artifacts enter the
immutable release manifest. If Sony Wi-Fi was selected, any SDK preparation,
compilation or handshake failure aborts installation; there is no mock fallback.

The bridge build is source-based and not tied to Raspberry Pi hardware.
Compilation on other Linux hosts is possible when the compiler, system
dependencies and an officially supported matching Sony SDK are available.
The complete system installer (hotspot, GPIO/platform services, systemd,
package names) is Raspberry Pi OS/Debian-oriented; other distributions are
not qualified by this procedure.

## 4. Install on the fresh Pi

Keep the SSH session on Ethernet. Enabling the hotspot changes the Wi-Fi
interface configuration, which can disconnect a Wi-Fi SSH session.

```bash
sudo apt update
sudo apt install -y unzip
read -r -p "Release version copied to the Pi: " VERSION
ZIP="$HOME/solartrigger-install-$VERSION.zip"
sha256sum "$ZIP"
unzip -t "$ZIP"
unzip "$ZIP" -d "$HOME"
cd "$HOME/SolarTrigger-$VERSION"
sudo bash install.sh
```

Compare the ZIP SHA-256 with the development machine's result before running
the installer. Run the installer through sudo from the intended normal
operator account, not from a root login.

During installation:

- Choose a hostname (default `solareclipse`).
- Answer **y** to the hotspot question if the Pi will host the field network.
  Configure the country, SSID and a strong non-default password. A local
  access point is useful with USB cameras too.
- Accept the libgphoto2 source build if requested and needed for your USB
  camera support. The installer verifies the native gphoto2 camera table
  and builds the Python bindings against the same libgphoto2.
- A standard INDI installation is included; the optional ZWO driver/SDK
  depends on the device and available system packages. For the direct ZWO
  SDK fallback, see `vendor/eaf_sdk/README.txt` in the extracted ZIP.
- At STEP 3d, enable Sony Wi-Fi camera control if required and confirm the
  downloaded SDK ZIP; extraction and verification are automatic.
- Allow the native Sony bridge build at STEP 5b to finish. The build is
  single-job to limit memory consumption. The final summary explicitly reports
  whether the native bridge was verified or Sony Wi-Fi was skipped.
- Reboot when requested, and reconnect using the new hostname if renamed.

The installed application and persistent data are separate:

| Location | Purpose |
| --- | --- |
| `~/solar-eclipse-trigger-prod` | Symlink to the active immutable release |
| `~/solartrigger/releases/<version>` | Installed versions and rollback targets |
| `~/solartrigger/venv` | Shared Python environment |
| `~/solartrigger/var` | Persistent settings, logs, camera registry, characterization and generated data |
| `/opt/solartrigger/sony-sdk/SimpleCli` | Optional locally supplied Sony SDK |
| `/run/solartrigger/runtime.sock` | Local runtime command socket |

Never patch binaries into a sealed release. Do not delete `var/` when
updating or rolling back.

## 5. Verify the installation

After reboot:

```bash
systemctl is-active solartrigger-runtime.service solareclipse.service solartrigger-indi.service nginx
systemctl is-enabled solartrigger-runtime.service solareclipse.service solartrigger-indi.service nginx
readlink -f ~/solar-eclipse-trigger-prod
cd ~/solar-eclipse-trigger-prod
~/solartrigger/venv/bin/python - <<'PY'
from backend.runtime_rpc import RuntimeClient
print(RuntimeClient("/run/solartrigger/runtime.sock").call("ping"))
PY
sudo journalctl -u solartrigger-runtime.service -u solareclipse.service -b --no-pager -n 80
```

For a Sony Wi-Fi installation, also check:

```bash
test -x native/sony_sdk/build-native/sony-sdk-bridge
ldd native/sony_sdk/build-native/sony-sdk-bridge
```

The service is ready to configure equipment; successful startup does not
establish a camera's timing capability or qualification.

The ZIP includes the existing USB profiles and timing data for Nikon D850,
Sony A6600 and Sony A7 V, plus the measured A7 V Wi-Fi model reference. A
freshly registered A7 V Wi-Fi can use **Validate reference** rather than
repeat the full model measurements (42 physical reference-check RAW and 17
timed-validation RAW with the current reference plan). No camera-specific
validation or credentials are shipped. Existing local measurements take
precedence over the bundled references.

Connect the iPad/iPhone to the chosen local Wi-Fi network and open
`https://<hostname>.local`, or `https://192.168.50.1` with the Pi hotspot.
On an external router, use the Pi's actual LAN IP or hostname. The locally
generated HTTPS CA is available at
`http://<hostname>.local/solartrigger-ca.crt`. Transfer and verify that
certificate on a trusted network; install and explicitly trust it on the
operator device if needed. Do not enter camera credentials on an unverified
connection. The CA is retained in persistent data.

For hotspot troubleshooting: `sudo journalctl -u hostapd -u dnsmasq -b`.
For a USB device that is already claimed, use the portal's discovery instead
of running gphoto2 concurrently with an owning runtime worker.

## 6. Initial application setup

Use the [operator manual](Solar_Trigger_User_Manual.doc) for the application
screens and detailed interactions.

1. **System** — Refresh USB devices. Connect any compatible Sony Wi-Fi camera
   to the local network and enable PC Remote/compatible network remote control
   and access authentication. Discover it under **WIFI Device Registration -
   SONY ONLY**, verify the physical identity/fingerprint, then register with
   its camera credentials.
2. **System — Camera characterization** — Select each camera and use
   **Characterize & Validate**. For a known Sony model, validate the existing
   reference for that physical body; for a USB camera with existing timing,
   use **Discover capabilities (no photos)** if functional mappings alone
   need updating. Confirm the full measurement RAW count when prompted.
   Characterization/validation must finish successfully; do not assume
   registration alone makes the camera operational.
3. **Devices** — Configure up to four enabled RIGs, camera assignment,
   automatic/manual focal length source, optional mount and EAF. Refresh
   devices explicitly after hardware changes.
4. **Sync GPS** — Synchronize the Pi clock and position using the selected
   source. Verify **GPS SYNC**, UTC and local time.
5. **Eclipse**, **Photo Setup**, **Expo. Opt.** — Calculate the observation
   circumstances, configure exposures and optimization, and save files with
   meaningful names.
6. **Camera** — Read information, apply eclipse settings, make any indicated
   manual adjustments, verify memory card/battery, synchronize the camera
   clock with the verified reference if supported, then take a test photo.
   Camera clock synchronization uses local camera time; GPS metadata writing
   is not guaranteed.
7. **Controls** — If using controlled astronomy equipment, check the mount's
   position, time and manual movement and EAF travel before the sequence.
8. **Trigger** — Select the configuration files, select DEBUG, DRY-RUN or
   D-DAY and click APPLY. This prepares configuration, not capture. START
   each RIG explicitly. Verify each RIG log and the General log. Test
   graceful STOP / STOP ALL and the emergency override on a rehearsal, not
   for the first time on eclipse day.

Run a complete rehearsal with the actual power supply, cards, optics, camera
firmware and Wi-Fi placement. Confirm real RAW files and timing, including
the partial phases, totality and recovery from disconnection. Disconnect
Ethernet and verify that the browser, GPS and camera operation all work
without Internet access.

## 7. Future updates and rollback

From a clean `main` checkout on the development machine:

```bash
read -r -p "New release version: " VERSION
python3 tools/build_update_package.py "$VERSION"
sha256sum "dist/solartrigger-update-$VERSION.zip"
```

Use the **System** update interface to validate and install the new ZIP while
all RIGs and characterization jobs are idle. Ethernet Internet access is
needed for system/online updates, but a prepared application ZIP can be
installed locally without Internet. The compiler and SDK must already exist
on the Pi for a Sony-enabled update.

The release updater checks the package hashes, compiles the new bridge from
the new release's sources, verifies the native handshake and hashes the
derived runtime files before sealing and activating the release. A failed
build leaves the previous active release selected. Do not discard the local
SDK on a Sony-enabled installation. Rollback reuses the already built bridge
in the selected previous immutable release; it does not recompile it.

**Enable Sony Wi-Fi on an existing USB-only release:** from the extracted
new trusted installation package, prepare the licensed SDK without changing
the active release:

```bash
sudo /usr/bin/python3 -I install/prepare_sony_sdk.py \
  "$HOME/CrSDK_v2.02.00_20260610a_Linux64ARMv8.zip"
```

For other SDK filenames/architectures, add `--sha256 <trusted-digest>`. If
the SDK is already installed, use `sudo /usr/bin/python3 -I
install/prepare_sony_sdk.py --check` instead. Then apply a new versioned update
ZIP using the normal System update procedure; the updater compiles the bridge
from sources. This does not require reinstalling Raspberry Pi OS or modifying
a sealed release.

**Migration from an older installed release updater:** the old root helper
does not contain the Sony build step. Before the first source-based update,
install the compiler prerequisites and refresh the root-owned helper from
the verified new source checkout/package while the system is idle:

```bash
sudo apt update
sudo apt install -y build-essential cmake pkg-config libusb-1.0-0 libudev1
# Run from the extracted NEW trusted fresh-install ZIP's root directory:
sudo install -o root -g root -m 0755 \
  install/solartrigger-release-update /usr/local/sbin/solartrigger-release-update
```

Then use the normal update procedure. A rollback to a version that predates
Sony source-build support will not provide that bridge unless that particular
release already contains it. Do not run the fresh installer over a live
production installation.

## 8. Acceptance criteria

Installation is not field qualification. Record the OS and architecture,
release/version and commit, SDK version if applicable, USB/INDI detection,
GPS synchronization, each camera's characterization result, actual RAW
files and the result of a complete offline rehearsal. In particular, verify
native SDK build and runtime linkage on the target Linux architecture:
mock tests and successful ZIP generation alone cannot establish this.
