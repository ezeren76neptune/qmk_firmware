"""python3 util/test_razer_orbweaver_keymap.py"""

import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import razer_orbweaver_editor as editor
import razer_orbweaver_keymap as reader
import razer_orbweaver_usb_flash as usbflash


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



class FakeBootloader:
    """The bootloader's side of razer_orbweaver_usb_flash.py, with some firmware in flash."""

    def __init__(self, firmware):
        self.flash = bytearray(firmware.ljust(0x4000, b"\xFF"))
        self.ok, self.erased, self.left, self.closed = True, False, 0, False
        self.sum, self.compares, self.late = 0, 0, lambda n: False  # late: the sum is asked for too soon

    def ctrl_out(self, req, addr, data=b""):
        at = addr - usbflash.APP_BASE
        if req == usbflash.REQ_ERASE:
            self.flash[at:at + usbflash.SECTOR] = b"\xFF" * usbflash.SECTOR
            self.erased = True
        elif req == usbflash.REQ_WRITE and at < len(self.flash):
            self.flash[at:at + len(data)] = data
        elif req == usbflash.REQ_FINISH:
            self.left += 1
        self.ok, self.was = True, self.sum
        if req == usbflash.REQ_VERIFY:  # as the routine at 0x02D8 does it
            self.compares += 1
            for have, want in zip(self.flash[at:at + len(data)], data):
                self.sum = self.sum + have & 0xFFFF
                if have != want:
                    self.ok = False
                    break

    def ctrl_in(self, req, value, length):
        if req == usbflash.REQ_SUM:
            return (self.was if self.late(self.compares) else self.sum).to_bytes(2, "little")
        return b"\x01" if self.ok else b"\xFF"

    def close(self):
        self.closed = True


# reading it: by the checksum; when that is now and then read too soon; and without a usable checksum
quiet = lambda *a, **k: None  # noqa: E731
every = bytes(range(256)) * 12 + b"\x00\xFF\x00\x00" * 70
for late, most in ((lambda n: False, 4000), (lambda n: n < 3400 and n % 97 == 0, 8000), (lambda n: n > 300, 10 ** 6)):
    dev = FakeBootloader(every)
    dev.late = late
    assert stock.read_firmware(dev, quiet) == every.ljust(0x4000, b"\xFF") and dev.compares < most, dev.compares

# putting QMK on keeps Razer's firmware first, going by what is in the flash
usbflash.check_restart, usbflash.RESET_S = lambda log: None, 0
real_to_bootloader = stock.to_bootloader
qmk = struct.pack("<II", 0x10000400, 0x10C1) + patched[8:]
old_qmk = struct.pack("<II", 0x10000400, 0x10C1) + b"\x77" * 0x100 + reader.PINS + b"\x5A" * 0x100  # before KMAP
with tempfile.TemporaryDirectory() as d:
    copy = Path(d) / "settings" / "oem.bin"

    def install(on_it, stop=lambda: False):
        dev, steps = FakeBootloader(on_it), []
        stock.to_bootloader = lambda *a: dev
        try:
            stock.install(qmk, copy, quiet, stop=stop, step=steps.append)
        except stock.FlashError as e:
            steps.append(str(e))
        assert dev.closed
        return dev, steps

    for on_it in (qmk, b"", qmk[:0x800]):  # QMK, blank, an update that was cut short
        dev, steps = install(on_it)
        assert steps == ["flashing"] and dev.flash == qmk and not copy.exists()
    dev, steps = install(old_qmk)  # has to be read to tell, and is not kept
    assert steps == ["backing up Razer's firmware", "flashing"] and dev.flash == qmk and not copy.exists()
    asked = iter([False] * 3 + [True] * 9)
    dev, steps = install(oem, stop=lambda: next(asked))  # cancelled while copying
    assert steps == ["backing up Razer's firmware", "cancelled"] and not dev.erased and not dev.left and not copy.exists()
    dev, steps = install(oem)  # and tried again: the copy still comes first
    assert steps == ["backing up Razer's firmware", "flashing"] and dev.flash == qmk
    assert copy.read_bytes() == oem.ljust(0x4000, b"\xFF") and len(list(copy.parent.iterdir())) == 1
    dev, steps = install(oem)  # there is a copy now
    assert steps == ["flashing"]
    dev, steps = install(qmk, stop=lambda: True)
    assert steps == ["cancelled"] and not dev.erased and dev.left
    copy.write_bytes(qmk)  # something else under that name is no copy
    assert install(oem)[1][0] == "backing up Razer's firmware" and stock.have_copy(copy)
    dev = FakeBootloader(qmk)
    stock.to_bootloader = lambda *a: dev
    stock.restore(copy.read_bytes(), quiet)
    assert dev.flash == oem.ljust(0x4000, b"\xFF")
