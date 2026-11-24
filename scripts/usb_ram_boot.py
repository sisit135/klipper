#!/usr/bin/env python3
# Authenticate and download a Klipper SRAM application over STM32 USB DFU.

import argparse
import errno
import hashlib
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import time

APP_BASE = 0x20000000
APP_END = 0x20020000
BLOCK_SIZE = 64
DNLOAD, GETSTATUS, CLRSTATUS, ABORT = 1, 3, 4, 6
IDLE, DNLOAD_IDLE, MANIFEST_WAIT_RESET, ERROR = 2, 5, 8, 10


def read_image(path, signature, public_key):
    with path.open('rb') as source:
        image = source.read(APP_END - APP_BASE + 1)
    if not 8 <= len(image) <= APP_END - APP_BASE:
        raise ValueError('Image size is outside the STM32F407 SRAM window')
    msp, entry = struct.unpack_from('<II', image)
    reset_address = entry & ~1
    if (msp != APP_END or not entry & 1
            or not APP_BASE + 8 <= reset_address < APP_BASE + len(image)):
        raise ValueError('Image does not have an STM32F407 SRAM vector table')
    # Authenticate the same bytes that will be sent to USB.
    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory) / 'image.bin'
        snapshot.write_bytes(image)
        subprocess.run(
            ['openssl', 'pkeyutl', '-verify', '-pubin',
             '-inkey', str(public_key), '-rawin', '-in', str(snapshot),
             '-sigfile', str(signature)],
            check=True, stdout=subprocess.DEVNULL)
    header = struct.pack('<8sII32s', b'KLRAM001', APP_BASE, len(image),
                         hashlib.sha256(image).digest())
    return header, image


def device_path(device):
    return '%d-%s' % (device.bus, '.'.join(map(str, device.port_numbers or ())))


def find_dfu(devices, port):
    for device in devices:
        if device_path(device) != port:
            continue
        for config in device:
            for interface in config:
                if (interface.bInterfaceClass, interface.bInterfaceSubClass,
                    interface.bInterfaceProtocol) == (0xfe, 1, 2):
                    if (config.bConfigurationValue, interface.bInterfaceNumber,
                        interface.bAlternateSetting) == (1, 0, 0):
                        dfu_desc = bytes(interface.extra_descriptors)
                        if dfu_desc == bytes((9, 0x21, 1, 0, 0, BLOCK_SIZE,
                                              0, 0x10, 0x01)):
                            return device
    raise ValueError('No matching DFU device at USB port %s' % port)


def download(device, header, image):
    def send(request, block=0, data=b''):
        count = device.ctrl_transfer(0x21, request, block, 0, data, 5000)
        if count != len(data):
            raise ValueError('Short DFU write')

    def status():
        data = device.ctrl_transfer(0xa1, GETSTATUS, 0, 0, 6, 5000)
        if len(data) != 6:
            raise ValueError('Short DFU status reply')
        return data[0], data[4]

    def expect(expected):
        error, state = status()
        if error or state != expected:
            raise ValueError('DFU status %d in state %d, expected state %d'
                             % (error, state, expected))

    _, state = status()
    if state == ERROR:
        send(CLRSTATUS)
    elif state == DNLOAD_IDLE:
        send(ABORT)
    expect(IDLE)
    send(DNLOAD, 0, header)
    expect(DNLOAD_IDLE)
    block = 1
    for offset in range(0, len(image), BLOCK_SIZE):
        send(DNLOAD, block, image[offset:offset + BLOCK_SIZE])
        expect(DNLOAD_IDLE)
        block += 1
    send(DNLOAD, block)
    expect(MANIFEST_WAIT_RESET)


def wait_cdc(port, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for entry in Path('/sys/class/tty').glob('ttyACM*'):
            if port in {part.name for part in entry.resolve().parents}:
                device = Path('/dev') / entry.name
                if device.exists():
                    return device
        time.sleep(0.1)
    raise ValueError('Timed out waiting for CDC-ACM at USB port %s' % port)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image', type=Path)
    parser.add_argument('--signature', type=Path, required=True)
    parser.add_argument('--public-key', type=Path, required=True)
    parser.add_argument('--port', required=True,
                        help='Linux USB path, e.g. 1-2.3')
    parser.add_argument('--vid', type=lambda s: int(s, 0), default=0x1d50)
    parser.add_argument('--pid', type=lambda s: int(s, 0), default=0x614e)
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*', args.port):
        parser.error('--port must be a physical USB path such as 1-2.3')

    try:
        import usb.core
        import usb.util
    except ImportError:
        parser.exit(1, 'PyUSB is required for USB RAM boot\n')
    try:
        header, image = read_image(args.image, args.signature, args.public_key)
        devices = usb.core.find(find_all=True, idVendor=args.vid,
                                idProduct=args.pid)
        device = find_dfu(devices, args.port)
        try:
            usb.util.claim_interface(device, 0)
            download(device, header, image)
        finally:
            # A successful manifestation may already have detached the device.
            try:
                usb.util.dispose_resources(device)
            except usb.core.USBError as exc:
                if exc.errno != errno.ENODEV:
                    raise
        print(wait_cdc(args.port, 10))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, 'USB RAM boot failed: %s\n' % exc)


if __name__ == '__main__':
    main()
