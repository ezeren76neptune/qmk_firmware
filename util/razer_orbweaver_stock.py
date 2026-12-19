#!/usr/bin/env python3
"""Razer's own firmware on an Orbweaver and QMK, both ways, over USB only.

    razer_orbweaver_stock.py backup OEM.bin      copy the Razer firmware off the keypad
    razer_orbweaver_stock.py install QMK.bin     the same (if not done yet), then put QMK on
    razer_orbweaver_stock.py restore OEM.bin     put the Razer firmware back (from QMK too)

No opening of the keypad, and no serial adapter:

* Razer's firmware goes to its bootloader on a command Synapse used for
  updates: "set device mode" (class 0x00, id 0x04) to mode 1, in a 90-byte
  feature report.
* The bootloader cannot send flash contents, but it compares data with flash
  (request 0x87, see razer_orbweaver_usb_flash.py) and adds every byte it looks
  at to a checksum (request 0x83, routine at 0x02D8 in v1.01). So a compare with
  anything and a look at the checksum give one byte: under two minutes for the
  whole firmware, and then every block is compared. Its address check (at 0x0814 in v1.01) lets
  compare, erase and write reach 0x1000-0x4FFF only: the firmware, which is
  what QMK replaces. The bootloader at 0x0000-0x0FFF is out of reach both ways,
  so it never needs a backup. Neither are Razer's settings at 0x5000; with them
  blank, Razer's firmware starts with its factory defaults (it checks their
  checksum at 0x11B4 in v1.01), so only Synapse profiles are lost.
* Razer's way into the bootloader leaves a word in RAM that keeps it there
  until the keypad loses power. Installing clears it: the bootloader's first
  erase does, as long as its marker at 0x5FFC is blank (0x0940 in v1.01), and
  Razer's firmware blanks that on the way. So a keypad with Razer's firmware is
  never told to leave its bootloader, which would write that marker. After a
  backup on its own, or a cancelled one, it needs unplugging once.

The backup is Razer's code: keep it for yourself.
"""

import argparse
import collections
import hashlib
import os
import struct
import sys
import time
from pathlib import Path

import razer_orbweaver_keymap as keypad_keymap
import razer_orbweaver_usb_flash as usbflash
from razer_orbweaver_usb_flash import APP_BASE, APP_END, REQ_SUM, REQ_VERIFY, FlashError

RAZER_VID, RAZER_PID = 0x1532, 0x0113
BLOCK = 64


# --------------------------------------------------------------------------- Razer's firmware

def razer_report(command_class, command_id, args):
    """A Razer 90-byte report: status, transaction id, remaining packets, protocol,
    data size, class, id, 80 bytes of arguments, a checksum (XOR of bytes 2-87)."""
    report = bytearray(90)
    report[1] = 0xFF  # transaction id this model answers to
    report[5], report[6], report[7] = len(args), command_class, command_id
    report[8:8 + len(args)] = bytes(args)
    for b in report[2:88]:
        report[88] ^= b
    return bytes(report)


def razer_present():
    if sys.platform == "win32":
        return bool(_razer_paths())
    import usb.core
    return usb.core.find(idVendor=RAZER_VID, idProduct=RAZER_PID) is not None


def _razer_paths():
    return [p for p in usbflash.windows_device_paths(usbflash.HID_GUID) if f"vid_{RAZER_VID:04x}&pid_{RAZER_PID:04x}" in p.lower()]


def razer_to_bootloader():
    """Ask Razer's firmware to start the bootloader (device mode 1)."""
    report = razer_report(0x00, 0x04, [0x01, 0x00])
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        hid = ctypes.WinDLL("hid", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        hid.HidD_SetFeature.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.ULONG]
        buf = ctypes.create_string_buffer(b"\0" + report)  # report id 0
        for path in _razer_paths():
            # The control interface shows up as a mouse, which Windows keeps to
            # itself; feature reports still go through a handle without access.
            for access in (0xC0000000, 0):
                h = k32.CreateFileW(path, access, 3, None, 3, 0, None)
                if h in (None, wintypes.HANDLE(-1).value):
                    continue
                ok = hid.HidD_SetFeature(h, buf, len(buf))
                k32.CloseHandle(h)
                if ok:
                    return
        raise FlashError("Razer's firmware did not take the command; is Synapse holding the keypad?")
    import usb.core
    dev = usb.core.find(idVendor=RAZER_VID, idProduct=RAZER_PID)
    if dev is None:
        raise FlashError("no keypad with Razer's firmware (1532:0113) here")
    try:
        for interface in (2, 0):  # the control interface; older firmwares also listen on 0
            try:
                if dev.is_kernel_driver_active(interface):
                    dev.detach_kernel_driver(interface)
                dev.ctrl_transfer(0x21, 0x09, 0x0300, interface, report, timeout=1000)  # SET_REPORT, feature
                return
            except usb.core.USBError as e:
                if e.errno == 13:
                    raise
                last = e
        raise FlashError(f"Razer's firmware did not take the command ({last})")
    except usb.core.USBError as e:
        raise FlashError("no permission to send the keypad a command: install util/udev/50-razer-orbweaver.rules"
                         if e.errno == 13 else f"Razer's firmware did not take the command ({e})")


