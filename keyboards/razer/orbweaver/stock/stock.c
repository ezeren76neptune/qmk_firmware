// Copyright 2026 QMK
// SPDX-License-Identifier: GPL-2.0-or-later

#include <hal.h>
#include "quantum.h"
#include "keymap_introspection.h"
#include "bootloader.h"
#include "lpc11u_iap.h"
#include "eeprom_driver.h"
#include "nvm_eeprom_eeconfig_internal.h"
#include "usb_descriptor.h"

#ifdef BACKLIGHT_ENABLE
extern backlight_config_t backlight_config; /* quantum/backlight/backlight.c */

/*
 * Breathing for the software backlight driver, which has none of its own
 * (QMK only breathes with hardware PWM, and the LPC11U port has no PWM
 * driver): BL_BRTG steps the brightness through every level and back.
 */
#    ifndef ORBWEAVER_BREATH_STEP_MS
#        define ORBWEAVER_BREATH_STEP_MS 190 /* 2 * BACKLIGHT_LEVELS steps per breath */
#    endif
static uint8_t  breath_step;
static uint16_t breath_timer;

bool process_record_kb(uint16_t keycode, keyrecord_t *record) {
    if (keycode == BL_BRTG) {
        if (record->event.pressed) {
            backlight_config.breathing = !backlight_config.breathing;
            eeconfig_update_backlight(&backlight_config);
            if (!backlight_config.breathing) {
                backlight_set(is_backlight_enabled() ? get_backlight_level() : 0);
            }
        }
        return false;
    }
    return process_record_user(keycode, record);
}

static void breathing_task(void) {
    if (backlight_config.breathing && is_backlight_enabled() && timer_elapsed(breath_timer) >= ORBWEAVER_BREATH_STEP_MS) {
        breath_timer = timer_read();
        breath_step  = (breath_step + 1) % (2 * BACKLIGHT_LEVELS);
        backlight_set(breath_step <= BACKLIGHT_LEVELS ? breath_step : 2 * BACKLIGHT_LEVELS - breath_step);
    }
}
#endif

/* QMK's default is wait_us(30), which on this chip sleeps for at least one tick
 * of the system timer: a whole millisecond per row (chconf.h). Wait 30 us with
 * a loop of 5 cycles instead. */
void matrix_output_unselect_delay(uint8_t line, bool key_pressed) {
    for (uint32_t i = CPU_CLOCK / 1000000 * 30 / 5; i; i--) {
        __asm__ volatile("nop");
    }
}

/*
 * QMK runs at 0x1000 behind Razer's own USB bootloader (1532:110D, the one
 * Synapse used for firmware updates); util/razer_orbweaver_usb_flash.py
 * writes a new QMK through it.
 *
 * The bootloader stays in update mode at reset when the word at 0x5FFC holds
 * 0x12345678 ("update in progress"), and its finish command programs
 * 0x12305670 ("application valid") over it. Flash bits only go from 1 to 0,
 * and 0x12345678 & 0x12305670 == 0x12305670, so that always works, and an
 * interrupted update comes back to the bootloader by itself.
 *
 * Razer's own firmware asked for the bootloader with a RAM word instead
 * (0xAAAAAAAA at 0x10000FF8 + software reset). Nothing clears that word, so
 * after an update the bootloader restarts into itself until the keypad is
 * unplugged; it is only the fallback here.
 */
#define RAZER_MARKER_ADDR 0x5FFCU
#define RAZER_MARKER_PAGE 0x5F00U
#define RAZER_MARKER_UPDATE_PENDING 0x12345678U
#define RAZER_MARKER_UPDATE_DONE 0x12305670U
#define RAZER_REQUEST_ADDR 0x10000FF8U
#define RAZER_REQUEST_MAGIC 0xAAAAAAAAU

#define FLASH_SECTOR 5U /* 0x5000-0x5FFF: the marker and the saved keymaps */

static bool iap(uint32_t c0, uint32_t c1, uint32_t c2, uint32_t c3, uint32_t c4) {
    uint32_t cmd[5] = {c0, c1, c2, c3, c4};
    uint32_t res[5] = {0};
    lpc_iap_call(cmd, res);
    return res[0] == LPC_IAP_STATUS_CMD_SUCCESS;
}

/* Both with interrupts off: code cannot run from flash meanwhile. */
static bool flash_erase(void) {
    return iap(LPC_IAP_CMD_PREPARE_SECTORS, FLASH_SECTOR, FLASH_SECTOR, 0, 0) && iap(LPC_IAP_CMD_ERASE_SECTORS, FLASH_SECTOR, FLASH_SECTOR, LPC_SYS_FREQUENCY / 1000U, 0);
}

