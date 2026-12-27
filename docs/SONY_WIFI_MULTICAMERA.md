# Sony Wi-Fi multicamera — increment 1 (diagnostic foundation)

Base: SolarTrigger 0.9.5, commit `ecdb03b6026c294a88a9e5c0df3e1c8e3dca5d30`.
Target branch: `sony/wifi-multicamera`. Native base: SonyRemoteLab 0.2.0.

## Scope

- Import the tested lab source under `native/sony_sdk/` without proprietary Sony headers/libraries.
- Build a new noninteractive `sony-sdk-bridge` executable from the existing C++ core. Retain the original diagnostic CLI.
- One bridge process owns at most one Wi-Fi camera. A private Unix socketpair connects it to Python. No public socket listener or shell invocation. Requests are bounded, newline-framed, with hex-encoded argument fields; replies are JSON. Protocol handshake requires explicit mock opt-in. Transport failure closes the session; no replay.
- Normalize the SDK-reported MAC as identity. A per-MAC interprocess lock prevents duplicate ownership by bridges of the same Unix account. A shared lock excludes the original lab CLI of that account. Other software, other Unix accounts and other transports are not covered by these locks.
- Retrieve the fingerprint automatically at registration. Require the exact saved value at reconnect/update. No silent fingerprint replacement. Initial trust is TOFU: use a trusted isolated network and physically controlled camera; this does not authenticate the very first presented identity independently.
- `backend/sony_camera_registry.py` owns private records under `var/state/sony_cameras/` (directory 0700, files 0600). One atomic per-MAC private record combines metadata and authentication. Public projections omit all three authentication fields. The password is **not encrypted at rest**. No secrets in command-line arguments, browser storage, Git or public views. File writes use fsync + atomic replace. No registration on unsuccessful connection or missing essential property readback.
- Retain the lab's pending capture markers and logs in `~/.sony-remote-lab/` for the diagnostic increment. An inherited ambiguous capture remains blocked, even across a process restart. The diagnostic bridge intentionally does not auto-clear it or replay a capture. Persistent marker/log placement and reset/migration must be integrated with SolarTrigger before production.

No existing SolarTrigger runtime, Flask, USB driver, scheduler, worker, installer or UI code is changed in this increment. Existing `CameraWorkerRuntime`/`ProcessCameraWorker` already supervise one camera per rig; integrate the bridge under this owner, not a competing scheduler. This diagnostic bridge is not yet a `CameraPlugin`. Native SDK multiprocess compatibility, discovery during other active sessions, network recovery and performance must be qualified on the Pi. No automatic reconnect supervisor or real-time prepared-token/deadline contract in this increment. `auto_connect` is persisted configuration, not an active supervisor. IP reporting is pending verification of the available SDK API. Capture timings are callback timings, not physical shutter latency or proof of RAW file contents.

## Simulator validation

From the repository root:

```bash
./native/sony_sdk/build.sh mock
python -m pytest -q tests/test_sony_sdk_bridge.py \
  tests/test_camera_process_worker.py \
  tests/test_camera_worker_runtime_identity.py \
  tests/test_camera_service_identity_binding.py \
  tests/test_camera_ipc_server_protocol.py
```

The native bridge simulator presents four independent network cameras, with test-only credentials. Tests check persistent registration, pin mismatch, rejected credentials, public projection, permissions, exclusive camera ownership, parallel capture callbacks and containment after a killed process. A simulator cannot establish real Sony compatibility or real-time performance.

## Hardware qualification (separate development checkout on the Pi)

Do not run during a live plan. Close SonyRemoteLab and other camera owners; never change the production checkout just to run these diagnostics. Use the already-installed Sony SDK 2.02.00. The build script copies the SDK runtime libraries locally into the build directory (ignored by Git); no proprietary SDK sources/binaries are distributed here.

```bash
./native/sony_sdk/build.sh native
python3 -m tools.sony_sdk_probe discover
```

Use the discovered MAC (not an IP or a list index):

```bash
python3 -m tools.sony_sdk_probe register 00:11:22:33:44:55
python3 -m tools.sony_sdk_probe status 00:11:22:33:44:55
```

Replace the illustrative MAC with the actual discovered value. Registration prompts locally for the name and username and masks the password; do not share credentials in logs or chat. Status opens a fresh process with saved credentials, reads the current state and power, then disconnects. Registration tests authentication and property readiness but takes no picture. Only after these steps succeed, an explicit diagnostic capture is possible:

```bash
python3 -m tools.sony_sdk_probe capture 00:11:22:33:44:55 --count 1 --yes
```

It changes MF/RAW/card/drive settings, retains RAWs on the camera and does not restore prior settings. A capture failure is not automatically repeated. Do not clear pending markers just to make a test pass.

## Approved registration UI specification (not yet implemented)

Location: existing Add Devices screen. All visible strings in English.

- Title: `Sony Camera Registration`
- Automatically discovered: `Camera model`, `MAC address`, `IP address`, `Fingerprint` (`Automatically retrieved` after retrieval).
- Editable: `Camera name`, `Username`, `Password` (masked).
- Help: `Where to find your credentials` followed by **one line**: `MENU → Network → Network Option → Access Authen. Info`
- Note: `Credentials are stored locally for automatic reconnection.`
- Buttons: `Cancel`, `Register camera`.
- No visible SSH terminology. No manual fingerprint, MAC or IP entry.
- Registration, persistence, reconnect decisions and error state remain authoritative in the backend. The UI only sends commands and displays public views. Add auth/registration API ownership guards before exposing this registry to the UI.

## Next increments

