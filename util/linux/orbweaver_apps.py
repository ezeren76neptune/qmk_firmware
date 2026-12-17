#!/usr/bin/env python3
# Copyright 2026 QMK
# SPDX-License-Identifier: GPL-2.0-or-later
"""Application maps for the Razer Orbweaver: while this runs, chosen keys of the
keypad do something else depending on the application in front.

It tells the keypad which keys to leave to this computer (vendor request 0x02,
see keyboards/razer/orbweaver/stock/stock.c), watches those keys and types
their actions on a virtual keyboard. Keys without an action stay with the
keypad, and so do all of them once this program stops or the keypad is plugged
into another computer.

util/linux/install.sh runs it as the user service orbweaver-keymap. The maps
are edited in the desktop app and kept in ~/.config/orbweaver-keymap/apps.json:

  {"any": {KEY: ACTION}, "apps": [{"id": "org.kde.konsole", "name": "Konsole", "keys": {KEY: ACTION}}]}

KEY is a label from stock/keyboard.json ("07", "Thumb upper"). ACTION is one of
  {"keys": "Ctrl+Shift+T"}                                held as long as the key is ("" does nothing)
  {"steps": ["Ctrl+C", "wait 100", "type hello"]}         run once per press
  {"run": "konsole"}                                      a shell command
  {"keypad": true}                                        the keypad's own key, even if "any" has an action

The application in front comes from KWin, so this part needs KDE Plasma.
Elsewhere only the "any" map is used.
"""

import collections
import fcntl
import json
import os
import queue
import re
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "orbweaver-keymap" / "apps.json"
STATE = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()) / "orbweaver-keymap.json"
LAYOUT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2])) / "keyboards/razer/orbweaver/stock/keyboard.json"
COLS = 6
POLL = 0.004  # shorter than the keypad's 5 ms debounce, so no tap is missed
LAPSE = 0.25  # the keypad may have taken its keys back after this long without a request
BUS_NAME = "io.github.ezeren76neptune.OrbweaverKeymap"


# --------------------------------------------------------------------------- key names

def _key_table():
    """(QMK keycode, name in apps.json, Linux key code)"""
    t = []
    for first, row in ((2, "1234567890"), (16, "QWERTYUIOP"), (30, "ASDFGHJKL"), (44, "ZXCVBNM")):
        t += [("KC_" + c, c, first + i) for i, c in enumerate(row)]
    for n, code in enumerate([*range(59, 69), 87, 88, *range(183, 195)], 1):
        t.append((f"KC_F{n}", f"F{n}", code))
    for n, code in enumerate([82, 79, 80, 81, 75, 76, 77, 71, 72, 73]):
        t.append((f"KC_P{n}", f"Num {n}", code))
    t += [(q, n, int(c)) for q, n, c in (line.rsplit(None, 1)[0].split(None, 1) + [line.rsplit(None, 1)[1]] for line in """
        KC_ESC Esc 1
        KC_MINS - 12
        KC_EQL = 13
        KC_BSPC Bksp 14
        KC_TAB Tab 15
        KC_LBRC [ 26
        KC_RBRC ] 27
        KC_ENT Enter 28
        KC_LCTL Ctrl 29
        KC_SCLN ; 39
        KC_QUOT ' 40
        KC_GRV ` 41
        KC_LSFT Shift 42
        KC_BSLS \\ 43
        KC_COMM , 51
        KC_DOT . 52
        KC_SLSH / 53
        KC_RSFT R Shift 54
        KC_PAST Num * 55
        KC_LALT Alt 56
        KC_SPC Space 57
        KC_CAPS Caps 58
        KC_NUM Num Lock 69
        KC_SCRL Scroll Lock 70
        KC_PMNS Num - 74
        KC_PPLS Num + 78
        KC_PDOT Num . 83
        KC_PENT Num Enter 96
        KC_RCTL R Ctrl 97
        KC_PSLS Num / 98
        KC_PSCR Print 99
        KC_RALT R Alt 100
        KC_HOME Home 102
        KC_UP Up 103
        KC_PGUP PgUp 104
        KC_LEFT Left 105
        KC_RGHT Right 106
        KC_END End 107
        KC_DOWN Down 108
        KC_PGDN PgDn 109
        KC_INS Ins 110
        KC_DEL Del 111
        KC_MUTE Mute 113
        KC_VOLD Volume down 114
        KC_VOLU Volume up 115
        KC_PAUS Pause 119
        KC_LGUI Super 125
        KC_RGUI R Super 126
        KC_APP Menu 127
        KC_CALC Calculator 140
        KC_MYCM Files 144
        KC_MAIL Mail 155
        KC_MNXT Next track 163
        KC_MPLY Play 164
        KC_MPRV Previous track 165
        KC_MSTP Stop 166
        KC_WHOM Browser 172
        MS_BTN1 Mouse left 272
        MS_BTN2 Mouse right 273
        MS_BTN3 Mouse middle 274
        MS_BTN4 Mouse back 275
        MS_BTN5 Mouse forward 276
        """.strip().splitlines())]
    return t


