# Tests for the Raspberry Pi side of the RAM boot protocol.

import contextlib
import hashlib
import io
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import usb_ram_boot as boot


class DfuDevice:
    def __init__(self):
        self.state = boot.ERROR
        self.error = 7
        self.blocks = []

    def ctrl_transfer(self, request_type, request, number, index, data,
                      timeout):
        if request_type == 0xa1 and request == boot.GETSTATE:
            return bytes((self.state,))
        if request_type == 0xa1 and request == boot.GETSTATUS:
            return bytes((self.error, 0, 0, 0, self.state, 0))
        if request == boot.CLRSTATUS:
            self.state, self.error = boot.IDLE, 0
        elif request == boot.DNLOAD:
            self.blocks.append((number, data))
            self.state = (boot.DNLOAD_IDLE if data
                          else boot.MANIFEST_WAIT_RESET)
        else:
            raise AssertionError('Unexpected request %d' % request)
        return len(data)


class HostTests(unittest.TestCase):
    def test_discovery_matches_mcu_and_rejects_ambiguity(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            (out / 'klipper.bin').touch()
            (out / 'app_fw_image_stm32f407.sig').touch()
            (out / 'app_fw_image_stm32f446.bin').touch()
            (out / 'app_fw_image_stm32f407_ignored.bin').mkdir()
            with self.assertRaisesRegex(ValueError, 'No supported STM32'):
                boot.discover_image(out, None)
            h7 = out / 'app_fw_image_stm32h743.bin'
            h7.touch()
            self.assertEqual(boot.discover_image(out, None), (h7, 'stm32h743'))
            f4 = out / 'app_fw_image_stm32f407_test.bin'
            f4.touch()
            self.assertEqual(boot.discover_image(out, 'stm32f407'),
                             (f4, 'stm32f407'))
            with self.assertRaisesRegex(ValueError, 'Multiple'):
                boot.discover_image(out, None)

    def test_signed_image_and_tampering(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private = root / 'private.pem'
            public = root / 'public.pem'
            image = root / 'app.bin'
            signature = root / 'app.sig'
            subprocess.run(['openssl', 'genpkey', '-algorithm', 'Ed25519',
                            '-out', str(private)], check=True)
            subprocess.run(['openssl', 'pkey', '-in', str(private), '-pubout',
                            '-out', str(public)], check=True)
            for mcu, base, stack, other in (
                    ('stm32f407', 0x20000000, 0x20020000, 'stm32h743'),
                    ('stm32h743', 0x24000000, 0x24080000, 'stm32f407')):
                with self.subTest(mcu=mcu):
                    payload = struct.pack('<II', stack, base + 9) + b'\x00\xbf'
                    image.write_bytes(payload)
                    subprocess.run(['openssl', 'pkeyutl', '-sign', '-rawin',
                                    '-inkey', str(private), '-in', str(image),
                                    '-out', str(signature)], check=True)
                    header, data = boot.read_image(image, signature, public,
                                                   mcu)
                    self.assertEqual(data, payload)
                    self.assertEqual(struct.unpack('<8sII32s', header),
                                     (b'KLRAM001', base, len(payload),
                                      hashlib.sha256(payload).digest()))
                    with self.assertRaisesRegex(ValueError, 'vector table'):
                        boot.read_image(image, signature, public, other)
                    image.write_bytes(payload + b'\x00')
                    with self.assertRaises(subprocess.CalledProcessError):
                        boot.read_image(image, signature, public, mcu)

    def test_dfu_device_must_match_selected_mcu(self):
        interface = SimpleNamespace(
            bInterfaceClass=0xfe, bInterfaceSubClass=1, bInterfaceProtocol=2,
            bInterfaceNumber=0, bAlternateSetting=0,
            extra_descriptors=bytes((9, 0x21, 1, 0, 0, 64, 0, 0x10, 1)))

        class Configuration(list):
            bConfigurationValue = 1

        class Device(list):
            bus = 1
            port_numbers = (2, 3)
            bcdDevice = 0x0101

        device = Device([Configuration([interface])])
        self.assertIs(boot.find_dfu([device], '1-2.3', 'stm32h743'), device)
        with self.assertRaisesRegex(ValueError, 'No stm32f407 RAM DFU loader'):
            boot.find_dfu([device], '1-2.3', 'stm32f407')

    def test_probe_only_downloads_for_matching_dfu(self):
        usb = ModuleType('usb')
        usb.core = ModuleType('usb.core')
        usb.util = ModuleType('usb.util')
        device = DfuDevice()
        usb.core.find = lambda **kwargs: []
        usb.util.claim_interface = lambda device, interface: None
        usb.util.dispose_resources = lambda device: None
        modules = {'usb': usb, 'usb.core': usb.core, 'usb.util': usb.util}
        args = ['usb_ram_boot.py', '--if-present', '--mcu', 'stm32h743',
                '--port', '1-2.3', '--public-key', 'trusted.pem',
                '--vid', '0x1d50', '--pid', '0x6150']
        with patch.dict(sys.modules, modules), patch.object(sys, 'argv', args):
            with patch.object(boot, 'read_image') as read:
                boot.main()
            read.assert_not_called()

            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                image = root / 'app_fw_image_stm32h743.bin'
                image.touch()
                args.extend(['--out-dir', directory])
                output = io.StringIO()
                signed_image = (bytes(48), b'app')
                with patch.object(usb.core, 'find', return_value=[]) as find, \
                        patch.object(boot, 'find_dfu',
                                     return_value=device) as probe, \
                        patch.object(boot, 'read_image',
                                     return_value=signed_image) as read, \
                        patch.object(boot, 'wait_cdc',
                                     return_value='/dev/ttyACM1'), \
                        contextlib.redirect_stdout(output):
                    boot.main()
                find.assert_called_once_with(find_all=True, idVendor=0x1d50,
                                             idProduct=0x6150)
                probe.assert_called_once_with([], '1-2.3', 'stm32h743')
                read.assert_called_once_with(image, image.with_suffix('.sig'),
                                             Path('trusted.pem'), 'stm32h743')
                self.assertEqual(device.blocks,
                                 [(0, bytes(48)), (1, b'app'), (2, b'')])
                self.assertEqual(output.getvalue().strip(), '/dev/ttyACM1')

    def test_download_recovers_and_numbers_blocks(self):
        device = DfuDevice()
        header = bytes(48)
        image = bytes(65)
        boot.download(device, header, image)
        self.assertEqual(device.blocks,
                         [(0, header), (1, bytes(64)), (2, bytes(1)), (3, b'')])

    def test_pending_manifest_does_not_boot_previous_image(self):
        device = DfuDevice()
        device.state = boot.MANIFEST_SYNC
        with self.assertRaisesRegex(ValueError, 'reset the MCU'):
            boot.download(device, bytes(48), bytes(65))
        self.assertEqual(device.blocks, [])

    def test_download_stops_on_device_error(self):
        device = DfuDevice()
        transfer = device.ctrl_transfer

        def corrupt(request_type, request, number, index, data, timeout):
            count = transfer(request_type, request, number, index, data,
                             timeout)
            if request_type == 0x21 and request == boot.DNLOAD and number == 1:
                device.state, device.error = boot.ERROR, 7
            return count

        device.ctrl_transfer = corrupt
        with self.assertRaisesRegex(ValueError, 'DFU status 7'):
            boot.download(device, bytes(48), bytes(65))
        self.assertEqual(len(device.blocks), 2)


if __name__ == '__main__':
    unittest.main()
