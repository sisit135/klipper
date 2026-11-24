// USB DFU 1.1 download-only loader for the STM32F407.

#include <string.h>
#include "autoconf.h"
#include "board/usb_cdc.h"
#include "board/usb_cdc_ep.h"
#include "generic/usbstd.h"
#include "internal.h"
#include "sched.h"
#include "usb_ram_boot.h"

enum {
    DFU_DNLOAD = 1, DFU_GETSTATUS = 3, DFU_CLRSTATUS = 4,
    DFU_GETSTATE = 5, DFU_ABORT = 6,
    DFU_IDLE = 2, DFU_DNLOAD_SYNC = 3, DFU_DNLOAD_IDLE = 5,
    DFU_MANIFEST_SYNC = 6, DFU_MANIFEST_WAIT_RESET = 8, DFU_ERROR = 10,
    DFU_ERR_ADDRESS = 8, DFU_ERR_VERIFY = 7, DFU_ERR_STALLEDPKT = 15,
};

static const struct usb_device_descriptor device = {
    .bLength = sizeof(device), .bDescriptorType = USB_DT_DEVICE,
    .bcdUSB = 0x0200, .bMaxPacketSize0 = USB_CDC_EP0_SIZE,
    .idVendor = CONFIG_USB_VENDOR_ID, .idProduct = CONFIG_USB_DEVICE_ID,
    .bcdDevice = 0x0100, .bNumConfigurations = 1,
};

static const struct {
    struct usb_config_descriptor config;
    struct usb_interface_descriptor iface;
    uint8_t dfu[9];
} __attribute__((packed)) configuration = {
    .config = {
        .bLength = sizeof(configuration.config),
        .bDescriptorType = USB_DT_CONFIG,
        .wTotalLength = sizeof(configuration), .bNumInterfaces = 1,
        .bConfigurationValue = 1, .bmAttributes = 0x80, .bMaxPower = 50,
    },
    .iface = {
        .bLength = sizeof(configuration.iface),
        .bDescriptorType = USB_DT_INTERFACE,
        .bInterfaceClass = 0xfe, .bInterfaceSubClass = 1,
        .bInterfaceProtocol = 2,
    },
    // Download only, manifestation requires detaching, DFU version 1.1.
    .dfu = {9, 0x21, 1, 0, 0, USB_RAM_TRANSFER_SIZE, 0, 0x10, 0x01},
};

static struct {
    uint8_t magic[8];
    uint32_t address, length;
    uint8_t digest[32];
} header;
_Static_assert(sizeof(header) == USB_RAM_HEADER_SIZE, "DFU header layout");

static uint8_t block[USB_RAM_TRANSFER_SIZE], reply[6];
static uint16_t next_block;
static uint32_t written;
static uint8_t state = DFU_IDLE, error, configured;
static volatile uint8_t bus_reset;

enum { EP_IDLE, EP_READ, EP_SEND, EP_STATUS_OUT };
static uint8_t ep_state, ep_offset, ep_length, ep_reply_in, ep_zlp;
static const uint8_t *ep_data;
static uint8_t ep_manifest;

void usb_init(void);
void watchdog_init(void);
void watchdog_reset(void);

// The stage-1 image has no Klipper command scheduler.
void
sched_shutdown(uint_fast8_t reason)
{
    NVIC_SystemReset();
}

// EP0 is polled in thread mode. The USB driver masks notifications until the
// next poll; it still handles bus reset in IRQ context.
void usb_notify_ep0(void) {}
void usb_notify_bulk_in(void) {}
void usb_notify_bulk_out(void) {}

void
usb_ram_bus_reset(void)
{
    bus_reset = 1;
}

static void
reset_download(void)
{
    state = DFU_IDLE;
    error = 0;
    next_block = 0;
    written = 0;
}

static void
dfu_error(uint8_t code)
{
    error = code;
    state = DFU_ERROR;
}

static void
send_reply(const void *data, uint8_t length, uint16_t requested)
{
    ep_manifest = 0;
    ep_length = length < requested ? length : requested;
    ep_data = data;
    ep_offset = 0;
    ep_reply_in = requested != 0;
    ep_zlp = length < requested && !(length % USB_CDC_EP0_SIZE);
    ep_state = EP_SEND;
}

