# Trigger runtime resilience contract

## START / preflight

Before a RIG enters timed capture, the characterized camera is connected and checked. Characterized commands carry independent `get` and `set` capabilities. The camera profile performs authoritative readback and sends SET only when a value must change.

## Live phase execution

The live eclipse trigger is driven by `scripts/eclipse_trigger.py` and `backend.phase_trigger.PhaseRuntime`. The current eclipse phase and configured photographic policy are the runtime authority. No intermediate execution-plan file is generated or consumed by the live trigger. PHOTO is never blindly replayed after an ambiguous transport failure because the shutter may already have fired.

## USB failure / battery replacement

The camera worker invalidates a stale USB handle on transport failure. A later operation can reconnect to the configured physical camera identity. Camera photographic settings are reconciled through the characterized profile before capture when required.

## Camera Validation

Camera Validation uses a relative in-memory diagnostic recipe. It preflights the real camera endpoint first, then dispatches SET/PHOTO operations through Camera IPC and the real camera worker from a monotonic anchor. Validation artifacts are the run log and JSON report; there is no intermediate scheduler file.

## Equipment discovery and per-RIG isolation

INDI discovery is observational: it never changes tracking, connection or
transport properties. Explicit device refresh can request provisioning of
unowned mount drivers through the runtime, only while all Trigger RIGs are
idle. Configured INDI mount names and reserved serial transports are excluded;
a bound mount's worker owns its connection/recovery. Refusal of provisioning
falls back to the read-only catalogue. The portal does not grant admission.

Camera ownership changes use a separate topology transaction lock and
per-RIG locks. The common camera registry lock protects only the short
ownership transitions for scoped admission, replacement and lease revocation.
A pending lease reserves its RIG before SDK preparation starts, and retains
that ownership through cleanup. Other RIGs can continue their IPC operations.
The last session reserves IPC shutdown before relinquishing the registry lock;
a concurrent new session cannot attach to a server being stopped.

START reserves its RIG before potentially slow validation and hardware
admission, and STOP can cancel that reservation without waiting for another
RIG's launch. Maintenance and topology changes are still explicitly guarded.
Capture ordering, deadlines, atomic PHOTO groups and the prohibition on
replaying ambiguous captures are unchanged.

## Capture health (lot 3)

The scheduler publishes absolute, per-child capture-accounting snapshots to
the runtime. A PHOTO is counted only from the returned camera result; the
legacy human-readable PHOTO log is not counted a second time. The runtime
retains these counters across scheduler-child recoveries and distinguishes:

* waiting, successful captures, degraded captures, and camera unavailable for
  capture (two consecutive failed capture/settings attempts);
* confirmed frames, failed attempts, known missed groups, known missing frames,
  and deadline truncations/omitted frames (normal phase safety behavior, not
  automatically a camera error);
* last confirmed capture UTC and last error;
* normal completion, completion with warnings, operator STOP, forced STOP
  timeout, and failure.

Natural completion with confirmed photos, a drained camera lease and valid
final telemetry is reported as completed with warnings if errors, missed
groups or scheduler recovery occurred. The counters and warning detail remain
visible; the terminal journal status is completed with the warning detail,
not a recoverable active entry or a failure. No failure alarm is issued for
this outcome. Natural completion with zero confirmed photos remains a
capture failure. Intentional STOP before the first capture is not itself a
capture failure. Missing final capture telemetry is surfaced as a separate
incomplete-telemetry failure.
Frame counts are camera-reported confirmations, not an independent SD-card
enumeration. A full runtime restart cannot reconstruct previous in-memory
capture counters; the UI marks the new count as since runtime restart.

## Watchdog, graceful STOP, and recovery (lot 3)

A normal STOP remains asynchronous and preserves the current atomic PHOTO
budget, including a dynamic characterized long-exposure budget. The independent
heartbeat supervisor fixes a STOP deadline using monotonic time and adds five
seconds for shutdown; later pulses cannot extend it indefinitely. A
capture.begin pulse racing STOP can extend it once to honor that admitted
operation. If the deadline expires, the scheduler is killed and STOP_TIMEOUT
is visible, not reported as a successful finish. The separate camera-process
worker still enforces its own operation timeout; a remotely admitted exposure
may already have fired and is never retried blindly.

STOP intent is written to the run journal so a service restart during the
stopping window does not automatically restart the run. The same RIG remains
reserved during old-process cleanup and recovery handoff, including when
its scheduler process is already dead. STOP cancels such a handoff.