1. Native build and Wi-Fi probe on the Pi. Verify simultaneous SDK processes with supported bodies, including discovery while sessions are connected.
2. Integrate ownership, discovery/registration and per-rig session supervision into existing runtime. Qualify identity selection, parent death, offline reconnect, uncertain capture quarantine and no cross-rig interference. Define deadline-aware prepare/trigger tokens without the lab pre-capture polling/quiet-period delay in the critical path.
3. Implement and qualify Sony SDK profile/characterization/timing contracts per camera and transport. Preserve existing USB backend unchanged.
4. Wire approved registration UI and test backend access controls. Add IP readback only from a verified SDK or validated network source. Establish clock sync from trusted UTC, power reporting and offline deployment/reset behavior.
5. Endurance and four-camera real-hardware eclipse rehearsal; verify files and physical timing independently.

## Increment 2 — persistent diagnostic supervision

Base: `8795e74b51226645a49570121fa97eafc59ae36b` (increment 1).

`SonySessionSupervisor` maintains one bridge per registered MAC with independent
operation and lifecycle locks. A cached public snapshot distinguishes connection,
property readiness, idle state, battery, pending capture and reconciliation.
The monitor never initiates a capture. It skips polling while an explicit
capture owns the operation lock. An idle process crash triggers a bounded-backoff
reconnect; native network recovery is attempted before replacing a process.
An inherited pending capture is never automatically cleared or replayed. A
connection failure that might mean rejected credentials enters ATTENTION rather
than repeatedly attempting authentication. This conservative policy can require
operator intervention after an ambiguous transient connection failure.

Phase 3A removes hotspot telemetry and SSID. IP comes from the Sony discovery
object via GetIPAddressChar(), and is never persisted as identity. After a
link fault or generation change it is unknown until a fresh discovery and
connection. No enumeration during active sessions is introduced here.
Native SDK compilation and IP readback require Pi qualification.

The `watch` probe is the current diagnostic owner. It maintains sessions for up
to four cameras and prints JSONL observations. The optional capture at the end
is a new, explicit test (never a retry), using the same open sessions. It is not
a scheduler primitive or a production service. Example, on the separate Pi
checkout, outside any live plan, with SonyRemoteLab closed:

```bash
./native/sony_sdk/build.sh native
python3 -m tools.sony_sdk_probe watch 0C:80:2F:6E:FC:CF --seconds 120 --poll 2
```

First check stable READY state, battery and SDK discovery IP. No credentials should be sent in diagnostic output.
For a second idle recovery test, turn off the camera Wi-Fi after READY, restore
it after 10 seconds, and observe recovery. Only after a stable READY state has
returned, a separate explicit test may request a new capture on the supervised
session at the end of the observation window:

```bash
python3 -m tools.sony_sdk_probe watch 0C:80:2F:6E:FC:CF --seconds 120 --poll 2 --capture-after 1 --yes
```

If the state is BLOCKED or ATTENTION, stop and inspect; never delete capture
markers to force a pass. Existing credentials and the phase-1 registry layout
are retained. Native rebuild and address readback for phase 3A remain to be verified.
No production worker, scheduler, UI or USB driver is modified in this increment.

Simulator tests (including increment 1 regressions):

```bash
./native/sony_sdk/build.sh mock
python -m pytest -q tests/test_sony_session_supervisor.py tests/test_sony_sdk_bridge.py \
  tests/test_camera_process_worker.py tests/test_camera_worker_runtime_identity.py \
  tests/test_camera_service_identity_binding.py tests/test_camera_ipc_server_protocol.py
```

### Phase 3B — worker integration and guarded diagnostic captures

An explicit `sony_sdk` camera binding selects the Sony worker service in the
existing per-RIG process worker. Each reconciled Sony owner starts its own
session monitor and bridge. Duplicate MAC bindings and reserved Sony identities
routed to gphoto are rejected. An idle dead Sony child is restarted with bounded
backoff; no failed capture is replayed. A USB-only IPC scope remains available.
The current runtime still needs to be reconciled by its caller; this increment
does not add a separate boot daemon or modify the UI.

Production capture and plan IPC for Sony Wi-Fi remain intentionally blocked
(`SONY_WIFI_PROFILE_REQUIRED`) until transport-specific characterization,
exposure settings and timing contracts are implemented and qualified. The
private worker diagnostic route is not exposed as a production IPC operation.
It prepares explicit RAW/card/MF/ISO100/drive/shutter settings and validates a
single-use token against process and native session generations, counters,
settings and a monotonic admission deadline. A durable pending marker prevents
replay after ambiguous release. The diagnostic still uses the lab quiet period;
it does not establish a physical shutter timing guarantee. Settings are not
restored. No capture is initiated by the supervisor itself.

On the separate Pi development checkout, with other owners closed:

```bash
python3 -m tools.sony_worker_probe 0C:80:2F:6E:FC:CF --seconds 30 --poll 2
```

Only after readiness is confirmed, explicitly approve a new diagnostic capture:

```bash
python3 -m tools.sony_worker_probe 0C:80:2F:6E:FC:CF --seconds 30 --poll 2 --capture-after 1 --shutter 1/125 --yes
```

The shutter fraction must match a supported SDK value; unsupported values are
rejected, not rounded. Verify the RAW on the card separately. Do not clear
pending markers merely to obtain a passing test. Real multi-camera qualification,
production profile integration and native timing remain outstanding.

## Lot 3C / 4 — integration candidate (not production-qualified)

The System/Add Devices screen now exposes Sony discovery and registration; the
registered MAC can be selected in the existing RIG Devices selectors. The
portal exposes `GET /api/sony-wifi/list`, `GET /api/sony-wifi/status`, and JSON
`POST /api/sony-wifi/discover` and `/register`. The actual registry and capture
ownership remain server-side. The registration request uses the existing runtime
admission lock and rejects a camera already bound to a RIG. Public responses
omit credentials and the actual fingerprint. The installed nginx TLS proxy is
recognized only for a loopback upstream. Use the existing trusted local network;
this is not a new account/authentication system. USB inventory still works when
the Sony registry is unavailable. A failed runtime reconciliation after binding
is explicitly reported as a saved configuration with unavailable runtime.