static void
finish_block(void)
{
    if (!next_block) {
        if (ep_length != sizeof(header)) {
            dfu_error(DFU_ERR_ADDRESS);
            return;
        }
        memcpy(&header, block, sizeof(header));
        if (memcmp(header.magic, "KLRAM001", 8)
            || header.address != USB_RAM_APP_BASE
            || header.length < 8
            || header.length > USB_RAM_APP_END - USB_RAM_APP_BASE) {
            dfu_error(DFU_ERR_ADDRESS);
            return;
        }
    } else {
        uint32_t remaining = header.length - written;
        uint32_t expected = remaining < sizeof(block)
            ? remaining : sizeof(block);
        if (ep_length != expected) {
            dfu_error(DFU_ERR_ADDRESS);
            return;
        }
        memcpy((void *)(USB_RAM_APP_BASE + written), block, ep_length);
        written += ep_length;
    }
    next_block++;
    state = DFU_DNLOAD_SYNC;
}

static void
manifest(void)
{
    if (!next_block || written != header.length) {
        dfu_error(DFU_ERR_ADDRESS);
        return;
    }
    const uint32_t *vectors = (const void *)USB_RAM_APP_BASE;
    uint32_t msp = vectors[0], entry = vectors[1] & ~1u;
    if ((msp & 7) || msp != USB_RAM_APP_END || !(vectors[1] & 1)
        || entry < USB_RAM_APP_BASE + 8
        || entry >= USB_RAM_APP_BASE + written) {
        dfu_error(DFU_ERR_ADDRESS);
        return;
    }
    uint8_t digest[32];
    usb_ram_sha256((const void *)USB_RAM_APP_BASE, written, digest);
    if (memcmp(digest, header.digest, sizeof(digest))) {
        dfu_error(DFU_ERR_VERIFY);
        return;
    }
    state = DFU_MANIFEST_SYNC;
}

static void
handle_setup(const struct usb_ctrlrequest *req)
{
    if (req->bRequestType == USB_DIR_IN && !req->wIndex && req->wLength
        && req->bRequest == USB_REQ_GET_DESCRIPTOR) {
        if (req->wValue == USB_DT_DEVICE << 8) {
            send_reply(&device, sizeof(device), req->wLength);
            return;
        }
        if (req->wValue == USB_DT_CONFIG << 8) {
            send_reply(&configuration, sizeof(configuration), req->wLength);
            return;
        }
    }
    if (!req->bRequestType && !req->wIndex && !req->wLength) {
        if (req->bRequest == USB_REQ_SET_ADDRESS && req->wValue < 128) {
            usb_set_address(req->wValue);
            return;
        }
        if (req->bRequest == USB_REQ_SET_CONFIGURATION && req->wValue <= 1) {
            configured = req->wValue;
            reset_download();
            send_reply(NULL, 0, 0);
            return;
        }
    }
    if (req->bRequestType == USB_DIR_IN
        && req->bRequest == USB_REQ_GET_CONFIGURATION
        && !req->wValue && !req->wIndex && req->wLength == 1) {
        reply[0] = configured;
        send_reply(reply, 1, 1);
        return;
    }
    if (!configured || req->wIndex)
        goto stall;
    if (!req->wValue) {
        if (req->bRequestType == 0x81 && req->bRequest == USB_REQ_GET_INTERFACE
            && req->wLength == 1) {
            reply[0] = 0;
            send_reply(reply, 1, 1);
            return;
        }
        if (req->bRequestType == 0x01 && req->bRequest == USB_REQ_SET_INTERFACE
            && !req->wLength) {
            reset_download();
            send_reply(NULL, 0, 0);
            return;
        }
    }
    if (req->bRequestType == 0x21 && req->bRequest == DFU_DNLOAD) {
        if ((state != DFU_IDLE && state != DFU_DNLOAD_IDLE)
            || req->wValue != next_block || req->wLength > sizeof(block)) {
            dfu_error(DFU_ERR_STALLEDPKT);
        } else if (req->wLength) {
            ep_state = EP_READ;
            ep_length = req->wLength;
            ep_offset = 0;
            return;
        } else {
            manifest();
            send_reply(NULL, 0, 0);
            return;
        }
    }
    if (req->bRequestType == 0xa1 && !req->wValue) {
        if (req->bRequest == DFU_GETSTATUS && req->wLength == 6) {
            if (state == DFU_DNLOAD_SYNC)
                state = DFU_DNLOAD_IDLE;
            else if (state == DFU_MANIFEST_SYNC)
                state = DFU_MANIFEST_WAIT_RESET;
            memset(reply, 0, sizeof(reply));
            reply[0] = error;
            reply[4] = state;
            send_reply(reply, sizeof(reply), req->wLength);
            ep_manifest = state == DFU_MANIFEST_WAIT_RESET;
            return;
        }
        if (req->bRequest == DFU_GETSTATE && req->wLength == 1) {
            reply[0] = state;
            send_reply(reply, 1, 1);
            return;
        }
    }
    if (req->bRequestType == 0x21 && !req->wValue && !req->wLength
        && ((req->bRequest == DFU_CLRSTATUS && state == DFU_ERROR)
            || (req->bRequest == DFU_ABORT && (state == DFU_IDLE
                || state == DFU_DNLOAD_IDLE || state == DFU_DNLOAD_SYNC)))) {
        reset_download();
        send_reply(NULL, 0, 0);
        return;
    }
stall:
    usb_stall_ep0();
}

