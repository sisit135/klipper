#ifndef __STM32_USB_RAM_BOOT_H
#define __STM32_USB_RAM_BOOT_H

#include <stdint.h>

#define USB_RAM_APP_BASE 0x20000000u
#define USB_RAM_APP_END  0x20020000u
#define USB_RAM_HEADER_SIZE 48
#define USB_RAM_TRANSFER_SIZE 64

void usb_ram_loader_main(void) __attribute__((noreturn));
void usb_ram_bus_reset(void);
void usb_ram_disconnect(void);
void usb_ram_sha256(const uint8_t *data, uint32_t length, uint8_t digest[32]);

#endif