The Camera screen displays the worker's cached connection state, current SDK
IP when known, battery/power and whether production is permitted. A registered
camera is bindable but not necessarily reachable or qualified. The runtime
reconciles configured Sony cameras during startup, not upon opening the web page.

### Single-exposure characterization and production primitive prototype

The new bridge operations `prepare_production(shutter_code, iso, aperture_code)`
and `fire_production(token, timeout, deadline_ns)` are distinct from the lot 3B
diagnostic operations. They enforce manual exposure, Daylight, MF, RAW, card
slot 1, single drive, ISO, shutter and (when nonzero) aperture, with readback
and a generation-bound single-use token. The production variant removes the
artificial pre-release 400 ms lab quiet delay, but retains final hardware
readback, durable pending-marker admission and the post-capture settle. It has
no automatic capture retry. Native SDK compilation remains to be verified on
the Pi. The simulator is not hardware evidence.

The exclusive development tool measures prepare and PHOTO wall time and the
SDK callback/card-idle evidence for each requested, advertised exposure cell.
It uses the same native bridge as the runtime and a pinned registered identity.
The candidate profile is stored atomically under
`var/generated/camera_profiles/sony_wifi/models/<SHA256-of-exact-SDK-model>.json`
with the measured source MAC, model, transport, raw observations and v3 timing budgets. No USB profile
is reused. Each cell requires at least three successful observations; a failed
capture aborts publication. The budget policy is `ceil50(max * 1.10 + 50 ms)`.
The V3 timing law estimates finite exposures independently of the measured cells. Aperture code zero
explicitly means a fixed/manual aperture not controlled by the SDK.

With all SolarTrigger camera owners stopped, no active plan, and a real native
bridge built, run the following using the same Unix account as SolarTrigger:

```bash
python3 -m tools.sony_wifi_characterize characterize YOUR_MAC \
  --shutter 1/125 --shutter 1/1000 --iso 100 --aperture-code 560 --repeats 3 --yes
python3 -m tools.sony_wifi_characterize show YOUR_MAC
python3 -m tools.sony_wifi_characterize test-photo YOUR_MAC \
  --shutter 1/125 --iso 100 --aperture-code 560 --yes
```

Replace `YOUR_MAC` and settings with values supported by the actual camera.
These are physical capture tests; confirm the card contents independently.
The `test-photo` command checks the computed timing budget for a currently
advertised shutter without
qualifying the camera or enabling Trigger. A failed or uncertain capture must
not be replayed and an inherited pending marker must not be deleted to force
success. A failed characterization preserves the previous candidate; it does
not change any qualified camera configuration.

**Remaining production gates:** candidate profiles are deliberately not
production profiles. Existing Sony SDK IPC leases and worker production
commands remain denied. Integration with the exact plan compiler / runtime
SET and PHOTO contract, native bracket qualification, trusted-UTC clock sync,
state-directory migration/reset handling, end-to-end file and physical timing
validation, and multicamera hardware rehearsal are not delivered in this
increment. No candidate can make the worker report `production_ready=true`.
The existing USB characterization and validation flows are unchanged.

## Lens discovery and RIG optics

The native bridge exposes selected read-only optics properties in its existing
idle health response (no extra Sony SDK transaction, capture, or SET).
`ZoomDistance` is physical focal length in 0.001 mm units, not subject focus
distance, a 35 mm equivalent, or digital zoom. The optional unit property must
not report percent. A range is exposed only if the SDK returns its UInt32 range.
Aperture is the SDK FNumber divided by 100. AF mode and advertised AF choices
are distinct: MF does not mean that a physical lens is manual-only.

The runtime has no periodic focal-length monitor. Lens discovery is explicitly
requested by selecting **Auto** or **Refresh devices** (including disabled
bound RIGs in Auto). Changing the zoom ring alone does not update the persisted
planning reference. The independent Sony connection supervisor remains active.
The only persisted planning value is **`rig.optics.focal_length_mm`**.
Optional `focal_length_mode` (preference) and `focal_length_source` (last
accepted source) contain only `auto` or `manual`, never another focal value.
Missing mode defaults to automatic on Sony SDK and manual elsewhere.
Manual entry updates this same value and opts out of automatic updates.
A confirmed unavailable lens/focal length allows manual entry; a previously
auto-derived number is cleared, while an existing manual reference is kept.
The auto preference permits reacquisition until the operator explicitly
selects or enters manual. A disconnected/stale camera never clears the last
reference. A new camera identity never inherits its predecessor's auto value.

Persistence is serialized against Trigger admission; the runtime also rejects
changes during capture IPC leases. While a Trigger is active or starting,
explicit lens discovery is rejected before contacting the worker, and the
compiled plan remains unchanged. Existing preflight identity includes
the complete persisted RIG, so a focal change invalidates a prior preflight
token instead of silently reusing stale planning inputs. Server-side UI
previews use the canonical focal length and do not accept stale browser focal
overrides for Sony SDK rigs.

Devices keeps all existing Camera, Mount and Focuser/EAF bindings and adds
lens metadata, a source selector, and the original focal length input.
A USB camera can be queried explicitly with **Detect focal length**. Only
unambiguous gPhoto widgets with explicit mm units are accepted; no EXIF photo
is taken and USB cameras are not periodically awakened. A successful read
fills the same reference; manual entry remains possible. Unsupported USB
models remain manual.

SDK compatibility and units:
- https://amarburg.github.io/sony_remote_camera_sdk/dp/dp_ZoomDistance.html
- https://amarburg.github.io/sony_remote_camera_sdk/dp/dp_FNumber.html
- https://amarburg.github.io/sony_remote_camera_sdk/dp/dp_FocusMode.html

**Physical qualification remains required.** In particular test A7 V with
100–400 at several zoom positions, MF and AF, lens removal, reconnect, Z73/manual,
two independent RIGs, and 1.4×/2× teleconverters. No teleconverter multiplier is
inferred or applied; use only the focal length reported by the camera, and
switch to manual if the reported value is not the effective physical focal length.
An absent lens name is not proof that no optical instrument is physically mounted.
Lens serial/version and range are best-effort, and AF capability is reported only
when the SDK provides affirmative evidence. The Sony Wi-Fi production capture
qualification gate is unchanged.

