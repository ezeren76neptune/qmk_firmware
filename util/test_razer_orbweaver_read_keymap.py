"""python3 util/test_razer_orbweaver_read_keymap.py"""

import struct

import razer_orbweaver_editor as editor
import razer_orbweaver_read_keymap as reader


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

names = reader.keycode_names()
for value, name in {0x0001: "KC_TRNS", 0x0048: "KC_PAUS", 0x7C00: "QK_BOOT", 0x0306: "LCTL(LSFT(KC_C))", 0x1106: "RCTL(KC_C)",
                    0x2129: "LCTL_T(KC_ESC)", 0x3229: "RSFT_T(KC_ESC)", 0x2329: "MT(MOD_LCTL|MOD_LSFT,KC_ESC)",
                    0x4335: "LT(3,KC_GRV)", 0x5221: "MO(1)", 0x52C2: "TT(2)", 0x5F12: "0x5F12"}.items():
    assert reader.keycode(value, names) == name, (hex(value), reader.keycode(value, names))
    editor.validate_layers([[name] * 26], 26)  # the editor takes what the reader gives
print("ok")