stock.to_bootloader = real_to_bootloader

# cancelled while the keypad is on its way to its bootloader: it is sent back
dev, finds = FakeBootloader(qmk), iter([[], [], [1], [1]])  # bootloader_present() asks first


class FakeBackend:
    find = staticmethod(lambda: next(finds))

    def __new__(cls, found):
        return dev


saved = {name: getattr(usbflash, name) for name in ("WinUsbDevice", "PyUsbDevice", "require_driver", "ask_for_bootloader")}
usbflash.WinUsbDevice = usbflash.PyUsbDevice = FakeBackend
usbflash.require_driver, usbflash.ask_for_bootloader = lambda: None, lambda: True
try:
    usbflash.open_bootloader(5, log=quiet, stop=lambda: True)
    raise SystemExit("should have been cancelled")
except usbflash.FlashError as e:
    assert str(e) == "cancelled" and dev.left == 1 and dev.closed
for name, value in saved.items():
    setattr(usbflash, name, value)

# the copy of the repository in the Docker volume follows commits, not just uncommitted changes
with tempfile.TemporaryDirectory() as d:
    repo, git = Path(d), ["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false"]

    def commit(**files):
        for name, text in files.items():
            (repo / name).write_text(text)
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", "x"], check=True)

    subprocess.run([*git, "init", "-q"], check=True)
    commit(same="1", edited="1", gone="1", put_back="1")
    (repo / "put_back").write_text("2")
    (repo / "scratch").write_text("1")
    assert editor.changes_since(repo, None) is None  # no note: copy everything
    copy, delete, note = editor.changes_since(repo, {"commit": "HEAD", "dirty": []})
    assert (copy, delete) == (["put_back", "scratch"], [])
    (repo / "put_back").write_text("1")
    (repo / "scratch").unlink()
    (repo / "gone").unlink()
    commit(edited="2", added="1")
    (repo / "added").write_text("2")
    assert editor.changes_since(repo, note)[:2] == (["added", "edited", "put_back"], ["gone", "scratch"])
    assert editor.changes_since(repo, {"commit": "0" * 40, "dirty": []}) is None  # a commit git does not have

# Windows: the bootloader is only asked for when there is a driver to open it with
if sys.platform == "win32":
    asked = []
    stock.razer_present = lambda: True
    stock.razer_to_bootloader = lambda: asked.append(1)
    usbflash.WinUsbDevice.find = staticmethod(lambda: [])  # whatever is plugged in here
    usbflash.ask_for_bootloader = lambda: asked.append(1) or False
    with tempfile.TemporaryDirectory() as d:
        os.environ["SystemRoot"], windows = d, os.environ["SystemRoot"]
        (Path(d) / "INF").mkdir()
        (Path(d) / "INF" / "oem1.inf").write_text("DeviceID = VID_1532&PID_0113 winusb")
        for driver in (False, True):
            if driver:  # Windows keeps some of these files as UTF-16
                (Path(d) / "INF" / "oem2.inf").write_text('DeviceID = "VID_1532&PID_110D"\nInclude = WinUSB.inf', encoding="utf-16")
            for ask in (usbflash.open_bootloader, lambda wait, log: stock.to_bootloader(log, wait)):
                try:
                    ask(0, log=lambda m: None)
                    raise SystemExit("there is no bootloader to open")
                except usbflash.FlashError as e:
                    assert (str(e) == usbflash.NO_DRIVER) == (not driver)
            assert len(asked) == (3 if driver else 0)  # QMK; Razer's firmware, then QMK
        os.environ["SystemRoot"] = windows
    assert usbflash.DEVICE_INTERFACE_GUID in usbflash.windows_bootloader_guids()
print("ok")