static void __attribute__((noreturn))
start_application(void)
{
    const uint32_t *vectors = (const void *)USB_RAM_APP_BASE;
    uint32_t msp = vectors[0], entry = vectors[1];

    __disable_irq();
    usb_ram_disconnect();
    // Return clocks to a state the application's SystemInit can take over.
    RCC->CR |= RCC_CR_HSION;
    while (!(RCC->CR & RCC_CR_HSIRDY))
        ;
    RCC->CFGR &= ~RCC_CFGR_SW_Msk;
    while (RCC->CFGR & RCC_CFGR_SWS_Msk)
        ;
    RCC->CFGR = 0;
    RCC->CR &= ~RCC_CR_PLLON;
    while (RCC->CR & RCC_CR_PLLRDY)
        ;
    SysTick->CTRL = 0;
    SCB->ICSR = SCB_ICSR_PENDSTCLR_Msk | SCB_ICSR_PENDSVCLR_Msk;
    for (unsigned int i = 0; i < ARRAY_SIZE(NVIC->ICER); i++) {
        NVIC->ICER[i] = 0xffffffff;
        NVIC->ICPR[i] = 0xffffffff;
    }
    watchdog_reset();
    SCB->VTOR = USB_RAM_APP_BASE;
    __DSB();
    __ISB();
    asm volatile("msr msp, %0\n bx %1" : : "r"(msp), "r"(entry) : "memory");
    __builtin_unreachable();
}

static void
poll_ep0(void)
{
    uint8_t size = ep_length - ep_offset;
    if (size > USB_CDC_EP0_SIZE)
        size = USB_CDC_EP0_SIZE;
    if (ep_state == EP_READ) {
        int ret = usb_read_ep0(block + ep_offset, USB_CDC_EP0_SIZE);
        if (ret == size) {
            ep_offset += size;
            if (ep_offset == ep_length) {
                finish_block();
                send_reply(NULL, 0, 0);
            }
        } else if (ret != -1) {
            ep_state = EP_IDLE;
            dfu_error(DFU_ERR_STALLEDPKT);
        }
    } else if (ep_state == EP_SEND) {
        const void *data = size ? ep_data + ep_offset : NULL;
        int ret = usb_send_ep0(data, size);
        if (ret == size) {
            ep_offset += size;
            if (ep_offset == ep_length) {
                if (size && ep_zlp)
                    ep_zlp = 0;
                else
                    ep_state = ep_reply_in ? EP_STATUS_OUT : EP_IDLE;
            }
        } else if (ret == -2) {
            ep_state = EP_IDLE;
        }
    } else if (ep_state == EP_STATUS_OUT) {
        uint8_t dummy;
        int ret = usb_read_ep0(&dummy, 1);
        if (ret == 0 && ep_manifest && !bus_reset)
            start_application();
        if (ret != -1)
            ep_state = EP_IDLE;
    } else {
        struct usb_ctrlrequest req;
        if (usb_read_ep0_setup(&req, sizeof(req)) == sizeof(req))
            handle_setup(&req);
    }
}

void
usb_ram_loader_main(void)
{
    watchdog_init();
    usb_init();
    for (;;) {
        watchdog_reset();
        if (bus_reset) {
            bus_reset = 0;
            configured = 0;
            ep_state = EP_IDLE;
            reset_download();
        }
        poll_ep0();
    }
}