static bool flash_write(uint32_t address, const void *ram, uint32_t size) {
    return iap(LPC_IAP_CMD_PREPARE_SECTORS, FLASH_SECTOR, FLASH_SECTOR, 0, 0) && iap(LPC_IAP_CMD_COPY_RAM_TO_FLASH, address, (uint32_t)ram, size, LPC_SYS_FREQUENCY / 1000U);
}

/*
 * Keymaps saved from the computer, without a build. This chip can only erase
 * all of sector 5 at once, so a save goes to the next of seven slots in it,
 * and the sector is erased when they are full. The last slot that checks out
 * is in use; without one it is the keymap this firmware was built with.
 *
 * The erase takes the bootloader's marker with it. A blank one starts QMK just
 * the same (tried on a keypad), so losing power here costs a keymap at most.
 * Flashing writes the "done" marker, and that makes the saved keymaps void:
 * the one in the new firmware counts then.
 *
 * Each slot also holds what QMK keeps in EEPROM, which this chip lacks, such as
 * the backlight level. That makes this the EEPROM driver as well.
 */
#define SAVED_LAYERS 7
#define SAVED_SLOTS 7
#define SAVED_SUM 0x50414D4BU

typedef struct {
    uint16_t keys[SAVED_LAYERS][MATRIX_ROWS][MATRIX_COLS];
    uint32_t layers; /* for the computer: how many of them it wrote */
    uint32_t settings[EEPROM_SIZE / 4];
    uint32_t unused[(84 - EEPROM_SIZE) / 4];
    uint32_t check; /* makes the words add up to SAVED_SUM */
} saved_keymap_t;
_Static_assert(sizeof(saved_keymap_t) == 512, "a saved keymap is two flash pages");

#define SAVED_SLOT ((const saved_keymap_t *)0x5000)

extern const uint16_t keymaps[][MATRIX_ROWS][MATRIX_COLS];

static const saved_keymap_t *saved;
static uint8_t               free_slot;
static saved_keymap_t        record; /* being received or written */
static volatile bool         record_received;
static uint32_t              settings[EEPROM_SIZE / 4];
static bool                  settings_changed;

static uint32_t add_up(const saved_keymap_t *keymap) {
    const uint32_t *word = (const uint32_t *)keymap;
    uint32_t        sum  = 0;
    for (uint8_t i = 0; i < sizeof(*keymap) / 4; i++) {
        sum += word[i];
    }
    return sum;
}

static void find_saved_keymap(void) {
    saved     = NULL;
    free_slot = SAVED_SLOTS;
    if (*(volatile uint32_t *)RAZER_MARKER_ADDR == RAZER_MARKER_UPDATE_DONE) {
        return; /* flashed since */
    }
    while (free_slot && *(volatile uint32_t *)&SAVED_SLOT[free_slot - 1] == 0xFFFFFFFFU) {
        free_slot--;
    }
    for (uint8_t i = free_slot; i && !saved; i--) {
        if (add_up(&SAVED_SLOT[i - 1]) == SAVED_SUM) {
            saved = &SAVED_SLOT[i - 1];
        }
    }
}

static void save_record(void) {
    memcpy(record.settings, settings, sizeof(settings));
    record.check = 0;
    record.check = SAVED_SUM - add_up(&record);
    __disable_irq();
    if (free_slot == SAVED_SLOTS) {
        flash_erase();
        free_slot = 0;
    }
    flash_write((uint32_t)&SAVED_SLOT[free_slot], &record, sizeof(record));
    __enable_irq();
    find_saved_keymap();
    settings_changed = false;
}

/*
 * The built-in keymap always has 7 layers: the linker script fills the ones the
 * keymap leaves out with KC_TRNS. So a keymap written into a built firmware
 * (razer_orbweaver_keymap.py) is the same as one it was built with, byte for byte.
 */
uint8_t keymap_layer_count(void) {
    return SAVED_LAYERS;
}

uint16_t keycode_at_keymap_location(uint8_t layer, uint8_t row, uint8_t column) {
    if (layer >= SAVED_LAYERS) {
        return KC_TRNS;
    }
    return (saved ? saved->keys : keymaps)[layer][row][column];
}