KEY_TABLE = _key_table()
CODES = {name.lower(): code for _, name, code in KEY_TABLE}
SHIFTED = dict(zip('!@#$%^&*()_+{}|:"~<>?', "1234567890-=[]\\;'`,./"))  # US layout


def combo(text):
    """'Ctrl+Shift+T' -> key codes, in the order to press them."""
    if not text.strip():
        return []
    out = []
    for part in re.split(r"(?<!num )\+", text.strip(), flags=re.I):
        if part.strip().lower() not in CODES:
            raise ValueError(f"there is no key called {part.strip()!r}" if part.strip() else f"{text!r} needs a key on both sides of +")
        out.append(CODES[part.strip().lower()])
    return out


def typed(ch):
    """One character -> key codes, for a US keyboard layout."""
    if ch == " ":
        return combo("Space")
    if ch in SHIFTED or ch.isalpha() and ch.isupper():
        return combo("Shift") + typed(SHIFTED.get(ch, ch.lower()))
    if len(ch) == 1 and ch.isascii() and ch.lower() in CODES:
        return [CODES[ch.lower()]]
    raise ValueError(f"cannot type {ch!r}; only US keyboard characters work")


def steps(lines):
    """Steps of a sequence -> [key codes to press together, or seconds to wait]."""
    out = []
    for line in lines:
        word, _, rest = line.strip().partition(" ")
        if not word:
            continue
        if word.lower() == "wait":
            if not re.fullmatch(r"\d{1,5}", rest.strip()):
                raise ValueError(f"{line.strip()!r}: give the wait in milliseconds, like 'wait 100'")
            out.append(int(rest) / 1000)
        elif word.lower() == "type":
            out += [typed(ch) for ch in rest]
        else:
            out.append(combo(line))
    return out


# --------------------------------------------------------------------------- the maps

def key_bits():
    """Key label -> its bit in the keypad's key mask."""
    keys = json.loads(LAYOUT.read_text(encoding="utf-8"))["layouts"]["LAYOUT"]["layout"]
    return {k["label"]: k["matrix"][0] * COLS + k["matrix"][1] for k in keys}


