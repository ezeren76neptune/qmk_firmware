#!/usr/bin/env python3
"""Read the keymap that is on a Razer Orbweaver running QMK, over USB.

Razer's bootloader has no read command, but it does compare data with flash
(request 0x87, see razer_orbweaver_usb_flash.py). Asking "is the next byte X?"
gives the keymap back one byte at a time. Nothing is erased or written, except
that leaving the bootloader marks the firmware valid again (as --exit does).

In the firmware the keymap sits between two constant tables: the matrix pins
of this controller board, and QMK's media key table. They tell where it starts
and how many layers it has. Every layer is compared once more as a whole
before it is reported.

usage: razer_orbweaver_read_keymap.py [-o keymap.json] [--wait SECONDS]
       razer_orbweaver_read_keymap.py --bin razer_orbweaver_stock_mine.bin
"""

import argparse
import json
import re
import signal
import struct
import sys
from pathlib import Path

import razer_orbweaver_usb_flash as usbflash
from razer_orbweaver_usb_flash import APP_BASE, APP_END, REQ_FINISH, REQ_VERIFY, FlashError

REPO = Path(__file__).resolve().parents[1]
ROWS, COLS, MAX_LAYERS = 5, 6, 8
LAYER_BYTES = ROWS * COLS * 2
# row and column pins from stock/keyboard.json as ChibiOS numbers them (port << 8 | pad)
PINS = struct.pack("<11I", 12, 13, 14, 16, 11, 0x110, 2, 20, 17, 7, 0x11C)
# keycode -> HID consumer usage table in tmk_core/protocol/report.h: mute, volume, next, previous, ...
MEDIA = struct.pack("<8H", 0xE2, 0xE9, 0xEA, 0xB5, 0xB6, 0xB7, 0xCD, 0x183)


# --------------------------------------------------------------------------- reading flash by comparing

class FileFlash:
    """A firmware .bin, answering the way the bootloader does."""

    def __init__(self, data):
        self.data = data

    def same(self, addr, data):
        return self.data[addr - APP_BASE:addr - APP_BASE + len(data)] == data


class UsbFlash:
    def __init__(self, dev):
        self.dev = dev

    def same(self, addr, data):
        self.dev.ctrl_out(REQ_VERIFY, addr, data)
        return usbflash.status(self.dev) == 1


def read_word(flash, addr):
    """4 bytes at a word-aligned address. Only aligned addresses are used: the
    Cortex-M0 faults on unaligned word access."""
    known = b""
    while len(known) < 4:
        for guess in range(256):
            if flash.same(addr, known + bytes([guess])):
                known += bytes([guess])
                break
        else:
            raise FlashError(f"no byte value matches at 0x{addr + len(known):04X}")
    return known


def read_layers(flash, log=print):
    """Raw keycodes per layer, in matrix order."""
    # constants are at the end of the firmware, so search down from the top
    for pins in range(APP_END - len(PINS), APP_BASE, -4):
        if flash.same(pins, PINS):
            break
    else:
        raise FlashError("this is not QMK for the stock Orbweaver controller (its pin table is not in flash)")
    if flash.same(pins, bytes(b ^ 0xFF for b in PINS)):
        raise FlashError("the bootloader says every comparison matches; cannot read through it")
    addr = pins + len(PINS)
    log(f"keymap found at 0x{addr:04X}")
    layers = []
    while not flash.same(addr, MEDIA):
        if len(layers) == MAX_LAYERS:
            raise FlashError(f"no end of the keymap after {MAX_LAYERS} layers; was it built from this repository?")
        raw = b"".join(read_word(flash, a) for a in range(addr, addr + LAYER_BYTES, 4))
        if not flash.same(addr, raw):
            raise FlashError(f"layer {len(layers)} did not compare equal after reading it")
        layers.append(struct.unpack(f"<{ROWS * COLS}H", raw))
        addr += LAYER_BYTES
        log(f"read layer {len(layers) - 1}")
    if not layers:
        raise FlashError("the firmware has no layers")
    return layers


