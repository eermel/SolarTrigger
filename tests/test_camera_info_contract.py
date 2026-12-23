"""Camera tab contract: identical presentation for heterogeneous cameras."""
from copy import deepcopy
import unittest

from backend.camera_info_contract import PARAMETERS, settings_rows, with_camera_display


class CameraInfoContractTests(unittest.TestCase):
    def test_three_adapters_share_order_without_inventing_support(self):
        def row(name, actual, target, status='compliant', access='Remote'):
            return dict(name=name, actual=actual, target=target, status=status, access=access)

        usb_binding = {'backend': 'gphoto2', 'manufacturer': 'Nikon'}
        nikon = {'model': 'Nikon DSC D850', 'battery': 60,
                 'observed_at_utc': '2026-12-22T22:03:07.837649+00:00',
                 'storage_info': {'supported': True, 'media_count': 1},
                 'time_sync': {'status': 'source_unverified'},
                 'eclipse_settings': [row('ExposureProgramMode', 'M', 'M'),
                                      row('FocusMode', 'AF-S', 'Manual', 'manual', 'Manual / read only'),
                                      row('AutoISO', 'Off', 'Off'),
                                      row('HighISONR', 'Off', 'Off'),
                                      row('RAWResolution', '8256x5504', '8256x5504')]}
        a6600 = {'model': 'Sony Alpha-A6600 (PC Control)', 'battery': 73,
                 'storage_info': {'supported': True, 'media_count': 0},
                 'eclipse_settings': [row('FocusMode', 'Manual', 'Manual', access='Manual / SET not proven'),
                                      row('StillImageStoreDestination', 'card+sdram', 'card+sdram')]}
        a7v = {'model': 'ILCE-7M5', 'battery': 100,
               'sony': {'state': 'READY', 'information_stale': False,
                        'observed_at_utc': '2026-12-22T22:04:45Z', 'ip_address': '192.0.2.1',
                        'memory_card': 'present', 'power': {'external_power': 'usb'}},
               'eclipse_settings': [row('ExposureProgramMode', 'M (manual)', 'M (manual)', access='Manual / read only'),
                                    row('FocusMode', 'MF', 'MF', access='Manual'),
                                    row('IsoSensitivity', '100', 'Per phase', 'phase'),
                                    row('DriveMode', 'Single', 'Single')]}
        inputs = [(nikon, usb_binding), (a6600, {**usb_binding, 'manufacturer': 'Sony'}),
                  (a7v, {'backend': 'sony_sdk', 'manufacturer': 'Sony'})]
        results = []
        for original, binding in inputs:
            before = deepcopy(original)
            result = with_camera_display(original, binding)
            display = result.pop('camera_display')
            self.assertEqual(original, before)
            self.assertEqual(result, original)
            self.assertEqual(tuple((r['name'], r['label']) for r in display['settings']), PARAMETERS)
            self.assertTrue(display['settings_available'])
            results.append(display)
        d850, usb_sony, wifi_sony = results
        self.assertEqual(set(d850), set(usb_sony))
        self.assertEqual(set(d850), set(wifi_sony))
        self.assertEqual(d850['transport'], 'USB')
        self.assertEqual(d850['ip_address'], 'N/A')
        self.assertEqual(d850['power_source'], 'Unknown')
        self.assertEqual(wifi_sony['transport'], 'Wi-Fi')
        self.assertEqual(wifi_sony['connection_status'], 'READY')
        self.assertEqual(wifi_sony['power_source'], 'USB')
        self.assertEqual(wifi_sony['storage_info'], {'card_status': 'present'})
        self.assertEqual(usb_sony['storage_info']['media_count'], 0)
        self.assertEqual(d850['time_sync']['status'], 'source_unverified')
        def settings(display):
            return {r['name']: r for r in display['settings']}
        self.assertEqual(settings(d850)['ExposureProgramMode']['actual'], 'M (manual)')
        self.assertEqual(settings(d850)['FocusMode']['status'], 'manual')
        self.assertEqual(settings(usb_sony)['FocusMode']['actual'], 'MF')
        self.assertEqual(settings(usb_sony)['FocusMode']['access'], 'Manual / SET not proven')
        self.assertEqual(settings(usb_sony)['StillImageStoreDestination']['actual'], 'Memory card + SDRAM')
        expected = (
            'ExposureProgramMode', 'ShutterType', 'TimeShiftShooting', 'FileType',
            'RAW_FileCompressionType', 'StillImageStoreDestination', 'WhiteBalance',
            'LongExposureNR', 'FocusMode', 'AFWithShutter', 'PreAF',
        )
        for display in results:
            self.assertEqual(tuple(settings(display)), expected)
            self.assertNotIn('AutoISO', settings(display))
            self.assertNotIn('HighISONR', settings(display))
            self.assertNotIn('RAWResolution', settings(display))

    def test_no_evidence_is_not_a_supported_or_current_setting(self):
        unknown = settings_rows()
        for row in unknown:
            self.assertEqual((row['actual'], row['target'], row['status'], row['access']),
                             ('Unknown', 'Not established', 'unknown', 'Unknown'))
        display = with_camera_display({'sony': {'state': 'RECOVERING', 'information_stale': True},
                                      'eclipse_settings': [{'name': 'FocusMode', 'actual': 'MF',
                                                            'target': 'MF', 'status': 'compliant'}]},
                                     {'backend': 'sony_sdk'})['camera_display']
        self.assertEqual(display['settings'], unknown)
        self.assertFalse(display['settings_available'])
        self.assertIsNone(display['storage_info'])
        self.assertEqual(display['connection_status'], 'RECOVERING')
        unknown_actual = settings_rows([{'name': 'PreAF', 'actual': 'Not reported',
                                         'target': 'Off', 'status': 'compliant'}])[10]
        self.assertEqual(unknown_actual['status'], 'unknown')
        self.assertEqual(unknown_actual['target'], 'Off')


if __name__ == '__main__':
    unittest.main()