def validate(config):
    """Raises ValueError with a message for the person editing the maps."""
    labels = key_bits()
    if not isinstance(config, dict) or not isinstance(config.get("any"), dict) or not isinstance(config.get("apps"), list):
        raise ValueError("not an application map file")
    maps = [("Any application", config["any"])]
    for app in config["apps"]:
        if not isinstance(app, dict) or not isinstance(app.get("keys"), dict) or not all(isinstance(app.get(k), str) and app[k].strip() for k in ("id", "name")):
            raise ValueError("an application needs an id, a name and keys")
        maps.append((app["name"], app["keys"]))
    ids = [app["id"].casefold() for app in config["apps"]]
    if len(ids) != len(set(ids)):
        raise ValueError("an application is listed twice")
    for name, keys in maps:
        for label, action in keys.items():
            where = f"{name}, key {label}: "
            if label not in labels:
                raise ValueError(where + "the keypad has no such key")
            try:
                kind, value = next(iter(action.items())) if isinstance(action, dict) and len(action) == 1 else (None, None)
                if kind == "keys" and isinstance(value, str):
                    combo(value)
                elif kind == "steps" and isinstance(value, list) and all(isinstance(s, str) for s in value):
                    steps(value)
                elif not (kind == "run" and isinstance(value, str) or kind == "keypad" and value is True):
                    raise ValueError("unknown action")
            except ValueError as e:
                raise ValueError(where + str(e)) from None
    return config


