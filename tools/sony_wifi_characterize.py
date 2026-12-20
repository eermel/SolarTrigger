"""Exclusive real-camera single-exposure characterization; not eclipse execution."""
import argparse
import json
from pathlib import Path
import time

from backend.runtime_rpc import runtime_socket_path
from backend.sony_camera_registry import SonyCameraRegistry
from backend.sony_sdk_client import normalize_mac
from backend.sony_wifi_profile import characterize, load_candidate, save_candidate, shutter_code, exposure_seconds, _confirmed_result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('characterize', 'show', 'test-photo'))
    parser.add_argument('mac')
    parser.add_argument('--shutter', action='append', default=[])
    parser.add_argument('--iso', type=int, action='append', default=[])
    parser.add_argument('--aperture-code', type=int, required=False, help='Sony SDK aperture code, e.g. 560 for f/5.6; 0 means leave a fixed manual aperture unchanged')
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--replace-reference', action='store_true', help='Explicitly replace an existing shared model reference')
    parser.add_argument('--yes', action='store_true', help='Explicitly approve real captures and changes to camera settings')
    args = parser.parse_args(argv)
    try:
        mac = normalize_mac(args.mac)
        registry = SonyCameraRegistry()
        record = registry.get(mac)
        if record is None:
            raise ValueError('Camera not registered')
        if args.operation == 'show':
            profile = load_candidate(mac, record['model'])
            print(json.dumps({k:v for k,v in profile.items() if k != 'observations'}, indent=2))
            return 0
        if not args.yes or not args.shutter or not args.iso or args.aperture_code is None:
            parser.error('Capture requires --yes, --shutter, --iso and an explicit --aperture-code')
        # Conservative guard: stop the installed runtime, even if its socket is stale.
        # Native locks still enforce same-MAC ownership against other processes.
        if Path(runtime_socket_path()).exists():
            raise RuntimeError('Stop SolarTrigger runtime before characterization')
        requested = [(shutter_code(s), iso, args.aperture_code) for s in args.shutter for iso in args.iso]
        if args.operation == 'characterize':
            if not args.replace_reference:
                try:
                    load_candidate(mac, record['model'])
                except FileNotFoundError:
                    pass
                else:
                    raise ValueError('Shared reference already exists; use --replace-reference explicitly')
            with registry.open_registered(mac) as client:
                profile = characterize(client, record, requested, repeats=args.repeats)
            path = save_candidate(profile)
            print(json.dumps({'candidate': str(path), 'captures': len(profile['observations']), 'qualification': 'CANDIDATE'}))
        else:
            if len(requested) != 1:
                raise ValueError('test-photo requires exactly one exposure cell')
            profile = load_candidate(mac, record['model'])
            s, iso, aperture = requested[0]
            matches = [c for c in profile['cells'] if c.get('frames', 1) == 1 and c['iso'] == iso and c['aperture'] == aperture and exposure_seconds(c['shutter']) == exposure_seconds(s)]
            if len(matches) != 1:
                raise ValueError('Exposure cell not characterized')
            cell = matches[0]
            with registry.open_registered(mac) as client:
                t0 = time.monotonic_ns()
                token = client.call('prepare_production', cell['shutter'], iso, aperture, timeout_s=30)
                t1 = time.monotonic_ns()
                result = client.call('fire_production', token['token'], 30, t1 + 5_000_000_000, timeout_s=max(45, 2 * exposure_seconds(s) + 25))
                t2 = time.monotonic_ns()
                _confirmed_result(result)
            prepare_ms, photo_ms = (t1-t0)/1e6, (t2-t1)/1e6
            ok = prepare_ms <= cell['prepare_budget_ms'] and photo_ms <= cell['photo_budget_ms']
            print(json.dumps({'result': result, 'prepare_ms': prepare_ms, 'photo_ms': photo_ms, 'within_candidate_budget': ok, 'qualification': 'CANDIDATE'}))
            return 0 if ok else 1
    except (Exception, KeyboardInterrupt) as exc:
        # Avoid unexpected third-party/native messages containing private data.
        print(json.dumps({'error': getattr(exc, 'code', type(exc).__name__)}))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