For each live scheduler, the runtime closes its exact IPC lease's capture
admission fence and sends SIGTERM (or explicit SIGKILL) before journal,
logging or UI publication. A PHOTO admitted before the fence may finish;
new preparation and PHOTO requests are rejected. STOP ALL dispatches the
per-RIG stops concurrently. `STOP_SIGNAL_SENT` includes the UTC timestamp
of successful signal delivery, not the later journal publication time.

An active Sony Wi-Fi scheduler can receive Emergency Totality only when the
exact child or its completed startup admission owns a production-admitted Sony
lease. Experimental or unknown leases remain refused. The existing scheduler
switches at its safe boundary and global audio remains unchanged. The runtime
queues an emergency request received during admitted startup until the exact
child emits `control.ready` after installing its signal handlers. STOP takes
priority over that pending request. In real mode the journal records the
override before command delivery, using the existing immutable snapshot and
run identity; a scheduler or runtime restart therefore resumes emergency,
never the abandoned scheduled run. A journal transition that cannot be
persisted is refused rather than silently accepting an unrecoverable override.

After a scheduler failure/watchdog timeout, recovery may repeat while the
original scheduled window remains open or Emergency Totality remains active.
Recovery is paced by a cancellable 0.5/1/2/4/5-second backoff (maximum five
seconds). For real camera runs the old scheduler must have exited and its
exact scoped IPC lease must be positively verified as drained and revoked.
If this proof is missing, recovery is refused; another RIG is unaffected.
An ambiguous operation is never replayed: scheduled recovery admits future
slots only, and emergency recovery constructs new capture intents. Failure to
spawn/admit a new scheduler, invalid frozen inputs and STOP remain terminal
or non-recoverable conditions. A different Linux boot requires the additional
RC7 reboot proof described below. The emergency
setup and every full retry publish their own setup heartbeat and completion
or failure, with the longer Sony SDK setup allowance where needed.

For scheduled real-camera runs, the watchdog also observes the exact scoped
camera IPC lease. During phase setup, capture preparation and capture, it
does not shorten the hardware timeout while a request remains in flight.
Once that lease is idle, five seconds without any scheduler heartbeat are
enough to kill only the scheduler child (plus watchdog polling latency).
Unavailable or contended lease metadata retains the original hard budget.
The existing lease-drain proof and future-slot recovery policy still apply. Other RIGs, camera workers, graceful STOP, simulation and standalone
Emergency Totality keep their own policies.

A scheduled Sony initialization returning BUSY is pending, not successful.
The client logs one pending notice per RIG until confirmation or a different
failure. The scheduler retains its existing retry and future-slot admission
rules without counting pending polls as capture errors or as missed groups in
continuous phases. Actual periodic slots missed during initialization and
other failures retain their normal accounting.

## Global audio (lot 3)

Managed per-RIG scheduler children no longer own audio. The standalone
runtime arms a single monotonic audio schedule from the frozen circumstances
and Photo Setup on the first scheduled START, including START of RIG 2/3/4.
Identical subsequent RIG starts or child recoveries do not rearm the same
timeline. Individual RIG STOP, failure or Override Totality does not stop or
restart global announcements. A standalone emergency sequence does not arm
audio, and STOP ALL, successful new APPLY, or runtime shutdown cancels it.
Late arming skips events already in the past. Audio playback and errors remain
independent from camera execution. A filter-off cue delayed over two
seconds is omitted rather than issued late. Audio diagnostics and browser
playback events belong to the General log, never a camera RIG.
A genuine terminal failure still requests three contact tones; simultaneous
requests from other RIGs are coalesced while that alarm is queued or playing.
Each RIG retains its independent failure state and log. A later independent
failure may request another alarm.

## Autonomous runtime watchdog (lot 4)

The installed systemd runtime unit now uses `Type=notify` and acknowledges
readiness only after it has claimed its socket, restored the run journal and
performed startup reconciliation. Startup has a finite 300-second timeout.
The main Unix RPC accept loop sends `WATCHDOG=1` approximately every 20 seconds
with a 60-second external deadline. A main-loop freeze triggers systemd's
failure restart, with the old process group terminated first. The feeder is
not an independent thread and does not call camera workers, acquire a camera
lease, wait for a capture, or rely on Gunicorn. An isolated stuck RPC/camera
thread while the main loop still progresses is not by itself a watchdog
failure; the existing per-operation and scheduler watchdogs remain responsible
for those faults. Release installation and rollback select the matching
watchdog configuration so pre-watchdog releases do not restart repeatedly.
The runtime's same-boot recovery claim is counted durably without a one-shot
cap. Installation/upgrades set a dedicated systemd drop-in to remove the
start-burst limit while retaining the two-second service restart delay.
Rollback to an older release removes that drop-in. See the RC7 reboot
recovery contract below for recovery across Linux boot identities.