def to_bootloader(log, wait=60, stop=lambda: False):
    """The bootloader, from Razer's firmware, from QMK, or already there."""
    usbflash.require_driver()
    if not usbflash.bootloader_present() and razer_present():
        log("asking Razer's firmware to start its bootloader")
        razer_to_bootloader()
    dev = usbflash.open_bootloader(wait, log=log, stop=stop)
    log("Razer bootloader found")
    return dev


# --------------------------------------------------------------------------- reading through compare

def read_firmware(dev, log=print, stop=lambda: False):
    """0x1000-0x4FFF through the bootloader. A quick pass, then every block compared
    as a whole; blocks that differ are read again with more time, and at last by
    guessing, which needs only the compare request."""
    def same(addr, data):
        dev.ctrl_out(REQ_VERIFY, addr, data)
        for _ in range(20):
            try:
                return usbflash.status(dev) == 1
            except FlashError:  # read too soon: ask again
                time.sleep(0.0005)
        raise FlashError("the bootloader keeps giving no status")

    def total():
        reply = dev.ctrl_in(REQ_SUM, 0, 2)
        return int.from_bytes(reply, "little") if len(reply) == 2 else -1

    def block_by_sum(addr):
        """The compare adds each byte of flash it looks at to a sum, and stops at the
        first that differs. So comparing with the bytes known so far and one more
        adds those and the next byte."""
        block, before = b"", total()
        while len(block) < BLOCK:
            word = b""
            while len(word) < 4:  # word-aligned compares only
                dev.ctrl_out(REQ_VERIFY, addr + len(block), word + b"\0")
                after = total()
                word += bytes([(after - before - sum(word)) & 0xFF])  # a wrong one shows when the block is compared
                before = after
            block += word
        return block

    seen = collections.Counter({0xFF: 2, 0x00: 1})  # guess the commonest bytes first

    def block_by_guessing(addr):
        block = b""
        while len(block) < BLOCK:
            word = b""
            while len(word) < 4:
                for guess in sorted(range(256), key=lambda b: -seen[b]):
                    if same(addr + len(block), word + bytes([guess])):
                        word += bytes([guess])
                        seen[guess] += 1
                        break
                else:
                    raise FlashError(f"no byte value matches at 0x{addr + len(block) + len(word):04X}")
            block += word
        return block

    end = APP_END  # the blank tail costs one compare a block
    while end > APP_BASE and same(end - BLOCK, b"\xFF" * BLOCK):
        end -= BLOCK
    log(f"firmware is 0x{APP_BASE:04X}-0x{end - 1:04X}; reading it")
    image = bytearray(b"\xFF" * (APP_END - APP_BASE))
    started = time.monotonic()
    slow = getattr(dev, "pause", None)
    todo = list(range(APP_BASE, end, BLOCK))
    for name, read_block, pause in (("read", block_by_sum, 0.0002), ("checking again", block_by_sum, slow),
                                    ("guessing", block_by_guessing, slow)):
        try:
            if slow is not None:
                dev.pause = pause
            for n, block in enumerate(todo, 1):
                if stop():
                    raise FlashError("cancelled")
                image[block - APP_BASE:block - APP_BASE + BLOCK] = read_block(block)
                if n % 8 == 0 or n == len(todo):
                    log(f"\r  {name} {n}/{len(todo)} blocks, {time.monotonic() - started:.0f} s", end="")
        finally:
            if slow is not None:
                dev.pause = slow
        log("")
        todo = [a for a in range(APP_BASE, APP_END, BLOCK) if not same(a, bytes(image[a - APP_BASE:a - APP_BASE + BLOCK]))]
        if not todo:
            return bytes(image)
        log(f"{len(todo)} blocks did not compare equal; reading them again")
    raise FlashError(f"{len(todo)} blocks still differ after reading them again")


# --------------------------------------------------------------------------- the commands

