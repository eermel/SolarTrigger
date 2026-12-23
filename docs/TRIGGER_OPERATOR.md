# Trigger operator console

The portal is a command/display terminal. The standalone runtime owns the
applied configuration and per-RIG START reservations.

1. Choose Photo Setup and Exposure Optimization and, except in DEBUG, an
   eclipse circumstances file.
2. Select DEBUG (one synthetic scenario shared by every RIG), DRY-RUN (source
   contact UTC times rebased to today's UTC date), or D-DAY (original file and
   date). APPLY validates the inputs and displays the actual scheduler
   timeline. It does not initialize or start a camera.
3. START each RIG individually. GPS, date, hardware and input identity are
   checked again before the existing sequence engine is started. Failure of
   one RIG's preflight does not start or fail the other RIGs.
4. STOP cancels a pending START or gracefully finishes the active atomic PHOTO.
   A second explicit FORCE STOP may interrupt that RIG's PHOTO. STOP ALL is one
   runtime command across all four configured slots, including pending START and emergency override handoffs;
   it is not a browser loop. Check the individual rig states until all are idle.
5. The emergency Totality override retains the existing independent entry point,
   including its ability to operate without GPS or selected input files.

APPLY may occur ahead of the event, but START retains the existing strict UTC
date gate; an expired sequence must be prepared again. The applied context is
runtime-session state, restored after a portal/browser restart; after a runtime
restart it must be applied again. The service's existing recovery snapshots for
in-flight sequences are unaffected. File changes invalidate the applied context.

CLEAN deletes only recognized unused generated DEBUG/DRY-RUN circumstances,
never original eclipse configuration, characterizations or the current applied
file. APPLY also prunes such files older than 24 hours. Neither action runs
while a RIG is active or starting.

The timeline displays true UTC positions with label leaders where contacts are
close together. The blue row is UTC; the orange row is local time derived from
the synchronized timezone, with its numeric offset as fallback. Progress is
time-based, not a claim that photos have been acquired. Photo counts on each
RIG originate in runtime-reported capture groups. Unscoped log entries belong to
General, not RIG 1.