## Same-boot execution time and GPS (lot 4)

A real scheduled START records the original UTC/monotonic anchor and Linux
boot identity with its persisted run. Scheduler children and runtime-managed
audio consume the very same anchor; recovery cannot silently snap to a
different wall clock. Camera IPC converts scheduled phase deadlines to the
monotonic clock using that anchor, as before. Recovery inspects the actual
frozen Photo Setup and circumstances to determine the original TEND, including
the configured margin and midnight rollover. A missing, malformed or
different-boot anchor cannot be restored directly; no legacy journal is
silently re-anchored. Normal emergency Totality remains clock-independent.
The explicit RC7 reboot procedure below is the only way to replace an anchor.
Simulation retains its virtual clock and is not automatically recovered;
lease safety and future-only capture admission are unchanged. Diagnostic wall-clock log
timestamps are not redefined by the execution anchor.

The legacy GPS state POST returns HTTP 405 without changing persisted state;
GET remains available. The GPS USB and smartphone synchronization actions
remain the only public paths that certify the system clock. These use the
existing hardware/runtime admission interlock.

## Host diagnostics (lot 4)

A separate read-only thread samples Linux RAM availability, swap use, CPU usage
over the sample interval, temperature, free space on the application's
persistent filesystem, and Raspberry Pi throttling/undervoltage flags when
`vcgencmd` is available. The cadence is 30 seconds; the optional command
has a two-second timeout. It does not read or write any camera or rig state.
Availability changes, warning transitions and recoveries go to the
`solartrigger-runtime.service` journal (`HOST_HEALTH`), not to a periodic
browser/device poll. No warning stops or changes a capture.

Initial operational warning thresholds: available RAM <= 80 MiB or <= 8%,
swap >= 90%, CPU busy >= 95% (two consecutive readings); temperature >= 80 C,
free disk <= 256 MiB or <= 5%, actual undervoltage/throttling or undervoltage
latched since boot (one reading). Recovery uses lower/upper hysteresis as
appropriate. An unreadable/unavailable sensor is unknown, never treated as
evidence that a previous warning resolved.

### Independent portal lifecycle

The portal uses `Wants=solartrigger-runtime.service` and an `After=` startup
ordering, not `Requires=`. A watchdog restart must not wait for Gunicorn's
graceful shutdown. The portal remains a runtime RPC client; unavailable
runtime requests fail rather than giving the portal camera ownership.
The relay can attach to the replacement runtime and reset its event cursors.

Fresh installation, standalone migration, release update and rollback remove
the legacy strong dependency from the installer-managed portal unit and
legacy standalone-runtime drop-in. Existing custom dependencies outside those
managed files are not changed. When upgrading with an older installed
release helper, refresh that helper from the trusted new sources first so the
migration is executed during the first upgrade.

### RC7 hardening lot 2: in-flight capture fencing

The camera process emits ordered atomic-group begin/end messages over its
private Pipe. The process owner applies the smaller of the original whole-call
deadline and the active group's deadline; neither logs nor duplicate progress
extend either bound. USB groups with a known effective timing budget use
`max(5s, 1.5 * group_duration + 2s)`, plus first target wait and transport
grace. Unknown durations retain the original whole-call allowance; Sony qualified groups
retain their existing SDK safety allowance. These are watchdog budgets, not
changes to the exposure timing or admission law.

STOP and Emergency Totality set separate one-way fences belonging to the
exact camera IPC lease. The hardware owner observes the fence at each
SET+PHOTO boundary. An already admitted native bracket is indivisible;
a qualified early-rearm PHOTO is allowed its full characterized duration
when no following SET will be sent. A stalled group is still killed by the
process watchdog; its uncertain capture is never replayed. A normal prepared
token cannot release another group after emergency preemption; emergency
requests ignore only the override fence, never STOP. A partial intentional
interruption is reported separately from device and deadline failures.
No UI state participates in these decisions.

### RC7 hardening lot 3: totality group failures and future-bracket fairness