def save(image, out, log):
    """Keep a copy of Razer's firmware; a file is only there once it is whole."""
    tmp = Path(f"{out}.tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(image)
    os.replace(tmp, out)
    log(f"Razer's firmware saved to {out}: sha256 {hashlib.sha256(image).hexdigest()}")


def have_copy(path):
    try:
        return bool(oem_firmware(Path(path).read_bytes()))
    except (OSError, FlashError):
        return False


def runs_qmk():
    try:
        return bool(usbflash.keypad_request(0x01))
    except usbflash.KeypadError as e:
        return e.problem == "old firmware"


def may_be_razers(dev, qmk):
    """Whether the flash may hold Razer's firmware: not QMK (recent enough to have a
    marked keymap), nor what an update of it that was cut short leaves behind."""
    flash = keypad_keymap.UsbFlash(dev)
    others = ((keypad_keymap.KEYMAP_AT, keypad_keymap.KEYMAP_MARK), (APP_BASE, qmk[:BLOCK]), (APP_BASE, b"\xFF" * BLOCK))
    return not any(flash.same(addr, data) for addr, data in others)


def backup(out, log=print, wait=60, stop=lambda: False):
    """Copy Razer's firmware off the keypad."""
    if runs_qmk():
        raise FlashError("the keypad has QMK on it, not Razer's firmware")
    dev = to_bootloader(log, wait, stop)
    try:
        image = read_firmware(dev, log, stop)
    finally:
        dev.close()
    oem_firmware(image)
    save(image, out, log)


def install(qmk, copy, log=print, wait=60, stop=lambda: False, step=lambda name: None):
    """Put QMK on the keypad, whatever is on it. Razer's firmware is kept in the file
    `copy` first, unless it is there already. This goes by what is in the flash: a
    keypad can be in its bootloader with Razer's firmware still on it, for example
    when an earlier copy was cut short."""
    usbflash.check_app(qmk)
    log(f"{len(qmk)} bytes, sha256 {hashlib.sha256(qmk).hexdigest()}")
    dev = to_bootloader(log, wait, stop)
    try:
        razers = may_be_razers(dev, qmk)
        if razers and not have_copy(copy):
            step("backing up Razer's firmware")
            image = read_firmware(dev, log, stop)
            if razer_like(image):
                save(image, copy, log)
            else:
                log("that is not Razer's firmware, so there is nothing to keep")
        if stop():
            if not razers:  # QMK asked for an update, and the keypad would wait for it even after unplugging
                usbflash.leave(dev)
            raise FlashError("cancelled")
        step("flashing")
        usbflash.flash(dev, qmk, log=log)
    finally:
        dev.close()
    usbflash.check_restart(log)


def restore(oem, log=print, wait=60, stop=lambda: False, step=lambda name: None):
    """Put Razer's firmware back, from a copy of it."""
    image = oem_firmware(oem)
    dev = to_bootloader(log, wait, stop)
    try:
        if stop():
            usbflash.leave(dev)
            raise FlashError("cancelled")
        step("flashing")
        usbflash.flash(dev, image, log=log)
    finally:
        dev.close()
    usbflash.check_restart(log)


def oem_firmware(image):
    """The part of a backup the bootloader can write: from this tool (16 KiB) or a
    full 24 KiB serial-port one. FlashError if it is not Razer's firmware."""
    if len(image) > APP_END - APP_BASE:
        image = image[APP_BASE:APP_END]
    if not razer_like(image):
        raise FlashError("that is not a copy of Razer's firmware")
    image = image.rstrip(b"\xFF")
    usbflash.check_app(image)
    return image


def razer_like(image):
    """Razer's firmware has Razer's USB ids in its device descriptor."""
    return struct.pack("<HH", RAZER_VID, RAZER_PID) in image


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    b = sub.add_parser("backup", help="copy the Razer firmware off the keypad")
    b.add_argument("out")
    i = sub.add_parser("install", help="back up the Razer firmware if not done yet, then flash QMK")
    i.add_argument("qmk")
    i.add_argument("--backup", default="razer_orbweaver_OEM_firmware.bin", help="where the backup goes (default: %(default)s)")
    r = sub.add_parser("restore", help="put the Razer firmware back")
    r.add_argument("oem")
    args = ap.parse_args(argv)

    def log(*a, **k):
        print(*a, **k, flush=True)

    try:
        if args.command == "backup":
            backup(args.out, log)
            log("done; unplug the keypad and plug it back in to start Razer's firmware again")
        elif args.command == "install":
            install(Path(args.qmk).read_bytes(), args.backup, log)
            log("QMK is on")
        else:
            restore(Path(args.oem).read_bytes(), log)
            log("Razer's firmware is back, with its factory settings.")
    except (FlashError, OSError) as e:
        log(f"error: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
