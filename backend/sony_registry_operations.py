"""Server-side Sony Wi-Fi enrollment and public inventory projections.

No capture or credential retrieval operation is exposed here. The runtime owns
native sessions; enrollment is serialized with trigger admission and the native
per-MAC lock remains the final ownership barrier.
"""
from urllib.parse import urlsplit
from copy import deepcopy
from backend.runtime_interlock import trigger_idle_section
from backend.lens_discovery import optics_view, focus_view, reset_camera_optics
from backend.sony_camera_registry import SonyCameraRegistry, SonyRegistryError
from backend.sony_sdk_client import normalize_mac
from backend.sony_worker_binding import is_sony_sdk, sony_binding_mac


def valid_browser_origin(origin, host_url, *, remote_addr=None, forwarded_proto=None, fetch_site=None):
    """Respect only the local nginx TLS termination; reject cross-origin forms."""
    if fetch_site == 'cross-site':
        return False
    if origin is None:
        return True  # Non-browser clients still require a JSON request.
    try:
        actual = urlsplit(origin)
        expected = urlsplit(host_url)
        scheme = expected.scheme
        if remote_addr in {'127.0.0.1', '::1'} and forwarded_proto == 'https':
            scheme = 'https'
        return (actual.scheme == scheme and actual.netloc.lower() == expected.netloc.lower()
                and not actual.path and not actual.query and not actual.fragment
                and actual.username is None and actual.password is None)
    except (ValueError, AttributeError):
        return False


_BINDING_KEYS = ('device_id', 'manufacturer', 'model', 'backend', 'transport', 'mac_address')


def binding_from_record(record):
    return {**{key: record[key] for key in _BINDING_KEYS}, 'alias': record['name']}


class _RemotePublicRegistry:
    """Portal-only read access; the daemon retains private registry ownership."""

    def list(self):
        from backend.runtime_rpc import RuntimeClient, RuntimeRpcError
        try:
            response = RuntimeClient().call('sony.list', {}, timeout=5.0)
        except RuntimeRpcError:
            raise SonyRegistryError('SONY_REGISTRY_UNAVAILABLE') from None
        if not isinstance(response, dict) or not isinstance(response.get('cameras'), list):
            raise SonyRegistryError('INVALID_REGISTRY_RESPONSE')
        return response['cameras']

    def get(self, mac_address):
        mac = normalize_mac(mac_address)
        matches = [record for record in self.list() if record.get('mac_address') == mac]
        if len(matches) > 1:
            raise SonyRegistryError('INVALID_REGISTRY_RESPONSE')
        return matches[0] if matches else None


def portal_registry():
    """Never open private credentials or create their directory in RPC mode."""
    from backend.runtime_rpc import runtime_client_enabled
    return _RemotePublicRegistry() if runtime_client_enabled() else SonyCameraRegistry()


def canonical_binding(binding, registry=None):
    """Never accept client-supplied identity metadata as registry authority."""
    mac = sony_binding_mac(binding)
    record = (registry or SonyCameraRegistry()).get(mac)
    if record is None:
        raise ValueError('Sony Wi-Fi camera is not registered')
    return binding_from_record(record)


def registered_inventory(inventory, registry=None):
    """Merge persistent bindable entries without a discovery or connection."""
    registry = registry or SonyCameraRegistry()
    cameras = [entry for entry in inventory.get('camera', []) if not is_sony_sdk(entry)]
    for record in registry.list():
        cameras.append({**binding_from_record(record), 'category': 'camera',
                        'pilotable': True, 'present': None})
    return {**inventory, 'camera': cameras}


def _persist_rig_config(config):
    from backend.rig_runtime import _resolve_rig_config_file, TRIGGER_DIR
    from backend.rig_config import save
    save(_resolve_rig_config_file(TRIGGER_DIR), config, preserve_owner=True)


def operate(operation, payload, *, trigger_busy, config_loader, runtime,
            registry_factory=SonyCameraRegistry, config_saver=_persist_rig_config):
    if not isinstance(payload, dict):
        raise ValueError('Invalid Sony request')
    if operation == 'list':
        if payload:
            raise ValueError('Invalid Sony request')
        return {'cameras': registry_factory().list()}
    if operation == 'status':
        if payload:
            raise ValueError('Invalid Sony request')
        config = config_loader()
        cameras = []
        for rig in config.get('rigs', []):
            entry = (rig.get('devices') or {}).get('camera')
            if not is_sony_sdk(entry):
                continue
            mac = sony_binding_mac(entry)
            rig_id = rig['rig_id']
            worker = runtime.get_for_rig(rig_id)
            view = None
            if worker is not None:
                try:
                    read = getattr(worker, 'sony_status', None) or worker.read_info
                    info = read()
                    if (info.get('sony') or {}).get('mac_address') == mac:
                        from backend.sony_camera_maintenance import decorate_info
                        view = decorate_info(info, rig)
                        if trigger_busy():
                            view['diagnostic_ready'] = False
                except Exception:
                    pass  # no stale READY or unrelated worker status
            cameras.append({'rig_id': rig_id, 'mac_address': mac, 'info': view, 'optics': optics_view(rig, view), 'focus': focus_view(rig, view)})
        return {'cameras': cameras}
    fields = {'discover': set(), 'register': {'mac_address', 'name', 'username', 'password'}, 'delete': {'mac_address'}}
    if operation not in fields or set(payload) != fields[operation]:
        raise ValueError('Invalid Sony request')
    with trigger_idle_section(trigger_busy):
        registry = registry_factory()
        if operation == 'discover':
            return {'cameras': registry.discover()}
        mac = normalize_mac(payload['mac_address'])
        if operation == 'delete':
            if registry.get(mac) is None:
                raise SonyRegistryError('NOT_REGISTERED')
            config = deepcopy(config_loader())
            detached = []
            for rig in config.get('rigs', []):
                devices = rig.get('devices') or {}
                entry = devices.get('camera')
                if is_sony_sdk(entry) and sony_binding_mac(entry) == mac:
                    reset_camera_optics(rig, entry, None)
                    devices['camera'] = None
                    if rig.get('focus_mode') == 'autofocus':
                        rig['focus_mode'] = 'manual'
                    detached.append(rig['rig_id'])
            runtime.forget_sony_camera(mac, config,
                persist=lambda: config_saver(config) if detached else None,
                remove_record=lambda: registry.delete(mac))
            return {'deleted': True, 'mac_address': mac, 'detached_rigs': detached}
        config = deepcopy(config_loader())
        orphaned = []
        for rig in config.get('rigs', []):
            devices = rig.get('devices') or {}
            entry = devices.get('camera')
            if is_sony_sdk(entry) and sony_binding_mac(entry) == mac:
                if registry.get(mac) is not None:
                    raise SonyRegistryError('CAMERA_BOUND')
                reset_camera_optics(rig, entry, None)
                devices['camera'] = None
                orphaned.append(rig['rig_id'])
        if orphaned:
            # Release stale owners under the same admission guard before enrollment.
            runtime.forget_sony_camera(mac, config, persist=lambda: config_saver(config),
                                       remove_record=lambda: None)
        return {'camera': registry.register(mac, payload['name'], payload['username'], payload['password'])}