void eeprom_driver_init(void) {
    find_saved_keymap();
    if (saved) {
        memcpy(settings, saved->settings, sizeof(settings));
    }
}

void eeprom_driver_format(bool erase) {}

void eeprom_driver_erase(void) {}

_Static_assert(EEPROM_SIZE >= EECONFIG_SIZE && EEPROM_SIZE % 4 == 0, "EEPROM_SIZE in config.h");

void eeprom_read_block(void *buf, const void *addr, size_t len) {
    memcpy(buf, (uint8_t *)settings + (uintptr_t)addr, len);
}

void eeprom_write_block(const void *buf, void *addr, size_t len) {
    memcpy((uint8_t *)settings + (uintptr_t)addr, buf, len);
    settings_changed = true;
}

static void save_settings(void) {
    if (saved) {
        record = *saved;
    } else {
        memset(&record, 0xFF, sizeof(record));
        record.layers = SAVED_LAYERS;
        memcpy(record.keys, keymaps, sizeof(record.keys));
    }
    save_record();
}

static void saved_keymap_task(void) {
    static bool started;
    if (!started) {
        started          = true;
        settings_changed = false; /* QMK has only filled in its defaults */
    }
    if (USBD1.ep0state != USB_EP0_STP_WAITING) {
        return; /* a request that is cut in two by the interrupts being off gets stuck */
    }
    if (record_received) {
        record_received = false;
        save_record();
        clear_keyboard(); /* a held key may mean something else by the time it comes up */
    }
    /* Only when nobody is typing: an erase stops everything for 0.1 s. */
    if (settings_changed && last_input_activity_elapsed() > 10000) {
        save_settings();
    }
}

/*
 * Live state and host keys, for the keymap editor and the application maps
 * (util/linux). These are vendor requests; on Windows, which passes none on,
 * the same go through a feature report (usb_request_kb() below).
 *
 * Vendor request 0x01 (device to host) returns the active layers
 * as a bit mask, then one byte per matrix row with the keys held down. Request
 * 0x02 returns the same and takes a mask in wValue and wIndex, one bit per
 * key (row * MATRIX_COLS + col): those keys are left to the host and do
 * nothing here. The mask lapses when the host has not asked for a while, so
 * the keypad's own keymap is back as soon as the software is gone. Request
 * 0x03 starts the bootloader, as QK_BOOT does; it has to carry the bootloader's
 * USB ids, so that nothing sets it off by accident. Request 0x04 reads the
 * keymap in use: a saved_keymap_t, or just the layers when it is the built-in
 * one. To save a keymap, request 0x80 + n puts wValue and wIndex in word n of a
 * saved_keymap_t, and the last of its 128 words saves it. (Not in one piece:
 * the USB driver now and then loses a packet of a longer transfer to the
 * keypad.)
 *
 * This costs no endpoint, which raw HID would, and this chip does not have the
 * RAM for that.
 */
#define ORBWEAVER_REQ_LIVE_STATE 0x01
#define ORBWEAVER_REQ_HOST_KEYS 0x02
#define ORBWEAVER_REQ_BOOTLOADER 0x03
#define ORBWEAVER_REQ_KEYMAP 0x04
#define ORBWEAVER_REQ_PUT_WORD 0x80
#define ORBWEAVER_HOST_CHECK_MS 250 /* the mask lapses after one to two of these */

static volatile uint32_t host_keys;
static volatile bool     host_asked;
static volatile bool     host_wants_bootloader;

/* Answers request with its argument: *reply is what goes back. False for one there is no such. */
static bool keypad_request(uint8_t request, uint32_t value, const uint8_t **reply, uint16_t *size) {
    static uint8_t live[1 + MATRIX_ROWS];
    if (request >= ORBWEAVER_REQ_PUT_WORD) {
        ((uint32_t *)&record)[request - ORBWEAVER_REQ_PUT_WORD] = value;
        if (request == 0xFF) {
            record_received = true;
        }
    } else if (request > ORBWEAVER_REQ_KEYMAP) {
        return false;
    }
    if (request == ORBWEAVER_REQ_KEYMAP) { /* from byte value on */
        *reply = saved ? (const uint8_t *)saved : (const uint8_t *)keymaps;
        *size  = saved ? sizeof(*saved) : sizeof(record.keys);
        *reply += value;
        *size = value < *size ? *size - value : 0;
        return true;
    }
    if (request == ORBWEAVER_REQ_HOST_KEYS) {
        host_keys  = value;
        host_asked = true;
    }
    if (request == ORBWEAVER_REQ_BOOTLOADER) {
        if (value != 0x110D1532) {
            return false;
        }
        host_wants_bootloader = true; /* not from here: it writes to flash */
    }
    live[0] = layer_state | default_layer_state;
    for (uint8_t i = 0; i < MATRIX_ROWS; i++) {
        live[1 + i] = matrix_get_row(i);
    }
    *reply = live;
    *size  = sizeof(live);
    return true;
}

