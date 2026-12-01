# Experimental STM32 USB RAM boot

The initial targets are STM32F407 and STM32H743 with USB FS on PA11/PA12.
The supplied configurations use an 8 MHz crystal. Verify the clock and
wiring against your board before programming it. Use a bench board with
motion and heater power off.

| Target | Stage-1 data and stack | Application memory | First Flash sector |
| --- | --- | --- | --- |
| STM32F407 | 64 KiB CCM at `0x10000000` | 128 KiB SRAM at `0x20000000` | 16 KiB |
| STM32H743 | 128 KiB DTCM at `0x20000000` | 512 KiB AXI SRAM at `0x24000000` | 128 KiB |

Stage 1 starts in Flash at `0x08000000`. The Raspberry Pi sends the
signed Klipper application to the selected MCU's SRAM window. The app
linker places code, initialized data, BSS, heap, and stack in that window.
On the H743, stage 1 initializes AXI SRAM before accepting the download,
then cleans and disables the Cortex-M7 caches before transferring
control. After a reset, the Pi must send the image again.

## Build and provision

Use an ARM GNU toolchain with newlib-nano and build the two configurations
in separate output directories. Run the following from the Klipper
checkout in Bash.

```bash
mcu=stm32f407 # or stm32h743
build_dir=$(mktemp -d)
for mode in loader app; do
    config="$build_dir/$mode.config"
    out="$build_dir/$mode/"
    cp "config/usb-ram-boot/$mcu-$mode.config" "$config"
    make KCONFIG_CONFIG="$config" OUT="$out" olddefconfig
    make -j"$(nproc)" KCONFIG_CONFIG="$config" OUT="$out"
done
```

In `make menuconfig`, select the MCU and USB on PA11/PA12.
Under **Bootloader offset**, choose **USB RAM boot stage-1 loader** or
**USB RAM boot application** for the corresponding build. For an
application build, enable **Enable extra low-level configuration
options** and select **Dynamic loading over USB**. This names the binary
`app_fw_image_<mcu>.bin`. The supplied application configs enable it.
Use separate output directories when switching build modes.

Back up the board's original Flash contents before provisioning. Put the
board in STM32 ROM DFU mode using its BOOT0 and reset procedure. From the
dynamic application configuration, run:

```bash
make KCONFIG_CONFIG="$build_dir/app.config" OUT="$build_dir/app/" \
    flash FLASH_DEVICE=0483:df11
```

With the standard `.config` and `out/` paths, use
`make flash FLASH_DEVICE=0483:df11`. This derives the stage-1 configuration
from the app, builds it under `out/usb-ram-loader/`, and programs only
that binary at `0x08000000`. The stage-1 configuration also supports
`make flash FLASH_DEVICE=0483:df11` directly.

The stage-1 binary replaces the boot sector. For SWD provisioning or
recovery, program and verify only the loader's `klipper.bin` at
`0x08000000`. Load the SRAM application using the Pi utility below.

## Sign, download, and connect

Sign the app binary on a trusted machine with OpenSSL and an Ed25519
private key. Copy the binary and its detached signature to the Pi and keep
the private key on the signing machine.

```bash
image="$build_dir/app/app_fw_image_$mcu.bin"
openssl pkeyutl -sign -rawin -inkey signing-key.pem \
    -in "$image" -out "${image%.bin}.sig"
```

On the Pi, install PyUSB into a Python 3 environment with access to
libusb, OpenSSL, and a user account authorized to open the project's USB
and serial devices. Use the physical Linux port path from
`/sys/bus/usb/devices`. Put the binary and signature in the Klipper
checkout's `out/` directory, or specify another directory with `--out-dir`.

```bash
python3 scripts/usb_ram_boot.py --public-key trusted-public.pem --port 1-2.3
```

The helper discovers a single `app_fw_image_<mcu>.bin` or
`app_fw_image_<mcu>_<suffix>.bin` and uses its matching `.sig` file.
Use `--mcu` if the directory contains images for both MCUs. For multiple
images of one MCU, pass the intended image as a positional argument.
Explicit paths use STM32F407 by default, so pass `--mcu stm32h743` for
an explicit H743 image. Use `--signature` to supply a different detached
signature. The helper checks the signature, image layout, and DFU device
before download. It prints the CDC device path after the same USB port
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
`KLRAM001` header with the target SRAM address, byte size, and SHA-256.
Consecutive 64-byte blocks carry image data, with a short final block
when needed. A zero-length block starts validation. The loader checks
the digest, initial stack pointer and Thumb entry point before handing
over control. A failed or incomplete transfer does not boot the app.

The Pi verifies the signature. Stage 1 checks integrity and bounds, so
the prototype assumes a trusted USB host. An STM32 that must enforce
authenticity independently needs a provisioned MCU-side trust anchor
and signature verification.

## Load automatically at Klippy startup

Install PyUSB in the Klippy Python 3 environment, and give the Klippy
service account access to libusb, OpenSSL, the DFU and CDC devices, and
the signed image and trusted public key. Set the physical USB port and
MCU type in the MCU configuration. Use the serial path of that MCU's
CDC application, as in this example:

```ini
[mcu]
serial: /dev/serial/by-id/usb-Klipper_stm32h743xx_EXAMPLE-if00
usb_ram_boot_port: 1-2.3
usb_ram_boot_mcu: stm32h743
usb_ram_boot_public_key: /home/pi/klipper-keys/trusted-public.pem
```

Klippy probes for the stage-1 DFU interface on the configured port before
opening the serial connection. If it matches, Klippy verifies the signed
image from `out/`, downloads it to SRAM, and waits for the configured
serial path to resolve to the new CDC device. If no matching DFU loader
appears, Klippy attempts the normal serial connection and checks for DFU
again before each serial retry. A matching loader with an invalid or
missing image produces a startup error. Use
`usb_ram_boot_out_dir`, `usb_ram_boot_vid`, and `usb_ram_boot_pid` for
nondefault paths or USB IDs.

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
