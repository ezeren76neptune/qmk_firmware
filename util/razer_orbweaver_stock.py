#!/usr/bin/env python3
"""Razer's own firmware on an Orbweaver and QMK, both ways, over USB only.

    razer_orbweaver_stock.py backup OEM.bin      copy the Razer firmware off the keypad
    razer_orbweaver_stock.py install QMK.bin     back it up (if not done yet), then put QMK on
    razer_orbweaver_stock.py restore OEM.bin     put the Razer firmware back (from QMK too)

No opening of the keypad, and no serial adapter:

* Razer's firmware goes to its bootloader on a command Synapse used for
  updates: "set device mode" (class 0x00, id 0x04) to mode 1, in a 90-byte
  feature report.
* The bootloader cannot send flash contents, but it compares data with flash
  (request 0x87, see razer_orbweaver_usb_flash.py), so each byte of the
  firmware is found by asking. Its address check (at 0x0814 in v1.01) lets
  compare, erase and write reach 0x1000-0x4FFF only: the firmware, which is
  what QMK replaces. The bootloader at 0x0000-0x0FFF is out of reach both ways,
  so it never needs a backup. Neither are Razer's settings at 0x5000; with them
  blank, Razer's firmware starts with its factory defaults (it checks their
  checksum at 0x11B4 in v1.01), so only Synapse profiles are lost.
* Razer's way into the bootloader leaves a word in RAM that keeps it there
  until the keypad loses power. Installing clears it (with the settings blank,
  the bootloader's first erase does), so only after a backup on its own does
  the keypad need unplugging once.

The backup is Razer's code: keep it for yourself.
"""

import argparse
import collections
import hashlib
import struct
import sys
import time
from pathlib import Path

import razer_orbweaver_usb_flash as usbflash
from razer_orbweaver_usb_flash import APP_BASE, APP_END, REQ_STATUS, REQ_VERIFY, FlashError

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


def to_bootloader(log, wait=60):
    """The bootloader, from Razer's firmware, from QMK, or already there."""
    if not usbflash.bootloader_present() and razer_present():
        log("asking Razer's firmware to start its bootloader")
        razer_to_bootloader()
    return usbflash.open_bootloader(wait, log=log)


# --------------------------------------------------------------------------- reading through compare

def read_firmware(dev, log=print):
    """0x1000-0x4FFF through the bootloader's compare request. A quick pass that
    may now and then be wrong, then every block compared with full care and read
    again carefully if it differs."""
    def same(addr, data):
        dev.ctrl_out(REQ_VERIFY, addr, data)
        for _ in range(20):
            try:
                return usbflash.status(dev) == 1
            except FlashError:  # read too soon: ask again
                time.sleep(0.0005)
        raise FlashError("the bootloader keeps giving no status")

    seen = collections.Counter({0xFF: 2, 0x00: 1})  # guess the commonest bytes first

    def read_word(addr):
        known = b""
        while len(known) < 4:  # word-aligned compares only: the M0 faults on unaligned ones
            for guess in sorted(range(256), key=lambda b: -seen[b]):
                if same(addr, known + bytes([guess])):
                    known += bytes([guess])
                    seen[guess] += 1
                    break
            else:
                raise FlashError(f"no byte value matches at 0x{addr + len(known):04X}")
        return known

    end = APP_END  # the blank tail costs one compare a block
    while end > APP_BASE and same(end - BLOCK, b"\xFF" * BLOCK):
        end -= BLOCK
    log(f"firmware is 0x{APP_BASE:04X}-0x{end - 1:04X}; reading it")
    image = bytearray(b"\xFF" * (APP_END - APP_BASE))
    started = time.monotonic()
    fast = getattr(dev, "pause", None)
    for careful in (False, True):
        if fast is not None:
            dev.pause = fast if careful else 0.0002
        todo = [a for a in range(APP_BASE, end, BLOCK) if not careful or not ok.get(a)]
        for n, block in enumerate(todo, 1):
            for addr in range(block, block + BLOCK, 4):
                image[addr - APP_BASE:addr - APP_BASE + 4] = read_word(addr)
            if n % 16 == 0 or n == len(todo):
                log(f"\r  {'checking again' if careful else 'read'} {n}/{len(todo)} blocks, {time.monotonic() - started:.0f} s", end="")
        log("")
        if fast is not None:
            dev.pause = fast
        ok = {a: same(a, bytes(image[a - APP_BASE:a - APP_BASE + BLOCK])) for a in range(APP_BASE, APP_END, BLOCK)}
        bad = [a for a, good in ok.items() if not good]
        if not bad:
            return bytes(image)
        log(f"{len(bad)} blocks did not compare equal; reading them again carefully")
    raise FlashError(f"{len(bad)} blocks still differ after reading them again")


# --------------------------------------------------------------------------- the commands

def backup(out, log=print, dev=None):
    dev = dev or to_bootloader(log)
    log("Razer bootloader found")
    image = read_firmware(dev, log)
    usbflash.check_app(image.rstrip(b"\xFF"))
    if razer_like(image):
        log("this looks like Razer's firmware")
    Path(out).write_bytes(image)
    log(f"wrote {out}: sha256 {hashlib.sha256(image).hexdigest()}")
    return dev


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
            dev = backup(args.out, log)
            dev.close()
            log("done; unplug the keypad and plug it back in to start Razer's firmware again")
        elif args.command == "install":
            qmk = Path(args.qmk).read_bytes()
            usbflash.check_app(qmk)
            dev = None
            if razer_present() or not Path(args.backup).exists():
                dev = backup(args.backup, log)
            else:
                log(f"{args.backup} is there already: not backing up again")
            if dev is None:
                dev = to_bootloader(log)
            try:
                usbflash.flash(dev, qmk, log=log)
            finally:
                dev.close()
            log("QMK is on")
        else:
            image = oem_firmware(Path(args.oem).read_bytes())
            dev = to_bootloader(log)
            try:
                usbflash.flash(dev, image, log=log)
            finally:
                dev.close()
            log("Razer's firmware is back, with its factory settings.")
    except (FlashError, OSError) as e:
        log(f"error: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
