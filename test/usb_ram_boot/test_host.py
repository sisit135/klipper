# Tests for the Raspberry Pi side of the RAM boot protocol.

import hashlib
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import usb_ram_boot as boot


class DfuDevice:
    def __init__(self):
        self.state = boot.ERROR
        self.error = 7
        self.blocks = []

    def ctrl_transfer(self, request_type, request, number, index, data,
                      timeout):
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
    def test_signed_image_and_tampering(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private = root / 'private.pem'
            public = root / 'public.pem'
            image = root / 'app.bin'
            signature = root / 'app.sig'
            payload = struct.pack('<II', boot.APP_END, boot.APP_BASE + 9)
            payload += b'\x00\xbf'
            image.write_bytes(payload)
            subprocess.run(['openssl', 'genpkey', '-algorithm', 'Ed25519',
                            '-out', str(private)], check=True)
            subprocess.run(['openssl', 'pkey', '-in', str(private), '-pubout',
                            '-out', str(public)], check=True)
            subprocess.run(['openssl', 'pkeyutl', '-sign', '-rawin',
                            '-inkey', str(private), '-in', str(image),
                            '-out', str(signature)], check=True)
            header, data = boot.read_image(image, signature, public)
            self.assertEqual(data, payload)
            self.assertEqual(struct.unpack('<8sII32s', header),
                             (b'KLRAM001', boot.APP_BASE, len(payload),
                              hashlib.sha256(payload).digest()))
            image.write_bytes(payload + b'\x00')
            with self.assertRaises(subprocess.CalledProcessError):
                boot.read_image(image, signature, public)

    def test_download_recovers_and_numbers_blocks(self):
        device = DfuDevice()
        header = bytes(48)
        image = bytes(65)
        boot.download(device, header, image)
        self.assertEqual(device.blocks,
                         [(0, header), (1, bytes(64)), (2, bytes(1)), (3, b'')])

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