def load_config():
    try:
        return validate(json.loads(CONFIG.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {"any": {}, "apps": []}


def save_config(config):
    validate(config)
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, CONFIG)


def actions_for(config, app_id):
    """Key bit -> action while app_id is in front: its own map over the one for any application."""
    merged = dict(config["any"])
    for app in config["apps"]:
        if app["id"].casefold() == app_id.casefold():
            merged.update(app["keys"])
    bits = key_bits()
    return {bits[label]: action for label, action in merged.items() if "keypad" not in action}


def read_state():
    """What the running service last wrote, or None when it is not running."""
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
        os.kill(state["pid"], 0)
        return state
    except (OSError, ValueError, KeyError):
        return None


# --------------------------------------------------------------------------- output

class VirtualKeyboard:
    """A keyboard with mouse buttons, through /dev/uinput (linux/uinput.h)."""

    def __init__(self):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        for ev in (0, 1, 2):  # EV_SYN, EV_KEY, EV_REL
            fcntl.ioctl(self.fd, 0x40045564, ev)  # UI_SET_EVBIT
        for code in CODES.values():
            fcntl.ioctl(self.fd, 0x40045565, code)  # UI_SET_KEYBIT
        for rel in (0, 1):  # REL_X and REL_Y: without them the mouse buttons are ignored
            fcntl.ioctl(self.fd, 0x40045566, rel)  # UI_SET_RELBIT
        # struct uinput_setup: bus (virtual), vendor, product, version, name, ff effects
        fcntl.ioctl(self.fd, 0x405C5503, struct.pack("4H80sI", 6, 0xFEED, 0x0114, 1, b"Orbweaver application maps", 0))
        fcntl.ioctl(self.fd, 0x5501)  # UI_DEV_CREATE
        self.lock = threading.Lock()
        self.down = collections.Counter()  # two keypad keys can hold the same key

    def _event(self, kind, code, value):
        os.write(self.fd, struct.pack("llHHi", 0, 0, kind, code, value))

    def press(self, codes):
        with self.lock:
            for code in codes:
                self.down[code] += 1
                if self.down[code] == 1:
                    self._event(1, code, 1)
                    self._event(0, 0, 0)

    def release(self, codes):
        with self.lock:
            for code in reversed(codes):
                self.down[code] -= 1
                if self.down[code] == 0:
                    self._event(1, code, 0)
                    self._event(0, 0, 0)


class Actions:
    """Starts and ends actions. Sequences run one after the other on a thread."""

    def __init__(self, keyboard):
        self.keyboard = keyboard
        self.held = {}  # key bit -> key codes being held for it
        self.queue = queue.Queue()
        threading.Thread(target=self._sequences, daemon=True).start()

    def start(self, bit, action):
        if "keys" in action:
            self.held[bit] = combo(action["keys"])
            self.keyboard.press(self.held[bit])
        elif "steps" in action:
            self.queue.put(steps(action["steps"]))
        elif "run" in action:
            subprocess.Popen(action["run"], shell=True, start_new_session=True, cwd=Path.home(),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)

    def end(self, bit):
        self.keyboard.release(self.held.pop(bit, []))

    def end_all(self):
        for bit in list(self.held):
            self.end(bit)

    def _sequences(self):
        while True:
            for step in self.queue.get():
                if isinstance(step, float):
                    time.sleep(step)
                else:
                    self.keyboard.press(step)
                    time.sleep(0.01)  # some programs miss a key that is down for less
                    self.keyboard.release(step)
                    time.sleep(0.01)


# --------------------------------------------------------------------------- the keypad

class Takeover:
    """Decides which key changes are ours. Kept apart from USB so it can be tested."""

    def __init__(self, actions):
        self.actions = actions
        self.down = 0
        self.asked = 0  # mask the keypad was working with until now
        self.last = None

    def mask(self, wanted):
        return sum(1 << bit for bit in wanted)

    def reply(self, wanted, data, now):
        """data: the keypad's answer to a request carrying mask(wanted)."""
        if self.last is None or now - self.last > LAPSE:
            self.asked = 0
        down = sum(byte << (row * COLS) for row, byte in enumerate(data[1:]))
        for bit in range(30):
            if not (down ^ self.down) >> bit & 1:
                continue
            if not down >> bit & 1:
                self.actions.end(bit)
            elif self.asked >> bit & 1 and bit in wanted:
                self.actions.start(bit, wanted[bit])
            # else the press came before the keypad knew, and it has handled it
        self.down, self.asked, self.last = down, self.mask(wanted), now

    def lost(self):
        self.actions.end_all()
        self.down, self.asked, self.last = 0, 0, None


class Service:
    def __init__(self, keyboard):
        self.takeover = Takeover(Actions(keyboard))
        self.config = {"any": {}, "apps": []}
        self.app = ""
        self.seen = {}  # application id -> name, for the editor to offer
        self.problem = None
        self.wanted = {}
        self.wake = threading.Event()
        self.stop = False
        self.config_stamp = 0

    def refresh(self):
        self.wanted = actions_for(self.config, self.app)
        self.wake.set()
        self.write_state()

    def write_state(self):
        state = {"pid": os.getpid(), "app": self.app, "problem": self.problem,
                 "seen": [{"id": i, "name": n} for i, n in self.seen.items()]}
        tmp = STATE.with_suffix(f".{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, STATE)

    def set_problem(self, problem):
        if problem != self.problem:
            self.problem = problem
            print(f"keypad: {problem or 'ok'}", flush=True)
            self.write_state()

    def check_config(self):
        stamp = CONFIG.stat().st_mtime_ns if CONFIG.exists() else 0
        if stamp == self.config_stamp:
            return
        self.config_stamp = stamp
        try:
            self.config = load_config()
        except (OSError, ValueError) as e:
            print(f"{CONFIG}: {e}; keeping the maps from before", flush=True)
            return
        self.refresh()

    def window(self, app_id, name, active):
        new = app_id and self.seen.get(app_id) != name
        if new:
            self.seen[app_id] = name
        if active and app_id != self.app:
            self.app = app_id
            self.refresh()
        elif new:
            self.write_state()

    def poll(self):
        """Thread: the only one that talks to the keypad."""
        import usb.core
        dev = None

        def ask(mask):
            return dev.ctrl_transfer(0xC0, 0x02, mask & 0xFFFF, mask >> 16, 6, timeout=1000)  # saving a keymap can take the keypad 0.1 s

        def give_back():
            # at once: until its mask lapses the keypad would go on ignoring these keys
            if dev and self.takeover.asked:
                try:
                    ask(0)
                except usb.core.USBError:
                    pass
            self.takeover.lost()

        while not self.stop:
            wanted = self.wanted
            if not wanted and not self.takeover.down:
                # nothing to do for this application: leave the keypad alone
                give_back()
                self.wake.wait()
                self.wake.clear()
                continue
            mask = self.takeover.mask(wanted)
            try:
                dev = dev or usb.core.find(idVendor=0xFEED, idProduct=0x0113)
                if dev is None:
                    raise usb.core.USBError("not connected", errno=19)
                data = ask(mask)
            except usb.core.USBError as e:
                dev = None
                self.takeover.lost()
                self.set_problem({13: "denied", 32: "old firmware"}.get(e.errno, "unplugged"))
                self.wake.wait(1)
                self.wake.clear()
                continue
            self.takeover.reply(wanted, data, time.monotonic())
            self.set_problem(None)
            time.sleep(POLL)
        give_back()


# --------------------------------------------------------------------------- the application in front

KWIN_SCRIPT = """
function tell(w, active) {
    callDBus("%s", "/", "%s", "window", w && w.normalWindow && (active || !w.skipTaskbar) ? String(w.resourceClass) : "", w ? String(w.desktopFileName) : "", active);
}
workspace.windowActivated.connect(w => tell(w, true));
workspace.windowAdded.connect(w => tell(w, false));
workspace.windowList().forEach(w => tell(w, false));
tell(workspace.activeWindow, true);
""" % (BUS_NAME, BUS_NAME)


def app_name(desktop_file, app_id):
    """The name in the application menu, or the id."""
    home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    dirs = [home, *(os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")]
    for d in dirs:
        for stem in (desktop_file, app_id):
            if not stem or "/" in stem:
                continue
            try:
                entry = (Path(d) / "applications" / f"{stem}.desktop").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            m = re.search(r"^Name=(.+)$", entry, re.M)
            if m:
                return m[1].strip()
    return app_id


def main():
    from PySide6.QtCore import ClassInfo, QCoreApplication, QObject, QTimer, Slot
    from PySide6.QtDBus import QDBusConnection, QDBusMessage, QDBusServiceWatcher

    qt = QCoreApplication(sys.argv)
    bus = QDBusConnection.sessionBus()
    if not bus.registerService(BUS_NAME):
        print("already running, or no session bus", flush=True)
        return 1
    try:
        service = Service(VirtualKeyboard())
    except OSError as e:
        print(f"cannot create a virtual keyboard ({e}); run util/linux/install.sh", flush=True)
        return 1

    @ClassInfo({"D-Bus Interface": BUS_NAME})
    class Receiver(QObject):
        @Slot(str, str, bool)
        def window(self, app_id, desktop_file, active):
            service.window(app_id, app_name(desktop_file, app_id), active)

    receiver = Receiver()
    bus.registerObject("/", receiver, QDBusConnection.RegisterOption.ExportAllSlots)

    script = tempfile.NamedTemporaryFile("w", suffix=".js")
    script.write(KWIN_SCRIPT)
    script.flush()

    def kwin(method, *args):
        msg = QDBusMessage.createMethodCall("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", method)
        msg.setArguments(list(args))
        return bus.call(msg, timeout=3000)

    def load_script():
        kwin("unloadScript", "orbweaver-keymap")
        if kwin("loadScript", script.name, "orbweaver-keymap").type() == QDBusMessage.MessageType.ErrorMessage:
            print("KWin is not there: only the map for any application is used", flush=True)
        else:
            kwin("start")

    watcher = QDBusServiceWatcher("org.kde.KWin", bus, QDBusServiceWatcher.WatchModeFlag.WatchForRegistration)
    watcher.serviceRegistered.connect(lambda _: load_script())  # KWin restarted

    service.check_config()
    service.write_state()
    load_script()

    def poll():
        try:
            service.poll()
        except BaseException:
            traceback.print_exc()
            os._exit(1)  # systemd starts a new one; the virtual keyboard lets go of its keys

    poller = threading.Thread(target=poll)
    poller.start()
    # also lets Python see the signals below
    timer = QTimer()
    timer.timeout.connect(service.check_config)
    timer.start(500)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: qt.quit())
    print("running", flush=True)
    try:
        return qt.exec()
    finally:
        service.stop = True
        service.wake.set()
        poller.join()
        kwin("unloadScript", "orbweaver-keymap")
        STATE.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
