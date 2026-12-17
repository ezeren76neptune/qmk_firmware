#!/usr/bin/env python3
"""Read or change the keymap on a Razer Orbweaver running QMK, over USB.

Recent firmware does both itself, in a moment (request 0x04, see
keyboards/razer/orbweaver/stock/stock.c): a vendor request on Linux and
macOS, a feature report on Windows.

Otherwise the keymap can still be read through the bootloader. Razer's bootloader has no read command, but it does compare data with flash
(request 0x87, see razer_orbweaver_usb_flash.py). Asking "is the next byte X?"
gives the keymap back one byte at a time. Nothing is erased or written, except
that leaving the bootloader marks the firmware valid again (as --exit does).

The firmware has the keymap at a fixed place at its end, marked "KMAP": always
7 layers, the ones it was built without being all KC_TRNS. Before
that was so, it was between two constant tables: the matrix pins of this
controller board, and QMK's media key table. Every layer is compared once more as a whole
before it is reported.

usage: razer_orbweaver_keymap.py [-o keymap.json] [--wait SECONDS]
       razer_orbweaver_keymap.py --send keymap.json
       razer_orbweaver_keymap.py --bin razer_orbweaver_stock_mine.bin
"""

import argparse
import json
import re
import signal
import struct
import sys
import time
from pathlib import Path

import razer_orbweaver_usb_flash as usbflash
from razer_orbweaver_usb_flash import APP_BASE, APP_END, REPLY_MAX, REQ_FINISH, REQ_VERIFY, FlashError, KeypadError, keypad_request

REPO = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))  # or the packaged app
ROWS, COLS, MAX_LAYERS = 5, 6, 8
SAVED_LAYERS, SAVED_BYTES = 7, 512  # saved_keymap_t in stock.c
LAYER_BYTES = ROWS * COLS * 2
# row and column pins from stock/keyboard.json as ChibiOS numbers them (port << 8 | pad)
PINS = struct.pack("<11I", 12, 13, 14, 16, 11, 0x110, 2, 20, 17, 7, 0x11C)
# keycode -> HID consumer usage table in tmk_core/protocol/report.h: mute, volume, next, previous, ...
KEYMAP_AT, KEYMAP_MARK = APP_END - 424, b"KMAP"  # ld/LPC11U13_razer_bootloader.ld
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
    if flash.same(KEYMAP_AT, KEYMAP_MARK):
        if flash.same(KEYMAP_AT, bytes(b ^ 0xFF for b in KEYMAP_MARK)):
            raise FlashError("the bootloader says every comparison matches; cannot read through it")
        return _trim(_read_until(flash, KEYMAP_AT + len(KEYMAP_MARK), None, log))
    # older firmware: constants are at the end of the firmware, so search down from the top
    for pins in range(APP_END - len(PINS), APP_BASE, -4):
        if flash.same(pins, PINS):
            break
    else:
        raise FlashError("this is not QMK for the stock Orbweaver controller (its pin table is not in flash)")
    if flash.same(pins, bytes(b ^ 0xFF for b in PINS)):
        raise FlashError("the bootloader says every comparison matches; cannot read through it")
    return _read_until(flash, pins + len(PINS), MEDIA, log)


def _read_until(flash, addr, end, log):
    log(f"keymap found at 0x{addr:04X}")
    layers = []
    while addr < APP_END and not (end and flash.same(addr, end)):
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


# --------------------------------------------------------------------------- asking QMK itself

def _keymap_bytes():
    """What request 0x04 has, in as many pieces as the connection needs."""
    out = b""
    while len(out) < SAVED_BYTES:
        piece = keypad_request(0x04, len(out))
        out += piece
        if len(piece) < REPLY_MAX:  # asking past the end gets no reply at all over USB
            break
    return out


def _ask_keypad():
    """The keymap as the keypad has it, or None: not there, older firmware, or no way to ask."""
    try:
        return _keymap_bytes()
    except KeypadError:
        return None


def _unpack(answer):
    """A saved keymap says how many layers it has; the built-in one comes without
    anything else, so its layers end with the last that is not all KC_TRNS."""
    count = len(answer) // LAYER_BYTES
    if len(answer) == SAVED_BYTES:
        count = min(struct.unpack_from("<I", answer, SAVED_LAYERS * LAYER_BYTES)[0], SAVED_LAYERS)
    layers = [struct.unpack_from(f"<{ROWS * COLS}H", answer, i * LAYER_BYTES) for i in range(count)]
    return layers if len(answer) == SAVED_BYTES else _trim(layers)