## Mixed single and native exposure-bracket characterization (1 EV)

The autonomous System > Camera characterization uses six representative
single exposures (1/8000, 1/500, 1/30, 1/4, 1 and 8 seconds, or nearest
advertised exposure within that range). It adds native continuous 1-EV
brackets of 3, 5, 7 and 9 frames, only when the camera advertises the
matching DriveMode and the entire predicted shutter grid. It selects the
fastest and slowest eligible centers per size, plus a partial-phase BRK3
center near 1/500. Three repetitions per cell give a maximum of
18 single photos plus 153 bracket photos (171 total), fewer if choices
are limited or centers coincide. Counts refer to physical photos.
The old exhaustive measurement grid remains available for historical analysis;
it is not used to acquire or validate a new profile.

Set the camera to Single Shooting before starting (the SDK must advertise
writable shutter speed and ISO 100). A mixed run may finish in bracket mode.
Settings are not restored. The bridge preserves final readback, single-use
tokens, capture counters, the durable uncertain-release marker and card-idle
confirmation. If shutter/ISO/aperture is writable in the current bracket,
it can be changed directly; otherwise preparation returns to Single first.
No failed capture is replayed. The mock verifies callback counts, not EXIF.

The mixed candidate uses schema 2; historical single-only candidates remain
schema 1 and readable. Each measured cell retains guarded SET and PHOTO
budgets; bracket cells include frame count, 1 EV and predicted shutter times,
not measured EXIF. Runtime admission remains blocked until operational
qualification. Per-cell budgets are retained as measurement evidence. Prediction uses the
V3 timing law, not a per-cell lookup. Verify physical RAW count and exposure
values independently.


## Shared Wi-Fi model references and physical-camera checks

A reference belongs to the exact SDK camera model and Sony Wi-Fi transport,
not to the MAC that produced its measurements. The original MAC remains
provenance; registration, credentials and session ownership remain
per-camera. Older per-MAC candidates are read without rewriting/deleting
them; exactly one valid legacy reference for a model is required when no
model file exists. Multiple distinct legacy candidates require an explicit
new characterization. A new full characterization atomically publishes
the model reference and invalidates earlier checks by reference digest.

The fresh-install and update ZIPs ship the measured A7 V (SDK model
`ILCE-7M5`, Wi-Fi) reference from 2026-12-20, including its 70 cells, 210
confirmed capture operations (426 RAW frames), original evidence and exact
reference digest `b1130e81d956634b4a7f282de467edafcadfa884d860124155b1f052e51b64a5`.
It is stored in the immutable release under
`configs/sony_wifi_references/models/`, not in a physical-camera registry.
Resolution prefers the locally characterized model, then a unique valid
legacy per-MAC reference, then the shipped model reference. The shipped
reference is never written by characterization or deleted by eclipse-data
cleanup. It does not import any camera registration, credential, per-camera
reference PASS or operational validation. An explicit local re-characterization
remains authoritative and does not change the shipped reference.

System > Camera offers **Validate reference** for a connected camera whose
model already has a reference. **Re-characterize reference** explicitly
repeats the complete measurement campaign. The runtime, not the browser,
resolves the reference, enforces exclusive camera ownership and chooses
the test cells from current SDK capabilities, independently of the original
measurement grid. Missing or extra supported bracket modes require a new
reference; a newly advertised shutter alone does not. The check tests three
single speeds (near 1/4000, 1 and 8 seconds, twice each), BRK3 near 1/500
twice, BRK5 near 1/500 once, BRK7 at its longest eclipse center once, and
BRK9 at its fastest and longest eclipse centers once each. On the A7 V this
is 42 RAW frames. SET and PHOTO must remain within the computed budgets.

The backend timing model reuses the measured V3 contract:
* SET = measured guarded SET overhead.
* Single PHOTO = requested exposure + guarded single overhead. For exposures
  up to 8 s, the overhead is derived from the existing observations in that
  interval; longer exposures use the original all-speed coefficient.
* Native BRK PHOTO = sum of predicted actual 1-EV exposure times + fixed
  bracket overhead + (N-1) times inter-image overhead.

The CLI can also calculate a budget without opening the camera or taking any
photos, including while the runtime is active:
```bash
python3 -m tools.sony_wifi_characterize estimate YOUR_MAC --shutter 5
python3 -m tools.sony_wifi_characterize estimate YOUR_MAC --shutter 1/125 --frames 9
```
The calculator requires no exact measured cell, including intermediate
shutters and bracket centers. It accepts finite times through the Sony
30 s grid; actual SDK availability, compatible settings and qualification
remain separate capture requirements. Extrapolation beyond measured
conditions is an estimate, not proof of scheduler readiness. Legacy
references are retained unchanged, with the timing model derived from their
observations; new reference checks record the live selection and settings
and are recalculated on read. Old exact-cell PASS records are stale.

An over-budget result is FAIL, never an automatic retry or promotion.
An interrupted test cannot retain a previous PASS after capture begins.

Checks are stored separately under
`var/generated/camera_profiles/sony_wifi/validations/<MAC-without-colons>.json`
and are pinned to the exact model reference contents. The same reference
can be copied to another installation using its model file (or original
legacy file); do not copy credentials or per-camera check records. The
SDK bridge does not currently expose a verified firmware version. A
firmware/card/camera-configuration or network change warrants repeating
the physical check even if the SDK model and advertised modes match.
No PASS here grants production admission: operational end-to-end scheduler
qualification remains mandatory. The initial reference was measured at
short Wi-Fi range; field results may differ.

## Independent EAF and eclipse initialization

