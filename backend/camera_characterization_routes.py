"""Thin HTTP adapter; live debug messages deliberately never enter disk logs."""
from flask import jsonify, request
from backend.camera_characterization import JOB
from backend.camera_worker_runtime import get_camera_worker_runtime
from backend.device_inventory import get_cached_inventory, reclassify_cached_cameras
from backend.runtime_interlock import TriggerActiveError, start_maintenance_if_trigger_idle
from backend.runtime_rpc import RuntimeClient, RuntimeRpcError, RuntimeOutcomeUnknownError, runtime_client_enabled
from backend.sony_registry_operations import valid_browser_origin


def sony_characterization_rpc(action, payload=None):
    return RuntimeClient().call('camera.sony_characterization.' + action, payload or {}, timeout=15)


def remote_sony_characterization_status():
    if not runtime_client_enabled():
        return None
    return sony_characterization_rpc('status')



def _trigger_running(snapshot) -> bool:
    state = snapshot() or {}
    if state.get("running"):
        return True
    rigs = state.get("rigs") or {}
    return (
        isinstance(rigs, dict)
        and any(
            isinstance(value, dict) and value.get("running")
            for value in rigs.values()
        )
    )


def register_characterization_routes(app, trigger_snapshot, emit_fn=None):
    reclassified_job_id = None
    last_remote_job_id = None
    visible_sony = False

    def status_snapshot():
        nonlocal reclassified_job_id, last_remote_job_id, visible_sony
        snapshot = JOB.snapshot()
        reclassified_now = False
        result = snapshot.get("result")
        job_id = snapshot.get("job_id")
        if (
            not snapshot.get("running")
            and job_id
            and job_id != reclassified_job_id
            and isinstance(result, dict)
            and result.get("status") in {"SUCCESS", "PARTIAL"}
        ):
            reclassify_cached_cameras()
            reclassified_job_id = job_id
            reclassified_now = True

        cameras = get_cached_inventory()["camera"]
        snapshot["candidates"] = [
            entry
            for entry in cameras
            if entry.get("present") and not entry.get("pilotable")
        ]
        snapshot["recharacterization_candidates"] = [
            entry
            for entry in cameras
            if entry.get("present") and entry.get("pilotable")
        ]
        from backend.camera_profiles import profile_for_model
        from backend.usb_camera_maintenance import functional_complete
        snapshot["qualification_candidates"] = []
        for entry in cameras:
            if not entry.get("present"):
                continue
            candidate = {**entry, "characterized": bool(entry.get("pilotable"))}
            if candidate["characterized"] and str(entry.get("backend", "")).startswith("profile-"):
                profile = profile_for_model(entry.get("model"))
                complete = bool(profile and functional_complete(profile))
                candidate.update(functional_characterized=complete,
                                 reference_action="usb-validate" if complete else "usb-enrich")
            snapshot["qualification_candidates"].append(candidate)
        snapshot["inventory_reclassified"] = reclassified_now
        remote = remote_sony_characterization_status()
        if remote is not None:
            candidates = remote.get('candidates', [])
            if remote.get('job_id') and remote['job_id'] != last_remote_job_id:
                last_remote_job_id = remote['job_id']
                visible_sony = True
            if snapshot.get('running'):
                visible_sony = False
            if remote.get('running') or visible_sony:
                snapshot.update({key: remote.get(key) for key in ('running', 'job_id', 'logs', 'question', 'result')})
            snapshot['qualification_candidates'].extend(candidates)
            snapshot['candidates'].extend(c for c in candidates if not c['characterized'])
            snapshot['recharacterization_candidates'].extend(c for c in candidates if c['characterized'])
        return snapshot

    def notify_status():
        if callable(emit_fn):
            emit_fn("camera_characterization_status", status_snapshot())

    from backend.camera_community_routes import register_camera_community, local_reference

    def community_idle():
        from backend.camera_validation import JOB as VALIDATION_JOB
        from backend.system_maintenance import JOB as SYSTEM_JOB, maintenance_helper_running
        if JOB.running or VALIDATION_JOB.running or SYSTEM_JOB.snapshot().get("running") or maintenance_helper_running():
            return False
        if runtime_client_enabled():
            return RuntimeClient().call("camera.community.references", {"action": "idle"}, timeout=3) is True
        return not _trigger_running(trigger_snapshot)

    def community_reference(action, key=None):
        if runtime_client_enabled():
            payload = {"action": action}
            if key is not None:
                payload["id"] = key
            return RuntimeClient().call("camera.community.references", payload, timeout=10)
        return local_reference(action, key)

    register_camera_community(app, community_idle, community_reference)

    JOB.set_notify_fn(notify_status)
    @app.before_request
    def characterization_exclusive_access():
        if not JOB.running:
            return None
        path = request.path
        # Characterization owns camera access. Allow polling/confirmation/cancel,
        # but no refresh, rebind, reset or acquisition in another browser tab.
        if path.startswith("/api/camera-characterization"):
            return None
        if (path.startswith("/api/trigger/") and path != "/api/trigger/status"
                or path.startswith("/api/rigs/") and request.method != "GET"
                or "/camera/" in path
                or path.startswith("/api/devices")
                or path.startswith("/api/system/erase")):
            return jsonify(error="Camera characterization owns USB access"), 409

    @app.get("/api/camera-characterization")
    def characterization_status():
        try:
            return jsonify(status_snapshot())
        except RuntimeRpcError:
            return jsonify(error='Runtime characterization status unavailable'), 503

    def sony_request(action, payload):
        if not valid_browser_origin(request.headers.get('Origin'), request.host_url,
                remote_addr=request.remote_addr, forwarded_proto=request.headers.get('X-Forwarded-Proto'),
                fetch_site=request.headers.get('Sec-Fetch-Site')):
            return jsonify(error='Cross-origin request rejected'), 403
        try:
            return jsonify(sony_characterization_rpc(action, payload)), 202 if action == 'start' else 200
        except RuntimeOutcomeUnknownError:
            return jsonify(error='RPC_OUTCOME_UNKNOWN: check characterization status; do not retry'), 503
        except RuntimeRpcError as exc:
            return jsonify(error=getattr(exc, 'code', None) or 'Sony characterization request rejected'), 409

    def start_sony(payload, replace, validate_reference=False):
        from backend.camera_validation import JOB as VALIDATION_JOB
        from backend.system_maintenance import JOB as SYSTEM_JOB, maintenance_helper_running
        def admit():
            if JOB.running or VALIDATION_JOB.running or SYSTEM_JOB.snapshot().get('running') or maintenance_helper_running():
                return jsonify(error='Camera or system maintenance is running'), 409
            return sony_request('start', {'locator': payload['locator'], 'replace_existing': replace,
                                          **({'validate_reference': True} if validate_reference else {})})
        try:
            return start_maintenance_if_trigger_idle(lambda: _trigger_running(trigger_snapshot), admit)
        except TriggerActiveError:
            return jsonify(error='Trigger is running'), 409


    @app.post("/api/camera-characterization/start")
    def characterization_start():
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict) or not isinstance(payload.get("locator"), str):
            return jsonify(error="Camera locator is required"), 400
        if runtime_client_enabled() and payload['locator'].startswith('sony:'):
            return start_sony(payload, False)
        with JOB.lock:
            if JOB.running:
                return jsonify(error="Characterization already running"), 409
            # Resolve the selected physical device server-side; never accept
            # caller-supplied profile paths, model names or arbitrary locators.
            candidates = get_cached_inventory()["camera"]
            matches = [e for e in candidates if e.get("transport_locator") == payload.get("locator")
                       and e.get("present") and not e.get("pilotable")]
            if len(matches) != 1:
                return jsonify(error="Unknown or already characterized camera; refresh Devices"), 400

            def admit_characterization():
                runtime = get_camera_worker_runtime()
                runtime.release_idle_workers()
                JOB.start(matches[0])

            try:
                start_maintenance_if_trigger_idle(
                    lambda: _trigger_running(trigger_snapshot),
                    admit_characterization,
                )
            except TriggerActiveError:
                return jsonify(error="Trigger is running"), 409
            except RuntimeError as exc:
                return jsonify(error=str(exc)), 409
        return jsonify(status="started"), 202

    @app.post("/api/camera-characterization/recharacterize")
    def characterization_recharacterize():
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict) or not isinstance(payload.get("locator"), str):
            return jsonify(error="Camera locator is required"), 400
        if runtime_client_enabled() and payload['locator'].startswith('sony:'):
            return start_sony(payload, True)
        with JOB.lock:
            if JOB.running:
                return jsonify(error="Characterization already running"), 409
            matches = [e for e in get_cached_inventory()["camera"] if e.get("transport_locator") == payload["locator"] and e.get("present") and e.get("pilotable")]
            if len(matches) != 1:
                return jsonify(error="Unknown or uncharacterized camera; refresh Devices"), 400

            def admit_recharacterization():
                runtime = get_camera_worker_runtime()
                runtime.release_idle_workers()
                JOB.start(
                    matches[0],
                    replace_existing=True,
                )

            try:
                start_maintenance_if_trigger_idle(
                    lambda: _trigger_running(trigger_snapshot),
                    admit_recharacterization,
                )
            except TriggerActiveError:
                return jsonify(error="Trigger is running"), 409
            except RuntimeError as exc:
                return jsonify(error=str(exc)), 409
        return jsonify(status="started", mode="recharacterize"), 202

    @app.post("/api/camera-characterization/enrich")
    def characterization_enrich():
        """Functional-only enrichment runs under the same exclusive USB job."""
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict) or not isinstance(payload.get("locator"), str):
            return jsonify(error="Camera locator is required"), 400
        if not valid_browser_origin(request.headers.get('Origin'), request.host_url,
                remote_addr=request.remote_addr, forwarded_proto=request.headers.get('X-Forwarded-Proto'),
                fetch_site=request.headers.get('Sec-Fetch-Site')):
            return jsonify(error="Cross-origin request rejected"), 403
        from backend.camera_validation import JOB as VALIDATION_JOB
        from backend.system_maintenance import JOB as SYSTEM_JOB, maintenance_helper_running
        with JOB.lock:
            matches = [e for e in get_cached_inventory()["camera"]
                       if e.get("transport_locator") == payload["locator"] and e.get("present")
                       and e.get("pilotable") and str(e.get("backend", "")).startswith("profile-")]
            if len(matches) != 1:
                return jsonify(error="Existing USB camera profile required; refresh Devices"), 400
            def admit():
                if JOB.running or VALIDATION_JOB.running or SYSTEM_JOB.snapshot().get("running") or maintenance_helper_running():
                    raise RuntimeError("Camera or system maintenance is running")
                remote = remote_sony_characterization_status()
                if remote and remote.get("running"):
                    raise RuntimeError("Sony characterization is running")
                get_camera_worker_runtime().release_idle_workers()
                JOB.start(matches[0], functional_only=True)
            try:
                start_maintenance_if_trigger_idle(lambda: _trigger_running(trigger_snapshot), admit)
            except (TriggerActiveError, RuntimeError) as exc:
                return jsonify(error=str(exc)), 409
        return jsonify(status="started", mode="functional"), 202

    @app.post("/api/camera-characterization/validate-reference")
    def characterization_validate_reference():
        payload = request.get_json(silent=True) or {}
        if (not runtime_client_enabled() or not isinstance(payload, dict)
                or not isinstance(payload.get('locator'), str) or not payload['locator'].startswith('sony:')):
            return jsonify(error='Sony Wi-Fi camera locator required'), 400
        return start_sony(payload, False, validate_reference=True)

    @app.post("/api/camera-characterization/answer")
    def characterization_answer():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify(error="Invalid confirmation"), 400
        try:
            remote = remote_sony_characterization_status()
            if remote is not None and remote.get('running'):
                return sony_request('answer', {'question_id': data.get('question_id'), 'answer': data.get('answer')})
            JOB.respond(data.get("question_id"), data.get("answer"))
        except RuntimeRpcError:
            return jsonify(error='Runtime unavailable'), 503
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        return jsonify(status="accepted")

    @app.post("/api/camera-characterization/cancel")
    def characterization_cancel():
        try:
            remote = remote_sony_characterization_status()
            if remote is not None and remote.get('running'):
                return sony_request('cancel', {'job_id': remote['job_id']})
        except RuntimeRpcError:
            return jsonify(error='Runtime unavailable'), 503
        JOB.cancel()
        return jsonify(status="cancelling")