def _trim(layers):
    """Without the layers at the end that do nothing (all KC_TRNS), keeping one."""
    keys = [r * COLS + c for r, c in _positions()]
    while len(layers) > 1 and all(layers[-1][k] == 1 for k in keys):
        layers = layers[:-1]
    return layers


def keypad_layers():
    """The keymap in use on the keypad, or None if it cannot be asked."""
    asked = _ask_keypad()
    return to_layout(_unpack(asked)) if asked else None


def send_layers(layers):
    """Save a keymap on the keypad. False if that needs a flash: older firmware,
    or no way to ask from here. ValueError if it needs a build."""
    raw = to_matrix(layers)
    if not 1 <= len(raw) <= SAVED_LAYERS:
        raise ValueError(f"a keymap has 1 to {SAVED_LAYERS} layers")
    asked = _ask_keypad()
    if not asked:
        return False
    if _unpack(asked) == raw:
        return True
    blank = (1,) * (ROWS * COLS)  # KC_TRNS
    keys = b"".join(struct.pack(f"<{ROWS * COLS}H", *layer) for layer in raw + [blank] * (SAVED_LAYERS - len(raw)))
    words = struct.unpack(f"<{(SAVED_LAYERS * LAYER_BYTES + 4) // 2}H", keys + struct.pack("<I", len(raw)))
    problem = "it did not keep it"
    for _ in range(3):  # a request can get stuck while the keypad writes to its flash
        try:
            for i in range(0, len(words), 2):
                keypad_request(0x80 + i // 2, words[i] | words[i + 1] << 16)
            keypad_request(0xFF)  # the last word: save it
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:  # it is written after that request has been answered
                time.sleep(0.02)
                if _unpack(_keymap_bytes()) == raw:
                    return True
        except KeypadError as e:
            problem = e.problem
    raise FlashError(f"the keypad did not take the keymap: {problem}")


# --------------------------------------------------------------------------- keycode names

MODS = ["LCTL", "LSFT", "LALT", "LGUI"]
LAYER_OPS = {0x5200: "TO", 0x5220: "MO", 0x5240: "DF", 0x5260: "TG", 0x5280: "OSL", 0x52C0: "TT", 0x52E0: "PDF"}


def keycode_names():
    """value -> shortest name, from quantum/keycodes.h."""
    return _keycodes()[1]


def _keycodes():
    """(name -> value with every alias, value -> shortest name)"""
    values, names = {}, {}
    header = (REPO / "quantum" / "keycodes.h").read_text(encoding="utf-8")
    for name, val in re.findall(r"^\s+(\w+)\s*=\s*(\w+),", header, re.M):
        values[name] = v = int(val, 16) if val.startswith("0x") else values[val]
        if name[0] == "_" or name == "KC_BRK":  # the editor says KC_TRNS and KC_PAUS
            continue
        if v not in names or len(name) < len(names[v]):
            names[v] = name
    return values, names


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


def keycode_value(text, values):
    """The number for a keycode as keymap.json has it. ValueError for the rarer
    ones, which only a build knows."""
    text = text.replace(" ", "")
    if re.fullmatch(r"0x[0-9A-Fa-f]{1,4}", text):
        return int(text, 16)
    if text in values:
        return values[text]
    m = re.fullmatch(r"(\w+)\((.+)\)", text)
    name, args = (m[1], m[2]) if m else ("", "")
    ops = {op: base for base, op in LAYER_OPS.items()}
    if name in ops and args.isdigit() and int(args) < 32:
        return ops[name] | int(args)

    def basic(kc):
        v = keycode_value(kc, values)
        if v > 0xFF:
            raise ValueError(f"{kc} cannot be the tap of {text}")
        return v

    mods = {side + m[1:]: (0x10 if side == "R" else 0) | 1 << i for i, m in enumerate(MODS) for side in "LR"}
    if name in mods:
        v = keycode_value(args, values)
        if v <= 0x1FFF:
            return v | mods[name] << 8
    if name.endswith("_T") and name[:-2] in mods:
        return 0x2000 | mods[name[:-2]] << 8 | basic(args)
    first, _, rest = args.partition(",")
    if name == "LT" and first.isdigit() and int(first) < 16:
        return 0x4000 | int(first) << 8 | basic(rest)
    if name == "MT" and all(f[:4] == "MOD_" and f[4:] in mods for f in first.split("|")):
        mask = 0
        for f in first.split("|"):
            mask |= mods[f[4:]]
        return 0x2000 | mask << 8 | basic(rest)
    raise ValueError(f"{text} is a keycode that only a build understands")


def firmware_with_layers(image, layers):
    """A firmware .bin with this keymap in place of the one it was built with:
    the same bytes a build of it gives, without the compiler. ValueError if the
    keymap needs a build."""
    start = KEYMAP_AT - APP_BASE
    if len(image) != APP_END - APP_BASE or image[start:start + len(KEYMAP_MARK)] != KEYMAP_MARK:
        raise ValueError("that firmware has no keymap at a fixed place to change")
    raw = to_matrix(layers)
    if not 1 <= len(raw) <= SAVED_LAYERS:
        raise ValueError(f"a keymap has 1 to {SAVED_LAYERS} layers")
    keys = b"".join(struct.pack(f"<{ROWS * COLS}H", *layer) for layer in raw)
    end = start + len(KEYMAP_MARK)
    keys += b"\x01\x00" * (SAVED_LAYERS * ROWS * COLS - len(keys) // 2)  # KC_TRNS
    return image[:end] + keys + image[end + SAVED_LAYERS * LAYER_BYTES:]


def read_keypad(log=print, wait=60, stop=lambda: False):
    """The keymap on the keypad: from the running firmware, else through the bootloader."""
    layers = keypad_layers()
    if layers:
        log("read from the running firmware")
        return layers
    dev = usbflash.open_bootloader(wait, log=log, stop=stop)
    log("Razer bootloader found")
    try:
        return to_layout(read_layers(UsbFlash(dev), log))
    finally:
        try:
            dev.ctrl_out(REQ_FINISH, 0)  # back to QMK; the keypad resets mid-request
        except FlashError:
            pass
        dev.close()


def _positions():
    """[row, column] of every key, in LAYOUT order."""
    kb = json.loads((REPO / "keyboards/razer/orbweaver/stock/keyboard.json").read_text(encoding="utf-8"))
    return [k["matrix"] for k in kb["layouts"]["LAYOUT"]["layout"]]


def to_matrix(layers):
    """The opposite of to_layout()."""
    pos, values = _positions(), _keycodes()[0]
    out = []
    for layer in layers:
        raw = [0] * (ROWS * COLS)
        for (r, c), kc in zip(pos, layer):
            raw[r * COLS + c] = keycode_value(kc, values)
        out.append(tuple(raw))
    return out


def to_layout(raw_layers):
    """Matrix order -> the LAYOUT order keymap.json uses, with keycode names."""
    pos = _positions()
    names = keycode_names()
    return [[keycode(layer[r * COLS + c], names) for r, c in pos] for layer in raw_layers]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bin", help="read a firmware .bin file instead of the keypad")
    ap.add_argument("-o", "--out", help="write a QMK keymap.json here")
    ap.add_argument("--send", metavar="JSON", help="save this QMK keymap.json on the keypad")
    ap.add_argument("--wait", type=int, default=60, help="seconds to wait for the bootloader to appear")
    args = ap.parse_args(argv)

    def log(msg):
        print(msg, flush=True)

    # Cancelled from the editor: still leave the bootloader below. It was asked for
    # with a marker in flash, so the keypad would come back to it even after unplugging.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    try:
        if args.send:
            if not send_layers(json.loads(Path(args.send).read_text(encoding="utf-8"))["layers"]):
                raise FlashError("no keypad here that can save a keymap; build and flash the firmware instead")
            log("sent; the keypad uses this keymap now")
            return 0
        if args.bin:
            layers = to_layout(read_layers(FileFlash(Path(args.bin).read_bytes()), log))
        else:
            layers = read_keypad(log, args.wait)
    except (FlashError, OSError, ValueError, KeyError) as e:
        log(f"error: {e}")
        return 1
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