Devices > RIG > EAF stores only an optional external focuser binding
(`devices.focuser`). None removes that assignment. The former RIG
`focus_mode` field is ignored on load and omitted on save; existing EAF
bindings are preserved, including disconnected devices. Camera selection,
lens telemetry and EAF selection are independent.

Operational Sony initialization (including Apply Eclipse Settings and the
integrated characterization/validation in System) always requires physical
MF. The operator sets MF and focuses before starting. The SDK guard verifies
the mode without moving focus or changing FocusMode, and checks/disables AF
with shutter and Pre-AF where supported. Other defaults remain manual
exposure, electronic shutter, RAW and maximum available lossless compression,
Daylight, card-only, Single initially, and TimeShift Shooting OFF on
supported models. Low-level diagnostic/legacy SDK policies are retained for
standalone experiments, not selectable by a RIG. No EAF move or AF trigger
is scheduled.
Actual per-model property availability, writability
and final readback must pass. Long-exposure NR is disabled where accessible
(electronic shutter may make it unavailable). The native capture plan binds
the initialized settings and checks them before release, including AF/MF;
it cannot silently revert to MF or accept a stale session.

Initial settings are stored in the model candidate. Legacy measurements made
without this initialization remain readable and may undergo the short law
check with current verified initialization settings saved in the check record.
References with recorded initialization settings require an exact match;
a successful check still does not grant production admission.
The focus position is operator-owned. The SET/PHOTO preparation and release
verify the guarded mode and inhibit automatic refocus; they never adjust focus.
Production scheduling/admission remains separately blocked.


## Characterization without a RIG

The persistent Sony registry supplies every characterization candidate, with
model references and physical-camera validation status read from the profile
store even when no session exists. A connected bound worker is reused by MAC
only; a registered camera without an existing owner uses a private diagnostic
process on explicit Start (no fake RIG is created or persisted). Its native
MAC lock, generation/identity checks and the runtime's Trigger/IPC exclusion
remain authoritative. The temporary process is stopped after completion,
failure or cancellation; a failed stop retains ownership and blocks admission.
Bound cameras whose sessions are not ready remain visible but disabled.
Unowned cameras show Connect on start (availability is not yet verified).
No RIG optics or device assignment is changed.

An older reference measured in AF-S may require new characterization in MF:
validation still requires matching initialized settings. Stored timing data
and qualification checks are not silently rewritten.

### Phase adapter hardware qualification (offline)

The next admission gate exercises the normal CameraIpcServer,
FanoutCameraAdapter, per-camera process/thread and native guarded
`prepare_production` / `fire_production` operations. It is an explicit
maintenance-only qualification; ordinary Trigger leases still reject Sony
Wi-Fi, and the physical reference PASS does not authorize an eclipse run.

With a valid physical reference check and camera ready, stop the portal and
runtime (after verifying that neither Trigger nor characterization is
running), then run as the normal runtime service user (root on the demo Pi):

```bash
sudo ~/solartrigger/venv/bin/python -m tools.sony_wifi_qualify 0C:80:2F:6E:FC:CF --yes
```

This is 13 real RAW: a single, an exact 3-frame partial bracket, and an
exact 9-frame totality bracket from 1/30 s to 8 s. An additional request
with an insufficient deadline must admit zero releases. The operator
retains control of focus and fixed aperture (use the same focus
configuration as physical reference validation). No RIG is required
or changed. Separate initialization readback must match the validated
reference. The plan selects exact physical shutter choices and native
brackets where beneficial; no added frames or crossing materialized ISO
or sequence-group boundaries. Each group's measured SET and PHOTO must
fit its characterized budget. On uncertain release, failure or
generation change, there is no automatic replay.

A successful report is `PHASE_ADAPTER_PASS`, with
`production_ready: false`. It confirms adapter execution and callback
counts, not physical shutter timestamp or an entire eclipse timeline.
Inspect native group logs for 1, 3 and 9 frames, and restart both
services when finished. Full timed phase qualification, including
measured trigger timing and multicamera admission, remains a separate
gate.

For troubleshooting, add `--check-only --yes` instead of running the
13-capture campaign. This runs the same private worker, IPC and verified
initialization, changes camera settings, but admits no release. It returns
`PHASE_ADAPTER_CHECK_PASS` on success. Connection status is logged on change
and every five seconds; a terminal supervisor error aborts immediately.
The readiness wait is limited to 45 seconds (individual worker RPC and
initialization watchdogs are separate). Failed results include a fixed
stage/error code, not raw credentials or registry/SDK payloads.

### Timed SDK release qualification

After the 13-frame adapter qualification, build the updated native bridge
and run the same offline tool with `--timed --yes`. This is a separate
17-RAW test: two singles, two three-frame partial brackets and one
nine-frame totality bracket, followed by a zero-release deadline test.
The targets are anchored to the same runtime clock and spaced by the
characterized budget plus two seconds; completing a capture late never
moves the next target. SDK SET happens before the intended release.
The timed native operation refuses release after the earlier of the phase
budget cutoff and target + 500 ms. Each successful group must report a
positive native CLOCK_MONOTONIC timestamp immediately before calling
the SDK shutter-down method, and an error in [0, 500] ms. An older bridge
does not recognize the timed operation and cannot release through it.

`SONY_TIMING` reports the release error, SDK call duration and first
callback delay (not a physical exposure timestamp). `PHASE_TIMING_PASS`
requires all five groups, deadline refusal and unchanged worker/session
identity. A single campaign is not statistical qualification or a C1-C4
run; production remains blocked. Absolute GPS/UTC alignment and actual
sensor exposure timing require independent validation.

### Autonomous C1–C4 dry-run (no production enablement)

After the timed phase adapter qualification, test the actual autonomous Trigger
using the registered physical camera and its PASS reference. The runtime alone
arms a Sony executor for an explicit dry-run RIG lease, then removes that
authorization on revocation. Real and Emergency Totality admission are still
blocked. USB leases remain unchanged. The worker does not restore a Sony run
after a process restart or automatically retry an uncertain release.

