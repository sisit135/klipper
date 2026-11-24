# Experimental STM32F407 USB RAM boot

The test target is an STM32F407 with an 8 MHz crystal and USB FS on
PA11/PA12. Verify the clock and wiring against your board before
programming it. Use a bench board with motion and heater power off.

Stage 1 resides in the first 16 KiB Flash sector at `0x08000000`. Its
stack and writable data are in CCM. A Raspberry Pi sends the signed
Klipper application to the 128 KiB executable SRAM window starting at
`0x20000000`. The app linker places code, initialized data, BSS, heap,
and stack in that window. After a reset, the Pi must send the image again.

## Build and provision

Use an ARM GNU toolchain with newlib-nano and build the two configurations
in separate output directories. Run the following from the Klipper
checkout in Bash.

```bash
build_dir=$(mktemp -d)
for mode in loader app; do
    config="$build_dir/$mode.config"
    out="$build_dir/$mode/"
    cp "config/usb-ram-boot/stm32f407-$mode.config" "$config"
    make KCONFIG_CONFIG="$config" OUT="$out" olddefconfig
    make -j"$(nproc)" KCONFIG_CONFIG="$config" OUT="$out"
done
```

Back up the board's original Flash contents before provisioning. Use an
SWD programmer to program and verify only `$build_dir/loader/klipper.bin`
at `0x08000000`. The stage-1 binary replaces the boot sector. Keep SWD
access for recovery. The standard Klipper flash targets reject both of
these configurations to prevent accidental use of a Flash workflow.

## Sign, download, and connect

Sign `$build_dir/app/klipper.bin` on a trusted machine with OpenSSL and an
Ed25519 private key. Pass the image, its detached signature, and the
trusted public key to the Pi. Keep the private key on the signing machine.

```bash
openssl pkeyutl -sign -rawin -inkey signing-key.pem \
    -in "$build_dir/app/klipper.bin" -out klipper.sig
```

On the Pi, install PyUSB into a Python 3 environment with access to
libusb, OpenSSL, and a user account authorized to open the project's USB
and serial devices. Use the physical Linux port path from
`/sys/bus/usb/devices`. For example:

```bash
python3 scripts/usb_ram_boot.py klipper.bin --signature klipper.sig \
    --public-key trusted-public.pem --port 1-2.3
```

The helper prints the CDC device path after the same USB port
re-enumerates. Open it with Klipper's existing CDC console using the
Klippy Python environment, for example:

```bash
~/klippy-env/bin/python klippy/console.py /dev/ttyACM0
```

Send `get_uptime` to confirm a runtime command and response. For normal
Klippy operation, use the app's `/dev/serial/by-id/` path in the MCU
configuration. Stop the console before Klippy opens the same device.

The stage-1 DFU and application CDC personalities have distinct
interface descriptors and use the configured Klipper VID/PID. The DFU
loader accepts one versioned image format. Block 0 carries the 48-byte
`KLRAM001` header with the fixed SRAM address, byte size, and SHA-256.
Consecutive 64-byte blocks carry image data, with a short final block
when needed. A zero-length block starts validation. The loader checks
the digest, initial stack pointer and Thumb entry point before handing
over control. A failed or incomplete transfer does not boot the app.

The Pi verifies the signature. Stage 1 checks integrity and bounds, so
the prototype assumes a trusted USB host. An STM32 that must enforce
authenticity independently needs a provisioned MCU-side trust anchor
and signature verification.

## Bench acceptance

1. Cold boot the STM32 and confirm a DFU interface at the selected port.
2. Try a mismatched signature and check that the helper rejects the
   image before USB transfer.
3. From a DFU test client, alter one byte of a valid payload while
   retaining the original header. Check for the DFU verification error
   and confirm no CDC interface appears. Clear the error and retry.
4. Download a valid signed image. Check the DFU-to-CDC transition on the
   same physical port and capture a `get_uptime` response.
5. Interrupt a download, reset the STM32, and confirm a new download
   works. After a successful boot, reset the app and verify it returns
   to DFU and requires another download.
6. Read Flash over SWD before and after the USB tests and compare the
   dumps. Only the initial provisioning should change Flash.

Run the Pi-side tests without hardware with
`python3 -m unittest discover -s test/usb_ram_boot`.
