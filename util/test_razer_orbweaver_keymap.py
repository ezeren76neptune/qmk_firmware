"""python3 util/test_razer_orbweaver_keymap.py"""

import struct

import razer_orbweaver_editor as editor
import razer_orbweaver_keymap as reader


def image(layers):
    """A stand-in for a firmware .bin: code, then the keymap between its two neighbours."""
    words = b"".join(struct.pack("<30H", *layer) for layer in layers)
    return b"\x5A" * 0x300 + reader.PINS + words + reader.MEDIA + bytes(64)


raw = [tuple(range(0x04, 0x22)), (0x0001,) * 30, (0x5201, 0x7C00, 0x4335, 0x2129, 0x0106) + (0xFFFF,) * 25]
assert reader.read_layers(reader.FileFlash(image(raw)), log=lambda m: None) == raw

for data in (b"\xFF" * 0x1000, image(raw)[:-80]):  # not this firmware; no end of the keymap
    try:
        reader.read_layers(reader.FileFlash(data), log=lambda m: None)
        raise SystemExit("should have failed")
    except reader.FlashError:
        pass

# the same layers at the fixed place, the layers after them all KC_TRNS
keymap = reader.KEYMAP_MARK + b"".join(struct.pack("<30H", *layer) for layer in raw) + b"\x01\x00" * (210 - 30 * len(raw))
fixed = b"\x5A" * (reader.KEYMAP_AT - reader.APP_BASE) + keymap
assert len(fixed) == 0x4000 and reader.read_layers(reader.FileFlash(fixed), log=lambda m: None) == raw
full = fixed[:-420] + b"\x04\x00" * 210
assert len(reader.read_layers(reader.FileFlash(full), log=lambda m: None)) == 7

# a keymap written into a firmware in place of the built-in one
patched = reader.firmware_with_layers(fixed, editor.DEFAULT_LAYERS)
assert len(patched) == len(fixed) and patched[:reader.KEYMAP_AT - reader.APP_BASE + 4] == fixed[:reader.KEYMAP_AT - reader.APP_BASE + 4]
assert reader.to_layout(reader.read_layers(reader.FileFlash(patched), log=lambda m: None)) == editor.DEFAULT_LAYERS
try:
    reader.firmware_with_layers(b"\xFF" * 0x4000, editor.DEFAULT_LAYERS)
    raise SystemExit("a firmware without the fixed keymap place should be refused")
except ValueError:
    pass

# what the keypad answers: a saved keymap (512 bytes, with its number of layers) or the built-in one
saved = struct.pack("<90H", *[k for layer in raw for k in layer]) + b"\x01\x00" * 120 + struct.pack("<I", 3)
assert reader._unpack(saved.ljust(512, b"\xFF")) == raw and reader._unpack(saved[:180]) == raw
assert reader._unpack(saved[:420]) == raw  # the built-in keymap: 7 layers, the last all KC_TRNS

names = reader.keycode_names()
for value, name in {0x0001: "KC_TRNS", 0x0048: "KC_PAUS", 0x7C00: "QK_BOOT", 0x0306: "LCTL(LSFT(KC_C))", 0x1106: "RCTL(KC_C)",
                    0x2129: "LCTL_T(KC_ESC)", 0x3229: "RSFT_T(KC_ESC)", 0x2329: "MT(MOD_LCTL|MOD_LSFT,KC_ESC)",
                    0x4335: "LT(3,KC_GRV)", 0x5221: "MO(1)", 0x52C2: "TT(2)", 0x5F12: "0x5F12"}.items():
    assert reader.keycode(value, names) == name, (hex(value), reader.keycode(value, names))
    editor.validate_layers([[name] * 26], 26)  # the editor takes what the reader gives
    assert reader.keycode_value(name, reader._keycodes()[0]) == value
for text in ("KC_BANANA", "MEH(KC_A)", "LT(1,LCTL(KC_A))", "LT(99,KC_A)", "TO(x)"):
    try:
        reader.keycode_value(text, reader._keycodes()[0])
        raise SystemExit(f"{text} should have been refused")
    except ValueError:
        pass
layers = editor.DEFAULT_LAYERS
assert reader.to_layout(reader.to_matrix(layers)) == layers

# Razer's firmware: its command, and telling its backups apart
import razer_orbweaver_stock as stock  # noqa: E402

report = stock.razer_report(0x00, 0x04, [0x01, 0x00])
assert len(report) == 90 and report[1] == 0xFF and report[5:9] == bytes([2, 0x00, 0x04, 0x01])
assert report[88] == 0x00 ^ 0x00 ^ 0x00 ^ 2 ^ 0x00 ^ 0x04 ^ 0x01  # XOR of bytes 2-87
oem = struct.pack("<II", 0x10000600, 0x1101) + b"\x5A" * 0x200 + struct.pack("<HH", 0x1532, 0x0113) + b"\xFF" * 0x100
assert stock.oem_firmware(oem) == oem.rstrip(b"\xFF")
assert stock.oem_firmware(b"\xEE" * 0x1000 + oem.ljust(0x5000 - 0x1000, b"\xFF") + b"\xFF" * 0x1000) == oem.rstrip(b"\xFF")
try:
    stock.oem_firmware(patched)
    raise SystemExit("QMK is not Razer's firmware")
except stock.FlashError:
    pass
print("ok")
