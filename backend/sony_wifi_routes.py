"""Thin HTTP command/display adapter for Sony Wi-Fi registration."""
import time
from flask import jsonify, request
from backend.runtime_interlock import TriggerActiveError
from backend.runtime_rpc import RuntimeOutcomeUnknownError, RuntimeRemoteError, runtime_client_enabled
from backend.sony_camera_registry import SonyRegistryError
from backend.sony_sdk_client import SonyBridgeError, normalize_mac
from backend.sony_registry_operations import operate, valid_browser_origin


def register_sony_wifi_routes(app, *, runtime_getter, config_loader, trigger_busy, maintenance_busy, config_changed=lambda: None):
    @app.route('/api/sony-wifi/<operation>', methods=['GET', 'POST'])
    def sony_wifi(operation):
        read_only = operation in {'list', 'status'}
        if operation not in {'list', 'status', 'discover', 'register', 'delete'}:
            return jsonify(error='Unknown Sony operation'), 404
        if request.method != ('GET' if read_only else 'POST'):
            return jsonify(error='Invalid method'), 405
        if not read_only:
            # Reject cross-origin enrollment and non-JSON form submissions.
            if not valid_browser_origin(request.headers.get('Origin'), request.host_url,
                    remote_addr=request.remote_addr, forwarded_proto=request.headers.get('X-Forwarded-Proto'),
                    fetch_site=request.headers.get('Sec-Fetch-Site')):
                return jsonify(error='Cross-origin request rejected'), 403
            if maintenance_busy():
                return jsonify(error='Camera maintenance is running'), 409
        payload = {} if read_only else request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error='JSON object required'), 400
        runtime = None
        try:
            runtime = runtime_getter()
            if runtime_client_enabled():
                result = runtime.sony_registry_operation(operation, payload)
            else:
                result = operate(operation, payload, trigger_busy=trigger_busy,
                                 config_loader=config_loader, runtime=runtime)
        except RuntimeOutcomeUnknownError:
            # The RPC may have persisted the registration. Read the runtime's
            # public registry without resubmitting credentials or claiming a
            # new connection test has passed.
            if operation == 'register' and runtime is not None:
                try:
                    mac = normalize_mac(payload.get('mac_address'))
                    confirmed = None
                    for attempt in range(3):
                        if attempt:
                            time.sleep(0.5)
                        listing = runtime.sony_registry_operation('list', {})
                        confirmed = next((record for record in listing['cameras']
                            if isinstance(record, dict) and record.get('mac_address') == mac and record.get('registered') is True), None)
                        if confirmed is not None:
                            break
                except (KeyError, TypeError, ValueError, OSError, RuntimeError):
                    confirmed = None
                if confirmed is not None:
                    result = {'camera': confirmed, 'confirmation': 'registry'}
                else:
                    return jsonify(error='RPC_OUTCOME_UNKNOWN', code='RPC_OUTCOME_UNKNOWN'), 503
            else:
                return jsonify(error='RPC_OUTCOME_UNKNOWN', code='RPC_OUTCOME_UNKNOWN'), 503
        except (SonyRegistryError, SonyBridgeError, RuntimeRemoteError, TriggerActiveError) as exc:
            # Never include arbitrary exception text (especially credentials).
            code = getattr(exc, 'code', None)
            if not isinstance(code, str) or not code.isascii() or not code.replace('_', '').isalnum() or len(code) > 80:
                code = 'TRIGGER_RUNNING' if isinstance(exc, TriggerActiveError) or getattr(exc, 'error_type', None) == 'TriggerActiveError' else 'SONY_OPERATION_FAILED'
            return jsonify(error=code, code=code), 409
        except ValueError:
            return jsonify(error='Invalid Sony request'), 400
        except (OSError, RuntimeError):
            return jsonify(error='Sony service unavailable'), 503
        finally:
            if operation in {'delete', 'register'}:
                # Deletion or orphan repair can persist a RIG change even if
                # a subsequent step fails. Reload the portal cache either way.
                try:
                    config_changed()
                except (OSError, ValueError, RuntimeError):
                    app.logger.warning('Unable to refresh RIG configuration after Sony registration change')
        response = jsonify(result)
        response.headers['Cache-Control'] = 'no-store'
        return response
