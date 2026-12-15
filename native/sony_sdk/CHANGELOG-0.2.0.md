# 0.2.0 — hardening increment
Based on the uploaded Pi-tested 0.1.0 source. No SolarTrigger changes.

- Capture timeout is a minimum, default 30 s. Budget = max(minimum, 2 × theoretical exposure sum + 10 s + count). The extra exposure sum allows for potential dark-frame processing; this is a conservative heuristic, not a measured bound. Reject unknown/Bulb shutter codes and budgets over one hour. Assumes fixed 1 EV bracket and the Sony rational shutter encoding; actual camera limits can differ.
- Network error/recovered warnings explicitly update network_degraded; the error increments the fault counter even if generation is unchanged.
- Recovery validates release, S1/S2, card idle and stable callback count; checks state again before clearing marker. Automatic recovery during watch, and before the next operation for idle incidents without pending markers. `recover-auto` never replays shots; after in-process uncertain capture it waits for the full capture budget plus 5 s; inherited markers require manual inspection. Recovery is not a continuous background worker. Delayed callbacks beyond quarantine cannot be reliably attributed by SDK event alone.
- `power` decodes known battery indicator values; unknown/sentinel values remain unknown; charging remains unknown. Watch samples power and logs observed transitions; no continuous telemetry outside watch.
- `--yes` explicitly authorizes bench/characterize/validate/multi without prompts. Initial credential enrollment and time-setting confirmation remain intentional.
- Existing persistent log/CSV retained. No production profile publishing, automatic UTC trust or physical timing qualification yet. Quiet interval unchanged pending native measurements.

## Local verification
CMake mock build and ctest passed. CLI simulator characterization 27/27 and validation 21/21 callbacks. Added checks for dynamic timeout, network degradation without generation change, quarantine, inherited marker, manual recovery, and battery decoding. Native Sony SDK was not included in the archive; native compile and hardware qualification remain required.

## Pi acceptance
Build in a separate directory; exit old lab first. Reuse existing credentials under ~/.sony-remote-lab (do not delete pending markers). Run discover/connect, power, set ShutterSpeed 655370, bracket 9 without network interruption (expect 9/9). Then set ShutterSpeed 65540, repeat network cut during bracket, inspect sessions/events, watch 60 or recover-auto after quarantine. Verify S1/S2 and card idle, and verify RAW files separately. Do not retry the interrupted shot automatically.