On a tabletop, with GPS synchronized and no active Trigger, use the selected
Photo Setup and Exposure Optimization filenames:

```bash
sudo ~/solartrigger/venv/bin/python -u -m tools.sony_wifi_dryrun \
  --rig 1 --photo photo_default.json --exposure-opt YOUR_FILE.json --yes
```

The tool generates normal DEBUG circumstances and launches the common phase
scheduler in dry-run mode (actual RAW captures, no mount motion). It does not
replace the model reference or publish production qualification. The existing
web DEBUG / real launch remains locked for Sony. The scheduler reserves the
characterized SET lead plus 100 ms local dispatch reservation. For Sony
continuous phases a future target is chosen after each group; for periodic
phases unavailable slots are skipped to preserve cadence instead of being
deliberately fired late. First native group release is checked against the
target (500 ms maximum late), derived from the scheduler monotonic deadline
so a pre-existing worker UTC anchor cannot shift PHOTO after GPS correction; following groups of the same logical capture
carry the phase deadline, not the original target. The measured timestamp is
the SDK release, not a sensor exposure-start measurement. Inspect confirmed
RAW counts, all phase transitions, release error, and no release beyond the
budgeted phase boundary before considering production admission.


Cold SET handling: the first real dry-run measured two writes of 380.9 ms
(shutter) and 676.4 ms (drive), already exceeding the 1000 ms reference SET
budget before readback overhead. Autonomous experimental runs reserve an
additional 500 ms per native SET group, and retain the separate 100 ms local
dispatch lead. This does not alter reference files, PHOTO budgets, the
500 ms release tolerance, or offline qualification. A SET budget or target
miss before a release request skips that logical slot only if the native
token was successfully discarded and a fresh observation verifies the same
idle unblocked physical session and capture counter. Such skips are logged
as SONY_TIMING_SKIP with measured SET and no release. Failed discard,
identity change, or uncertain release still fail closed for the affected
capture. No skipped or uncertain slot is replayed. A confirmed PHOTO budget overrun is counted once and logged as
SONY_PHOTO_BUDGET_OVERRUN; later groups still require phase admission.
These anomalies do not qualify the run for production.



### Autonomous dry-run recovery after a link failure

The outdoor A7 V run on 2026-12-21 reached a confirmed initialization but
reported an uncertain three-frame release (0/3 callbacks, RELEASE UP
FAILED). The native supervisor later recovered the idle session. The phase
executor was previously invalidated for the rest of the run, and its retry
delay was consumed by the reserved SET lead during continuous totality.

In an explicitly authorized autonomous dry-run only, a recoverable session
failure now consumes the preparation and invalidates the settings/session
identity. A subsequent scheduled cycle requests full initialization rather
than attempting a stale SET or PHOTO. Initialization is still gated by fresh
supervisor health, native idle/reconciliation protection and unchanged
reference timing and initialization evidence. A native pending marker from a
crashed process still requires manual reconciliation; no automatic marker
clearing, credential retry policy change, shutter replay or fallback is
introduced. The existing per-RIG Trigger lease remains mandatory; process
restart does not silently rearm it. Strict offline qualification still
requires a new owner after failure.

Log markers: SONY_SESSION_RECOVERY_REQUIRED, SONY_SESSION_RECOVERED and
SONY_SLOT_MISSED_DURING_SETTINGS. The scheduler enforces a separate minimum
one-second retry admission delay after failures, without shortening it by
SET lead. Recovery that overruns a periodic slot skips it; future periodic
targets retain their original grid. Continuous phases reserve a new future
target. No recovery authorizes capture past a phase boundary. No production
admission is changed.

Operational Trigger no longer polls settings in spare time. The persistent
per-RIG process owner retains the scoped Sony lease and verified initialization
intent, and performs pending initialization or recovery on its watchdog
thread. A healthy initialized generation issues no maintenance SET/readback
from that thread. Trigger calls fail fast while recovery owns the camera; the
original periodic grid and absolute release deadlines remain authoritative.
Same-boot journal recovery may defer Sony admission until the registered device
is READY; no capture is possible until the child independently validates the
qualification and initializes. STOP revokes the parent lease and cancels any
non-capture recovery RPC. A new process generation cannot reuse a prepared token.

The native bridge persists a same-boot monotonic quarantine budget for production
PHOTO admission (before release). A new owner may reconcile only after that
budget expires and a fresh stable idle readback succeeds. The previous capture
remains uncertain and is never counted or replayed. Legacy, invalid and cross-boot
markers remain manual-only. Native FIRE, child/parent watchdogs and the IPC
response wait use a separate conservative response budget; this does not change
the characterized capture estimates or the absolute physical release deadline.

The first initialization still uses initialize_eclipse; a verified resume
uses resume_eclipse to refresh the session identity and compare the actual
camera settings. Only differing required settings are written. The current
DriveMode is kept unless it prevents discovering usable exposure capabilities.
The next guarded SET owns the actual bracket, shutter, ISO and aperture.
Focus mode is operator-owned and is verified, never changed. The previous
prepared token is invalidated even if no camera property needs changing.
Build and deploy the updated native bridge together with the Python changes.

Qualification: first repeat the powered, short-range dry-run; then interrupt
the connection during idle and during a bracket, restore it, and verify
new future captures only after fresh READY and full initialization. Check
card RAW files independently: an uncertain group is not proof of zero
physical exposures. Repeat during totality and verify phase boundaries and
independence of other RIGs. A successful recovery is not production
qualification.

### Follow-up nominal, resilience and endurance runs

On entering the final partial phase, Sony now establishes the first target
at the earliest admissible time (phase entry/initialization + SET lead).
The next target is exactly the configured interval after that first target.
Only this post-C3 initial grid is changed. The pre-C2 TMAX grid and both
diamond-ring grids remain unchanged. After the grid is established, a
missed slot is never replayed and recovery does not shift the grid. A late
first target beyond TEND is not released.

