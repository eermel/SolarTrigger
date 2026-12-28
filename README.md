# Solar Trigger

Autonomous multi-camera photography controller for total solar eclipses, designed to run on a Raspberry Pi without Internet access in the field.

Solar Trigger calculates local eclipse circumstances, prepares photographic sequences and controls up to **four independent imaging rigs**. The Raspberry Pi runs the scheduler, equipment workers and web server. An iPad, iPhone or computer is simply a browser-based command and display terminal: closing the browser does not stop an admitted photographic sequence.

**Current release candidate:** [1.0.0-rc7](https://github.com/eermel/SolarTrigger/tree/1.0.0-rc7)

## Main features

- Offline calculation of eclipse contacts from local astronomical datasets, observation coordinates and timezone.
- GPS synchronization of the system clock and observation location.
- Up to four configurable RIGs, each with a camera, optical configuration and optional mount and electronic automatic focuser (EAF).
- USB camera control through libgphoto2 and compatible Sony Wi-Fi camera control through the Sony Camera Remote SDK.
- Camera capability discovery, measured timing characterization, reference reuse and real-camera validation.
- Configurable exposure sequences for partiality, diamond rings and totality, with exposure optimization and characterized single-shot or bracket capture strategies.
- Independent RIG start, stop and emergency totality override, plus a global STOP ALL command.
- Eclipse timeline with UTC and local times, current/next phase and countdown; individual capture counters and logs, and a General log for shared events.
- Global voice announcements independent of individual RIG execution.
- Autonomous runtime supervision, rate-limited recovery and versioned offline updates with rollback.
- Optional export and community submission of saved camera characterizations.

## Supported equipment and limitations

| Equipment | Supported configuration |
| --- | --- |
| Host | Raspberry Pi running 64-bit Raspberry Pi OS Lite / Debian with systemd. The Pi 3 has been used for field-development tests. |
| Operator interface | Web browser on iPad, iPhone or computer, over the local network. No dedicated client application is required. |
| USB cameras | libgphoto2-compatible DSLR and mirrorless cameras, subject to model-specific capability discovery and timing validation. |
| Wi-Fi cameras | **Sony only**, for models and network control modes supported by the Sony Camera Remote SDK and qualified by Solar Trigger. |
| GPS | Supported USB NMEA receiver, gpsd-compatible source, or compatible smartphone location/time data via the HTTPS portal. |
| Mounts | Compatible INDI mounts and supported OnStep equipment. Device discovery does not establish that every INDI driver or function is usable. |
| Non-controlled mounts | Unconnected or manually controlled mounts, including alt-azimuth mounts and ordinary photographic tripods: select **None** for mount control. Solar Trigger will not control or track the mount. |
| EAF | Supported INDI or ZWO EAF devices; availability depends on the device and driver/SDK. |

A detected camera is not necessarily ready for eclipse photography. Some settings may be read-only, unavailable or require manual adjustment. Native bracketing is used only when supported and characterized; do not assume that USB and Wi-Fi have identical capabilities.

The release includes existing **USB profiles and timing references for Nikon D850, Sony A6600 and Sony A7 V**, plus a measured **Sony A7 V Wi-Fi model reference**. A model reference is not a qualification of every physical camera, lens, firmware or memory card. Validate the real equipment before using it. Other models require their own characterization or an approved compatible reference. Dedicated astronomical camera acquisition is not a qualified feature of RC7.

The application does not control a solar filter. The operator remains responsible for the equipment, filter changes and safe observation; audio reminders are not a physical safety interlock.

## Architecture and field network

```text
iPad / iPhone / computer
          |
     Local Wi-Fi / LAN
          |
    Raspberry Pi — HTTPS portal (nginx / Flask)
          |
      Runtime RPC
          |
    Autonomous runtime
     |     |       |
     |     |       +-- GPS, audio and astro-equipment services
     |     +---------- Independent RIG schedulers / camera workers
     +---------------- Persistent configuration and run state

Camera connections:
  USB cameras     <-- USB / libgphoto2 --> Raspberry Pi
  Sony Wi-Fi      <-- local network / SDK --> Raspberry Pi
```

The local Wi-Fi network serves **both** the operator interface and optional Sony camera control. USB-only installations can use the Pi hotspot too. An external local router is an alternative; the Pi, browsers and network cameras must be able to reach each other. Ethernet Internet access is normally needed during initial installation and system maintenance, not during an eclipse.

The runtime owns execution, clock anchoring, hardware admission and capture state. The browser does not make scheduling decisions. Captures are phase-driven; a failed or ambiguous capture is never blindly replayed. A scheduler may recover repeatedly for future scheduled slots, or resume a persisted Emergency Totality override, when the previous camera lease is proven safe to abandon. Recovery is rate-limited and remains subject to STOP and the original execution window, not a guarantee of uninterrupted capture. After a Pi reboot, automatic recovery additionally requires fresh local GPS UTC and verified frozen inputs; an unbounded standalone emergency run is never resurrected automatically. Global audio is separate from individual RIG recovery and override. See the [runtime resilience contract](docs/TRIGGER_RUNTIME_RESILIENCE.md) for precise guarantees and limits.

## Installation

Follow the **[fresh Raspberry Pi installation guide](docs/INSTALL_RASPBERRY_PI.md)** for OS preparation, networking, package building, installation and verification.

The application is distributed as a fresh-install ZIP or an update ZIP, not a Raspberry Pi OS image. From a clean checkout of the desired release on a development machine:

```bash
git clone --branch 1.0.0-rc7 https://github.com/eermel/SolarTrigger.git
cd SolarTrigger

python3 tools/build_fresh_install_package.py 1.0.0-rc7
python3 tools/build_update_package.py 1.0.0-rc7

sha256sum dist/*1.0.0-rc7.zip
```

Transfer `dist/solartrigger-install-1.0.0-rc7.zip` to the freshly prepared Pi, verify its checksum, then follow the installation guide:

```bash
sudo apt update
sudo apt install -y unzip
unzip ~/solartrigger-install-1.0.0-rc7.zip -d "$HOME"
cd ~/SolarTrigger-1.0.0-rc7
sudo bash install.sh
```

**Optional Sony Wi-Fi support:** the archive contains Solar Trigger's C++/CMake bridge sources, not Sony's proprietary SDK or a precompiled bridge. Obtain the licensed Linux SDK for the target architecture. The installer can use a supplied SDK ZIP, an existing local SDK or, with explicit consent, the pinned ARM64 archive from the project mirror. It compiles and verifies the native bridge on the target machine. USB camera control and browser Wi-Fi do not require the Sony SDK.

The native bridge is source-based and can be built on other Linux hosts with the matching SDK and dependencies; the full system installer is Raspberry Pi OS/Debian-oriented. Other distributions and architectures require qualification.

After installation, connect to the local network and open `https://<hostname>.local`, the Pi's LAN IP, or `https://192.168.50.1` when using the default Pi hotspot. Follow the guide to verify and trust the local HTTPS CA.

## Operator workflow

Read the editable [English user manual (Word)](docs/Solar_Trigger_User_Manual.doc) for detailed operating instructions.

| Tab | Action |
| --- | --- |
| **System** | Discover USB equipment, register compatible Sony Wi-Fi cameras, characterize and validate cameras. |
| **Devices** | Enable and configure each RIG, assign its camera, set the focal length source and select optional mount/EAF devices. |
| **Sync GPS** | Synchronize the Pi clock and observation location; verify UTC and local time. |
| **Eclipse** | Calculate and save local eclipse circumstances. |
| **Photo Setup** | Configure and save the photographic settings for each phase. |
| **Expo. Opt.** | Configure and save exposure optimization. |
| **Camera** | Review settings and remote/manual capabilities, check battery and card, synchronize supported camera clocks and take a test photo. |
| **Controls** | Check connected mounts and EAF devices if used. |
| **Trigger** | Select files and mode, APPLY the configuration and manually START each required RIG. Monitor the timeline and per-RIG logs. |

### Trigger modes

| Mode | Purpose |
| --- | --- |
| **DEBUG** | A synthetic, accelerated eclipse scenario to test the complete capture workflow. |
| **DRY-RUN** | Rebase the selected eclipse's UTC contact times onto today's UTC date for a rehearsal. |
| **D-DAY** | Use the original eclipse circumstances and date for the actual event. |

All three modes use the same photographic execution engine. **APPLY prepares configuration; it does not start any camera.** START each RIG individually after its preflight. STOP gracefully completes the current admitted atomic PHOTO operation; STOP ALL requests a stop across all configured RIGs. Emergency totality override is an independent per-RIG operator action, not an eclipse-time correction. DEBUG and DRY-RUN may take real photographs; they are not camera-free simulations.

For exact admission, time, cleanup and emergency behavior, see the [Trigger operator guide](docs/TRIGGER_OPERATOR.md).

Run a complete offline rehearsal with the actual bodies, lenses, cards, mounts, power supply and network before eclipse day. Verify the RAW files on the cards as well as the runtime-reported frame counts. A successful software test or native handshake alone does not establish physical capture timing.

## Community camera characterizations

Help expand the reference database from **System → Camera characterization → Share camera characterization**:

1. Stop all RIGs and wait for characterization and validation to finish.
2. Refresh saved references and select a camera model.
3. Choose **Export ZIP** for an offline contribution, or **Contribute to GitHub** to submit a public issue for review.
4. For GitHub submission, authorize the application on GitHub using the displayed OAuth device code. Internet access is required only for this optional submission.

The public OAuth application identifier is included; no manual configuration or GitHub password on the Pi is needed. GitHub authorization requests the broader `public_repo` scope; use the offline ZIP if you prefer not to grant it. Review the export before publishing. The portable schema excludes camera identities, credentials, RAW images and private logs; the GitHub account name is visible on the public issue.

Contributions are checked for format, integrity and duplicate measurements. They are **review-only**, never automatically installed or accepted as permission to capture. Each physical camera still requires the appropriate qualification.

See the [community contribution and maintainer review guide](docs/CAMERA_COMMUNITY.md).

## Updates and rollback

Use **System → Advanced settings → Update** to validate and install a versioned update ZIP. Keep RIGs and maintenance jobs idle during the update. A prepared ZIP can be installed without Internet access; Solar Trigger does not automatically update itself from GitHub.

The immutable release and persistent data are separate:

| Location | Purpose |
| --- | --- |
| `~/solar-eclipse-trigger-prod` | Active release symlink |
| `~/solartrigger/releases/<version>` | Installed versions and rollback targets |
| `~/solartrigger/var` | Persistent settings, camera registration, local characterization, generated files and logs |
| `~/solartrigger/venv` | Shared Python environment |
| `/opt/solartrigger/sony-sdk/SimpleCli` | Optional locally supplied Sony SDK |

RC7 builds and checks the bridge from source on Sony-enabled release updates. This includes updates that do not modify native sources; conditional reuse of a previously built bridge is a future optimization. Rollback reuses the already installed release. Do not patch sealed release files or delete persistent data as part of a normal update.

## Documentation

- [Installation on a fresh Raspberry Pi](docs/INSTALL_RASPBERRY_PI.md)
- [User manual (editable Word document, English)](docs/Solar_Trigger_User_Manual.doc)
- [Trigger operator console](docs/TRIGGER_OPERATOR.md)
- [USB camera characterization](docs/CAMERA_CHARACTERIZATION.md)
- [Camera timing contract](docs/CAMERA_TIMING_CONTRACT.md)
- [Sony Wi-Fi integration and qualification](docs/SONY_WIFI_MULTICAMERA.md)
- [Runtime resilience contract](docs/TRIGGER_RUNTIME_RESILIENCE.md)
- [Community camera contributions](docs/CAMERA_COMMUNITY.md)

## Development and validation

The backend is Python, with a Flask web portal and an optional native C++ Sony bridge. The local astronomical engine is independent of the browser. Versioned eclipse datasets live under `data/eclipses/`; the historical Jubier-based calculator is retained as a differential-test reference.

From the development environment with test dependencies installed:

```bash
python -m pytest -q
```

RC7's validated source commit (`cb3031a`) recorded **2,792 passed, 4 skipped, 16 subtests passed** on the development VM. Physical tests on the Pi covered USB and Sony Wi-Fi photography, portal restart during capture, watchdog and scheduler recovery, individual STOP/START and GitHub contribution. These observations are not a guarantee of compatibility with untested hardware; the live admission-blocking test for community contributions has not been separately recorded in the RC7 field campaign.

To maintain the local eclipse datasets from the repository's existing astronomical source files:

```bash
python3 scripts/eclipse_dataset_builder.py list
python3 scripts/eclipse_dataset_builder.py build-all
python3 scripts/eclipse_dataset_builder.py build-one 2027-08-02
```

`build-all` refreshes the registry of available dates; `build-one` regenerates one date without changing the registry. Review any skipped or invalid source data; do not fabricate missing elements. The differential regression suite uses Playwright/Chromium only for comparison with the historic calculator; it is not required for normal runtime operation.

```bash
ECLIPSE_DIFF_DATES=2026-08-12,2027-08-02 \
python -m pytest -q tests/test_diff_jubier_vs_python.py
```

## Feedback

For bugs and suggestions, open an [issue on GitHub](https://github.com/eermel/SolarTrigger/issues). Include the release version, camera model and connection type, relevant diagnostic messages and steps to reproduce. Do not publish camera passwords, OAuth tokens or identifying device information.