For USB profile timing-contract v3 totality plans, each raw SET+PHOTO group
is self-contained. On a returned SET/PHOTO failure, the hardware owner drops
that entire group (including an uncertain PHOTO), waits out any remaining
characterized exposure/early-rearm tail, invalidates the transport and may
try **one** reconnect/restore of the last successful initialization per
bracket. The reconnect has a 10 s group watchdog plus existing transport
grace, always capped by the original whole-call watchdog. It is not admitted
with STOP/override pending, no suffix remaining, or <=10 s before a phase
deadline. The freshly connected profile must match the former profile.
Only the untouched exact suffix can continue, subject to the original
monotonic phase deadline. Legacy/unknown timing profiles keep the old
fail-closed behavior.

For admitted Sony operational totality, the established supervisor recovery
and native-session reconciliation remain authoritative; an uncertain SDK
group is never resumed in-place. Offline qualification remains strict.

If a totality process dies or its watchdog kills it, cumulative frame counts
already reported by the hardware adapter are retained, but the incomplete
bracket is never replayed and the in-flight uncertain group is not credited.
The next **new** characterized totality bracket (USB v3 or Sony operational)
prioritizes whole groups with the longest exposure first after a failure.
If that bracket also fails, the next one returns to normal order, alternating
under persistent faults. Native bracket contents, exposures, ISO, timing
budgets and phase deadlines are unchanged; partial and other phases retain
their normal order. A successful bracket clears the priority, and session
teardown clears all run-scoped priority state.

Partial failures remain errors in capture health and trace, even when some
frames were reported. The scheduler does not print a guessed prefix of
shutter speeds for a failed or reordered bracket. These frame counts retain
the adapter's existing semantics: in particular D850 timed-budget returns
do not establish card-file confirmation.

### RC7 hardening lot 4: recovery after power loss / reboot

An active real run can recover on a new Linux boot only with a known previous
boot identity, an original UTC/monotonic anchor, an intact durable snapshot
(including the RIG configuration), and a fresh UTC source. The runtime reads
local gpsd (127.0.0.1:2947) directly; neither the saved GPS-synced flag, the
system RTC nor an internet connection is used as evidence. Three distinct,
advancing mode-2/3 TPV timestamps from the same receiver, with consistent
monotonic arrival cadence, are required. Repeated/cached reports, invalid
fixes, jumps and missing evidence cannot authorize recovery.

The acquisition has a single 30-second monotonic limit across reconnects
and is shared by all eligible RIGs. Same-boot runs are recovered first.
A missing proof produces RECOVERY_CLOCK_UNVERIFIED rather than starting
from an uncertain clock. During this startup wait the runtime RPC endpoint
is not yet ready; a deliberate SIGTERM cancels pending recovery and
persists STOP instead. A GPS cold start exceeding this budget therefore
requires manual recovery after the runtime is ready. This is a deliberately
bounded fail-closed policy, not an assurance of uninterrupted photography.

The runtime verifies the frozen original eclipse date and actual schedule,
including its configured margins and midnight rollover. A fresh clock
predating the original anchor or too close to/after the end of the
original window cannot authorize recovery. The journal atomically replaces
the boot ID and monotonic/UTC mapping while retaining the original run ID,
snapshot, selection, and incremented recovery counters. A crash after
that claim is handled by same-boot recovery. STOP, a terminal journal,
non-real runs, missing legacy metadata and modified snapshots cannot
be resurrected. Snapshot files and their directory entries are fsynced
before journal activation; this reduces, but cannot eliminate, media or
power-loss corruption. No historical capture request is replayed.
Recovered children use the existing future-slot and lease admission rules.

A scheduled run also freezes its emergency Photo Setup. If an operator
override was persisted before reboot, automatic recovery requires that
frozen emergency configuration and the original C3 contact. Recovered
emergency PHOTO admission is bounded by C3 minus a two-second guard,
including across child crashes and subsequent runtime restarts. A delayed
camera setup or preparation cannot authorize a PHOTO after that cutoff,
and the existing camera IPC monotonic deadline applies to admitted groups.
A standalone Emergency Totality run has no verified eclipse horizon and
is never automatically resurrected on a new boot. Freshly operator-requested
emergency mode and existing same-boot emergency behavior otherwise remain
unchanged.

The GPS proof reanchors the execution clock, not CLOCK_REALTIME or the
persisted GPS certification; the UI and wall-clock diagnostic timestamps
may still need system-clock synchronization. The arrival cadence check
and two-second guard are not a hardware-qualified absolute GPS latency
bound. The actual GPS receiver, Pi power recovery, Sony reconnection and
capture deadlines must be tested together before production qualification.