# --------------------------------------------------------------------------- keycode names

MODS = ["LCTL", "LSFT", "LALT", "LGUI"]
LAYER_OPS = {0x5200: "TO", 0x5220: "MO", 0x5240: "DF", 0x5260: "TG", 0x5280: "OSL", 0x52C0: "TT", 0x52E0: "PDF"}


def keycode_names():
    """value -> shortest name, from quantum/keycodes.h."""
    values, names = {}, {}
    header = (REPO / "quantum" / "keycodes.h").read_text(encoding="utf-8")
    for name, val in re.findall(r"^\s+(\w+)\s*=\s*(\w+),", header, re.M):
        values[name] = v = int(val, 16) if val.startswith("0x") else values[val]
        if name[0] == "_" or name == "KC_BRK":  # the editor says KC_TRNS and KC_PAUS
            continue
        if v not in names or len(name) < len(names[v]):
            names[v] = name
    return names


def keycode(v, names):
    basic = names.get(v & 0xFF, f"0x{v & 0xFF:02X}")
    mods = [("R" if v & 0x1000 else "L") + m[1:] for i, m in enumerate(MODS) if v & (0x100 << i)]
    if 0x0100 <= v <= 0x1FFF and mods:
        for m in reversed(mods):
            basic = f"{m}({basic})"
        return basic
    if 0x2000 <= v <= 0x3FFF and mods:
        return f"{mods[0]}_T({basic})" if len(mods) == 1 else f"MT({'|'.join('MOD_' + m for m in mods)},{basic})"
    if 0x4000 <= v <= 0x4FFF:
        return f"LT({v >> 8 & 0xF},{basic})"
    if v & ~0x1F in LAYER_OPS:
        return f"{LAYER_OPS[v & ~0x1F]}({v & 0x1F})"
    return names.get(v, f"0x{v:04X}")  # keymap.json takes plain numbers too


def to_layout(raw_layers):
    """Matrix order -> the LAYOUT order keymap.json uses, with keycode names."""
    kb = json.loads((REPO / "keyboards/razer/orbweaver/stock/keyboard.json").read_text(encoding="utf-8"))
    pos = [k["matrix"] for k in kb["layouts"]["LAYOUT"]["layout"]]
    names = keycode_names()
    return [[keycode(layer[r * COLS + c], names) for r, c in pos] for layer in raw_layers]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bin", help="read a firmware .bin file instead of the keypad")
    ap.add_argument("-o", "--out", help="write a QMK keymap.json here")
    ap.add_argument("--wait", type=int, default=60, help="seconds to wait for the bootloader to appear")
    args = ap.parse_args(argv)

    def log(msg):
        print(msg, flush=True)

    # Cancelled from the editor: still leave the bootloader below. It was asked for
    # with a marker in flash, so the keypad would come back to it even after unplugging.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    try:
        if args.bin:
            layers = read_layers(FileFlash(Path(args.bin).read_bytes()), log)
        else:
            dev = usbflash.open_bootloader(args.wait)
            log("Razer bootloader found")
            try:
                layers = read_layers(UsbFlash(dev), log)
            finally:
                try:
                    dev.ctrl_out(REQ_FINISH, 0)  # back to QMK; the keypad resets mid-request
                except FlashError:
                    pass
                dev.close()
    except (FlashError, OSError) as e:
        log(f"error: {e}")
        return 1
    layers = to_layout(layers)
    if args.out:
        km = {"version": 1, "notes": "Read from the keypad", "keyboard": "razer/orbweaver/stock", "keymap": "mine",
              "layout": "LAYOUT", "layers": layers}
        Path(args.out).write_text(json.dumps(km, indent=4) + "\n", encoding="utf-8")
        log(f"wrote {args.out}")
    else:
        for i, l in enumerate(layers):
            log(f"layer {i}")
            for r in (l[0:5], l[5:10], l[10:15], l[15:20], l[20:26]):
                log("  " + "".join(f"{k:<14}" for k in r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
