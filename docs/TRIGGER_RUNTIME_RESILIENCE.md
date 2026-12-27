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
retains these counters across one scheduler-child recovery and distinguishes:

* waiting, successful captures, degraded captures, and camera unavailable for
  capture (two consecutive failed capture/settings attempts);
* confirmed frames, failed attempts, known missed groups, known missing frames,
  and deadline truncations/omitted frames (normal phase safety behavior, not
  automatically a camera error);
* last confirmed capture UTC and last error;
* normal finish, operator STOP, forced STOP timeout, and finish with errors.

Natural completion with no confirmed frames, recorded errors, missed groups,
or scheduler recovery is not reported as a successful run. Intentional STOP
before the first capture is not itself a capture failure. Missing final
capture telemetry is surfaced as a separate incomplete-telemetry failure.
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

After a scheduler failure/watchdog timeout, a single recovery attempt is
allowed within the remaining scheduled eclipse window. The previous scoped
camera IPC lease must be revoked successfully. For an ambiguous timed
operation, recovery additionally requires positive evidence that its lease
has no remaining request in flight. Otherwise recovery is refused; another
RIG is unaffected. The recovered scheduler uses the frozen input snapshot,
future target admission, and its normal settings initialization/reconciliation.
There is no replay of the failed PHOTO request. Emergency Totality has no
absolute future schedule, so a watchdog timeout in that mode remains
fail-closed rather than automatically allowing a new group.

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