Use the same native bridge and reference: this is a Python scheduler change.
The new log marker is `SONY_PARTIAL_AFTER_FIRST_TARGET`.

For an endurance run, extend each partial phase by the requested number of
minutes. Here 60 adds two hours to the usual approximately 26-minute test,
without increasing totality duration or repeating the high-cadence phases:

```bash
sudo ~/solartrigger/venv/bin/python -u -m tools.sony_wifi_dryrun \
  --rig 1 --extend-partial-minutes 60 \
  --photo photo_setup_test.json --exposure-opt expo_exposure_opt_NO.json --yes
```

All captures are real RAWs. Check card capacity and continuous power before
starting. The tool refuses a scenario crossing the current UTC day. The
normal runtime remains responsible for safety, timing and STOP. Observe the
journal without repeatedly querying the camera; STOP remains available via
the usual Trigger UI/RPC. An idle camera state alone is not evidence that
the run completed successfully.

For simultaneous Sony RIGs, bind and enable distinct registered cameras,
validate each reference, and ensure the Exposure Optimization file includes
all requested RIGs. The same synthetic circumstances and Photo Setup are
used for each RIG; they have independently frozen inputs, workers and leases:

```bash
sudo ~/solartrigger/venv/bin/python -u -m tools.sony_wifi_dryrun \
  --rig 1 --rig 2 \
  --photo photo_setup_test.json --exposure-opt expo_exposure_opt_NO.json --yes
```

START is admitted sequentially by the runtime ahead of common TSTART. There
is no atomic multi-RIG START. If any admission fails, the tool stops issuing
START requests, reports already confirmed RIGs and exits with an error.
Previously admitted RIGs remain active; inspect Trigger state and use
graceful STOP if abandoning the campaign. Do not retry an uncertain START
or interrupt an atomic PHOTO. No tool-level automatic retry or promotion to
production is added.

Suggested acceptance sequence:
1. Short nominal run: all five phases, first final-partial target within its
   SET lead after phase entry, subsequent partial targets one interval apart.
2. Short resilience run: manually disconnect one camera during idle in the
   first partial phase and restore before its next scheduled target. Repeat
   during totality with enough time left for recovery. Inspect recovery
   markers, confirmed frames, release deadlines and card files. Never induce
   failures by erasing native pending/reconciliation state.
3. Endurance run: powered camera, no intentional faults; verify each phase,
   counters, no unexplained disconnects/budget violations, and normal exit.
4. Multi-RIG nominal run, then a link interruption on just one RIG: verify
   independent progress of the other camera and independent STOP/completion.

Expected intentional slot skips (e.g. a 1 s diamond-ring interval shorter
than a complete bracket budget) and phase-boundary truncations must be
distinguished from lost captures. Review `Trigger finished (code 0)` and
the per-RIG capture summaries, not only disappearance of running state.
These runs collect hardware evidence; they do not automatically publish any
qualification or change reference data.

### USB GPS source in Devices

Devices presents a single GPS USB source, routed through the OS-owned gpsd
service. USB presence is based on the installed udev alias /dev/gps0, not
an open gpsd socket or arbitrary serial port. A missing/dangling alias hides
the USB option and acquisition controls, while the smartphone option remains
available. Unplugging does not rewrite the saved source or invalidate an
already acquired synchronization. The alias is checked on read-only status
requests and included in USB hotplug polling. Legacy serial_nmea selections
are displayed as GPS USB; the driver remains available to internal callers.

#### USB GPS hot-plug system migration

The GlobalSat USB receiver (067b:23a3) must register via Debian's
`gpsdctl@ttyUSBn.service`, not merely request `gpsd.service`. The latter
can already be running with an empty device list after a boot without GPS.
Use an empty static `DEVICES` configuration to prevent the same receiver
from being opened both through /dev/gps0 and its real tty. The udev alias
remains the hardware-presence indicator for Devices. The packaged service
binds to the tty lifetime and removes the receiver on unplug.

Fresh installs apply this configuration automatically. On an existing Pi,
with no Trigger sequence or GPS sync active, run
`sudo bash install/install_gps_hotplug.sh` from the deployed checkout.
The helper preserves the previous GPS config/rule in files ending in
`.solartrigger-before-hotplug`, restarts registration once for a receiver
already connected, and checks that gpsd lists the device (no fix required).
No portal or camera service restart is needed. Verify by starting the Pi
without GPS, plugging it in, syncing via Devices, unplugging and replugging,
and syncing again. The operator may still prefer connecting GPS before boot.

### Camera tab — operator maintenance (no production enablement)

Camera cards show current settings (blue), native eclipse initialization targets
(orange), and backend-calculated compliance. Phase-dependent ISO, aperture, shutter and drive mode are omitted from
the operator settings table. Missing or stale SDK properties
are not assumed to be compliant. A read-only exposure-mode dial or focus
mode mismatch requires the operator; no focus position or camera focus mode
is changed by SolarTrigger. Apply Eclipse Settings uses the same exclusive
native initialization and readback as sequence startup, without capture.
The runtime rejects maintenance during Trigger admission, camera IPC ownership
or characterization and checks the registered physical MAC.

Synchronize time uses the synchronized real runtime clock and its
IANA timezone, not the simulated eclipse circumstances. The standard UTC
offset and daylight-saving flag are passed to Sony's advertised timezone
API, with date/area/daylight readback. On a camera advertising only the older
date-setting API, an SDK acknowledgement is reported as partial, not verified
clock synchronization. A failed timezone write is never automatically retried
or replaced with a different write. GPS coordinates are **not written** by
this integration: no verified remote EXIF location-write contract has yet
been established. The result explicitly identifies this limitation.

No change to the production qualification lock or automatic initialization
timing. USB camera time synchronization continues through the existing
per-RIG endpoint.

