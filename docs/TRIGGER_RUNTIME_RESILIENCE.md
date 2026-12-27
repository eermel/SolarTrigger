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
