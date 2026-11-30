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

# Executable SRAM bounds and stage-1 bcdDevice, matching STM32 Kconfig.
TARGETS = {
    'stm32f407': (0x20000000, 0x20020000, 0x0100),
    'stm32h743': (0x24000000, 0x24080000, 0x0101),
}
DEFAULT_MCU = 'stm32f407'
DEFAULT_OUT = Path(__file__).resolve().parents[1] / 'out'
BLOCK_SIZE = 64
DNLOAD, GETSTATUS, CLRSTATUS, GETSTATE, ABORT = 1, 3, 4, 5, 6
IDLE, DNLOAD_SYNC, DNLOAD_IDLE = 2, 3, 5
MANIFEST_SYNC, MANIFEST_WAIT_RESET, ERROR = 6, 8, 10


class DfuNotFound(ValueError):
    pass


def discover_image(out_dir, mcu):
    targets = (mcu,) if mcu else TARGETS
    matches = []
    for path in sorted(out_dir.glob('app_fw_image_*.bin')):
        if path.is_file():
            for target in targets:
                stem = 'app_fw_image_' + target
                if path.stem == stem or path.stem.startswith(stem + '_'):
                    matches.append((path, target))
    if not matches:
        raise ValueError('No %s application image in %s'
                         % (mcu or 'supported STM32', out_dir))
    if len(matches) > 1:
        raise ValueError('Multiple application images in %s. Specify --mcu '
                         'or pass an image explicitly.' % out_dir)
    return matches[0]


def read_image(path, signature, public_key, mcu):
    app_base, app_end, _ = TARGETS[mcu]
    with path.open('rb') as source:
        image = source.read(app_end - app_base + 1)
    if not 8 <= len(image) <= app_end - app_base:
        raise ValueError('Image size is outside the %s SRAM window' % mcu)
    msp, entry = struct.unpack_from('<II', image)
    reset_address = entry & ~1
    if (msp != app_end or not entry & 1
            or not app_base + 8 <= reset_address < app_base + len(image)):
        raise ValueError('Image does not have a %s SRAM vector table' % mcu)
    # Authenticate the same bytes that will be sent to USB.
    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory) / 'image.bin'
        snapshot.write_bytes(image)
        subprocess.run(
            ['openssl', 'pkeyutl', '-verify', '-pubin',
             '-inkey', str(public_key), '-rawin', '-in', str(snapshot),
             '-sigfile', str(signature)],
            check=True, stdout=subprocess.DEVNULL)
    header = struct.pack('<8sII32s', b'KLRAM001', app_base, len(image),
                         hashlib.sha256(image).digest())
    return header, image


def device_path(device):
    return '%d-%s' % (device.bus, '.'.join(map(str, device.port_numbers or ())))


def find_dfu(devices, port, mcu):
    _, _, version = TARGETS[mcu]
    for device in devices:
        if device_path(device) != port or device.bcdDevice != version:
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
    raise DfuNotFound('No %s RAM DFU loader at USB port %s' % (mcu, port))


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

    data = device.ctrl_transfer(0xa1, GETSTATE, 0, 0, 1, 5000)
    if len(data) != 1:
        raise ValueError('Short DFU state reply')
    state = data[0]
    if state in (MANIFEST_SYNC, MANIFEST_WAIT_RESET):
        raise ValueError('Previous DFU manifestation pending; reset the MCU')
    if state == ERROR:
        send(CLRSTATUS)
    elif state in (DNLOAD_SYNC, DNLOAD_IDLE):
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
    parser.add_argument('image', type=Path, nargs='?',
                        help='application binary (default: discover in out/)')
    parser.add_argument('--out-dir', type=Path, default=DEFAULT_OUT,
                        help='directory to search when image is omitted')
    parser.add_argument('--signature', type=Path,
                        help='detached signature (default: image with .sig)')
    parser.add_argument('--public-key', type=Path, required=True)
    parser.add_argument('--port', required=True,
                        help='Linux USB path, e.g. 1-2.3')
    parser.add_argument('--mcu', choices=TARGETS,
                        help='MCU to boot (default: discovered MCU, or '
                             'stm32f407 for an explicit image)')
    parser.add_argument('--if-present', action='store_true',
                        help='return success if the configured DFU loader '
                             'is absent (requires --mcu)')
    parser.add_argument('--wait-for-dfu', type=int, default=0,
                        help='seconds to wait for the DFU loader to appear')
    parser.add_argument('--vid', type=lambda s: int(s, 0), default=0x1d50)
    parser.add_argument('--pid', type=lambda s: int(s, 0), default=0x614e)
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*', args.port):
        parser.error('--port must be a physical USB path such as 1-2.3')

    if args.if_present and not args.mcu:
        parser.error('--if-present requires --mcu')

    try:
        import usb.core
        import usb.util
    except ImportError:
        parser.exit(1, 'PyUSB is required for USB RAM boot\n')
    try:
        mcu = args.mcu
        image_path = args.image
        if mcu is None and image_path is None:
            image_path, mcu = discover_image(args.out_dir, None)
        mcu = mcu or DEFAULT_MCU
        deadline = time.monotonic() + args.wait_for_dfu
        while True:
            devices = usb.core.find(find_all=True, idVendor=args.vid,
                                    idProduct=args.pid)
            try:
                device = find_dfu(devices, args.port, mcu)
            except DfuNotFound:
                if time.monotonic() >= deadline:
                    if args.if_present:
                        return
                    raise
                time.sleep(0.1)
            else:
                break
        if image_path is None:
            image_path, _ = discover_image(args.out_dir, mcu)
        signature = args.signature or image_path.with_suffix('.sig')
        header, image = read_image(image_path, signature,
                                   args.public_key, mcu)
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