Camera information is action-driven. Apply Eclipse Settings returns the verified
SDK observation with compliance calculated by the runtime. Neither this action
nor a successful photo test requires another automatic Read Info request.
Selecting Auto focal length in Devices explicitly reads the bound Sony lens
and persists the measured focal length in the canonical RIG optics field.
A confirmed missing/unreported focal length falls back to manual entry; a
failed or stale camera read preserves the previous configuration.
Refresh devices reads each bound Sony RIG already in Auto exactly once,
preserves the operator's manual selection, and reports any failed read.
No periodic focal discovery runs at startup, idle, or during a sequence.

Last GPS time sync reports the worker's most recent synchronization attempt
with the synchronized host clock: verified readback, acknowledged but not
verified, or unverified. The runtime keeps the UTC timestamp and supplies the
corresponding local timestamp with the synchronized GPS UTC offset; the Camera
tab displays that local time, not the browser timezone. Sony zone readback
checks the camera's local wall clock against the UTC instant and the requested
area/daylight settings. The result also reports the verified camera local time.
The UTC timestamp remains available for diagnostics. The record indicates whether the
timezone was verified. USB cameras use their existing characterized clock
readback. This is informational only, is not persistent across worker
restarts, and is not proof of GPS coordinates in EXIF or of current clock
accuracy. The record is returned during explicit Camera actions.

## Operational admission — automatic in System / Camera Characterization

This section supersedes earlier historical statements about separate production
qualification. A Sony Wi-Fi camera is selected by registration, independently
of RIG assignment. In the **System** tab, choose **Characterize & Validate**
for a new model or **Validate reference** for an existing shared model. The
runtime owns a single exclusive reservation across all stages, asks for consent
to the exact RAW count, and never needs to stop the portal or runtime.

For an A7 V with the full supported grid:

| Stage | New model | Existing reference |
| --- | ---: | ---: |
| Model timing measurements | 171 | 0 |
| Independent physical check | 42 | 42 |
| Strict timed IPC validation | 17 | 17 |
| Total RAW | 230 | 59 |

The physical check uses the existing sparse timing-law sample plan; the
chronometric test is the same native single/BRK3/BRK9 (up to 8 s) sequence,
500 ms release tolerance and too-short-deadline no-release test as the offline
qualification. Current automatic admission requires those advertised modes
and speeds; missing capabilities are reported before the capture confirmation.
All frames must be confirmed by SDK callbacks and card idle. No physical
shutter replay, automatic retries or IHM orchestration are introduced.

The private phase IPC test reuses the already reserved worker, not a second
SDK connection, and disarms it before publishing admission. Cancellation
is cooperative at atomic capture boundaries. A completely measured new model
reference is retained for a later explicit physical validation if the latter
fails; replacing an existing shared reference is staged until all tests pass.
Failure or cancellation after authorizing a new attempt invalidates the target
camera's previous admission. Other cameras continue to use an existing model
until successfully replaced; a replacement invalidates proofs tied to its old
digest. Standalone workers are stopped before publication.

The durable record remains in
`var/generated/camera_profiles/sony_wifi/production/<MAC-without-colons>.json`.
It binds to the pinned physical registration, exact model reference digest,
physical reference validation digest and execution contract version. Model
sharing does not share camera admission. Existing valid offline proofs remain
compatible; the new integrated proof records its actual validation method
without claiming a completed C1–C4 hardware dry-run. No manual edit to the
record is a supported admission path.

The System selector reports **Operational** after all stages pass. The Camera
tab no longer displays a separate Production row. The internal status and
lease guards remain: disconnected, recovering and ambiguous sessions are not
admitted, and real Trigger/Totality preflight rechecks proof and live capabilities.
The diagnostic and private timed-validation methods cannot be armed through
the generic portal worker RPC allowlist.

The explicit offline tool remains available for development regression tests;
it is no longer a prerequisite to operating the camera. A normal full C1–C4
dry-run with actual optics, card, power and Wi-Fi range remains recommended
before the eclipse. The 17-RAW timing validation is not a measurement of
physical sensor exposure start or a proof of radio reliability.

Emergency Totality uses an explicit unscheduled intent. Its epoch timestamp is
only IPC metadata, never a Sony release target. Native SET/readback and one-shot
release guards remain active; no GPS deadline or release tolerance applies and
a SET duration overrun does not suppress an otherwise verified emergency
capture. Ordinary scheduled captures retain all existing timing checks.

### Endurance rehearsal follow-up

A graceful STOP observed during phase initialization, settings reconciliation
or intent preparation prevents admission of the next PHOTO, in both normal
and emergency sequences. An already admitted atomic PHOTO is still allowed to
complete; the existing session cleanup owns any unused prepared token. A
zero-frame deadline refusal is logged as a truncation, not as a PHOTO event.
This does not change exposure budgets, phase boundaries or camera settings.

### Shared Camera tab information schema

The Camera tab uses a single display projection (`camera_display` in
`POST /api/rigs/<id>/camera/read_info` and maintenance readback). The portal
normalizes both Sony SDK and USB information in `backend/camera_info_contract.py`.
The original worker response and capture/qualification policies are unchanged.
The display schema fixes metadata and all 11 configuration rows in the same
order for every camera. ISO, aperture, exposure speed and drive mode are
intentionally excluded because they vary during execution. An unavailable
observation is `Unknown`; a target that was not established by the adapter is
`Not established`. USB has no camera IP address (`N/A`). A capability is not
marked unsupported just because the transport does not report it. Remote SDK
access reflects SDK writability and operator focus policy; USB remote access
continues to require the existing functional SET evidence. A display match
never implies production qualification. Read information and maintenance remain
operator-triggered; displaying this schema does not send camera commands.

Auto ISO, high ISO noise reduction and RAW resolution are not part of the
Camera tab or Eclipse settings. USB functional characterization does not probe
or change them. Previously saved functional records are accepted without
recharacterization; old full timing baselines containing these properties are
checked read-only at initialization and never applied by SET. If a legacy
timing baseline cannot be verified, restore the measured value manually or
repeat full timing characterization. Existing timing files are not changed.