/* The same through a feature report: a SET with the request and its argument,
 * then a GET for the reply: its length, then as much of it as fits. */
static uint8_t        feature[1 + KEYBOARD_FEATURE_REPORT_SIZE];
static const uint8_t *feature_reply;
static uint16_t       feature_size;

static void feature_set(USBDriver *usbp) {
    uint32_t value;
    memcpy(&value, &feature[2], 4);
    if (!keypad_request(feature[1], value, &feature_reply, &feature_size)) {
        feature_size = 0;
    }
}

bool usb_request_kb(USBDriver *usbp) {
    const uint8_t  *setup = usbp->setup;
    const uint16_t *arg   = (const uint16_t *)&setup[2];
    if (setup[0] == (USB_RTYPE_DIR_DEV2HOST | USB_RTYPE_TYPE_VENDOR | USB_RTYPE_RECIPIENT_DEVICE)) {
        const uint8_t *reply;
        uint16_t       size;
        if (!keypad_request(setup[1], arg[0] | (uint32_t)arg[1] << 16, &reply, &size)) {
            return false;
        }
        usbSetupTransfer(usbp, (uint8_t *)reply, size, NULL);
        return true;
    }
    if ((setup[0] & 0x7F) != (USB_RTYPE_TYPE_CLASS | USB_RTYPE_RECIPIENT_INTERFACE) || arg[0] != (0x0300 | KEYBOARD_FEATURE_REPORT_ID)) {
        return false;
    }
    if (setup[1] == HID_REQ_SetReport) {
        usbSetupTransfer(usbp, feature, sizeof(feature), feature_set);
        return true;
    }
    if (setup[1] != HID_REQ_GetReport) {
        return false;
    }
    feature[0] = KEYBOARD_FEATURE_REPORT_ID;
    feature[1] = MIN(feature_size, KEYBOARD_FEATURE_REPORT_SIZE - 1);
    memcpy(&feature[2], feature_reply, feature[1]);
    usbSetupTransfer(usbp, feature, sizeof(feature), NULL);
    return true;
}

/* Only presses are dropped: a key that went down before the host took it over still has to come up. */
bool pre_process_record_kb(uint16_t keycode, keyrecord_t *record) {
    if (record->event.pressed && (host_keys >> (record->event.key.row * MATRIX_COLS + record->event.key.col) & 1)) {
        return false;
    }
    return pre_process_record_user(keycode, record);
}

static void host_keys_task(void) {
    static uint16_t timer;
    if (timer_elapsed(timer) >= ORBWEAVER_HOST_CHECK_MS) {
        timer = timer_read();
        if (!host_asked) {
            host_keys = 0;
        }
        host_asked = false;
    }
}

void housekeeping_task_kb(void) {
#ifdef BACKLIGHT_ENABLE
    breathing_task();
#endif
    host_keys_task();
    saved_keymap_task();
    if (host_wants_bootloader) {
        reset_keyboard();
    }
    housekeeping_task_user();
}

static bool razer_mark_update_pending(void) {
    uint32_t *page = (uint32_t *)&record; /* IAP copies from RAM; nothing needs the record any more */
    if (*(volatile uint32_t *)RAZER_MARKER_ADDR == RAZER_MARKER_UPDATE_PENDING) {
        return true;
    }
    memset(page, 0xFF, 256U);
    page[63] = RAZER_MARKER_UPDATE_PENDING;
    return flash_erase() && flash_write(RAZER_MARKER_PAGE, page, 256U) && *(volatile uint32_t *)RAZER_MARKER_ADDR == RAZER_MARKER_UPDATE_PENDING;
}

void bootloader_jump(void) {
    __disable_irq();
    if (!razer_mark_update_pending()) {
        *(volatile uint32_t *)RAZER_REQUEST_ADDR = RAZER_REQUEST_MAGIC;
    }
    NVIC_SystemReset();
}

void mcu_reset(void) {
    if (settings_changed) { /* EE_CLR resets right after marking the settings as invalid */
        save_settings();
    }
    NVIC_SystemReset();
}
