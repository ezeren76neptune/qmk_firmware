#!/usr/bin/env python3
"""Keymap editor for the Razer Orbweaver running QMK on its stock controller.

Opens a page in your browser that shows the keypad, reads the keymap that is on
it, lets you set every key on every layer, and builds and flashes the result
over USB with one click (util/linux has the same thing as a desktop app). The
keymap is a normal QMK keymap.json (the format QMK Configurator exports) at
keyboards/razer/orbweaver/stock/keymaps/<name>/keymap.json.

Runs on Windows, Linux and macOS with Python 3.8+; the editor itself needs
nothing else. Building needs one of:
  * the QMK CLI with its ARM toolchain (`qmk setup`), or
  * Docker (uses the ghcr.io/qmk/qmk_cli image)
Flashing goes through util/razer_orbweaver_usb_flash.py: on Windows it needs a
WinUSB driver for the bootloader (Razer Synapse installs one, or Zadig), on
Linux pyusb plus util/udev/50-razer-orbweaver.rules. Reading goes through
util/razer_orbweaver_keymap.py.

usage: python util/razer_orbweaver_editor.py [--keymap mine] [--port 8765]
                                             [--builder auto|qmk|docker] [--no-browser]
"""

import argparse
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import razer_orbweaver_keymap as keypad_keymap
import razer_orbweaver_stock as razer_stock

REPO = Path(__file__).resolve().parents[1]
KEYBOARD = "razer/orbweaver/stock"
KB_DIR = REPO / "keyboards" / "razer" / "orbweaver" / "stock"
# The packaged app has no QMK tree to build in: it keeps keymaps per user and
# writes them into the firmware it comes with (razer_orbweaver_keymap.firmware_with_layers).
PACKAGED = hasattr(sys, "_MEIPASS")
USER_DIR = Path(os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "orbweaver-keymap"
# Razer's firmware, saved before QMK goes on a keypad that still has it: per user, never in a repository
OEM_BACKUP = USER_DIR / "razer_orbweaver_OEM_firmware.bin"
if PACKAGED:
    KB_DIR = Path(sys._MEIPASS) / "keyboards" / "razer" / "orbweaver" / "stock"
    PREBUILT = Path(sys._MEIPASS) / "firmware" / "razer_orbweaver_stock_default.bin"
IMAGE = "ghcr.io/qmk/qmk_cli"
VOLUME = "qmk_orbweaver"  # Windows: building in a Docker volume is far faster than a bind mount
SYNCED = ".orbweaver_synced"  # in that volume: the commit and the uncommitted files it was last given
MAX_LAYERS = keypad_keymap.SAVED_LAYERS  # the most the keypad's three LEDs can show
KEYCODE_RE = re.compile(r"^[A-Za-z0-9_(), |]{1,64}$")

T = "KC_TRNS"
DEFAULT_LAYERS = [
    ["LT(3,KC_GRV)", "KC_1", "KC_2", "KC_3", "KC_4", "KC_TAB", "KC_Q", "KC_W", "KC_E", "KC_R",
     "KC_CAPS", "KC_A", "KC_S", "KC_D", "KC_F", "KC_LSFT", "KC_Z", "KC_X", "KC_C", "KC_V",
     "KC_LALT", "KC_UP", "KC_DOWN", "KC_RGHT", "KC_LEFT", "KC_SPC"],
    [T, "KC_1", "KC_2", "KC_3", "KC_4", "KC_5", "KC_Q", "KC_W", "KC_E", "KC_R",
     "KC_6", "KC_A", "KC_S", "KC_D", "KC_F", "KC_7", "KC_Z", "KC_X", "KC_C", "KC_V",
     "KC_8", T, T, T, T, T],
    [T] * 26,
    [T, "TO(0)", "TO(1)", "TO(2)", "QK_BOOT", "BL_TOGG", "BL_DOWN", "BL_UP", "BL_BRTG", "EE_CLR",
     T, "KC_MPRV", "KC_MPLY", "KC_MNXT", "KC_MUTE", T, "KC_VOLD", "KC_VOLU", T, T,
     T, T, T, T, T, T],
]


# --------------------------------------------------------------------------- keymap files

def load_layout():
    kb = json.loads((KB_DIR / "keyboard.json").read_text(encoding="utf-8"))
    keys = kb["layouts"]["LAYOUT"]["layout"]
    return [{"label": k.get("label", ""), "x": k["x"], "y": k["y"], "w": k.get("w", 1), "h": k.get("h", 1),
             "matrix": k["matrix"]} for k in keys]


def keymap_path(name):
    return (USER_DIR / "keymaps" if PACKAGED else KB_DIR / "keymaps") / name / "keymap.json"


def load_keymap(name, nkeys):
    p = keymap_path(name)
    if p.exists():
        km = json.loads(p.read_text(encoding="utf-8"))
        layers = km.get("layers", [])
    else:
        layers = [list(l) for l in DEFAULT_LAYERS]
    return {"layers": validate_layers(layers, nkeys), "exists": p.exists(), "path": str(p)}


def validate_layers(layers, nkeys):
    if not isinstance(layers, list) or not 1 <= len(layers) <= MAX_LAYERS:
        raise ValueError(f"need 1 to {MAX_LAYERS} layers")
    out = []
    for i, layer in enumerate(layers):
        if not isinstance(layer, list) or len(layer) != nkeys:
            raise ValueError(f"layer {i} must have {nkeys} keys")
        row = []
        for kc in layer:
            kc = str(kc).strip().replace(" ", "")
            if not KEYCODE_RE.match(kc) or kc.count("(") != kc.count(")"):
                raise ValueError(f"not a keycode: {kc!r}")
            row.append(kc)
        out.append(row)
    return out


def save_keymap(name, layers):
    p = keymap_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    km = {
        "version": 1,
        "notes": "Edited with util/razer_orbweaver_editor.py",
        "keyboard": KEYBOARD,
        "keymap": name,
        "layout": "LAYOUT",
        "layers": layers,
    }
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(km, indent=4) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


# --------------------------------------------------------------------------- build backends

def detect_builder(pref):
    """('qmk' | 'docker' | 'prebuilt' | None, explanation)"""
    if PACKAGED:
        return "prebuilt", "the firmware that came with this app, with the keymap written into it"
    notes = []
    if pref in ("auto", "qmk"):
        if shutil.which("qmk") and shutil.which("arm-none-eabi-gcc"):
            return "qmk", "QMK CLI and ARM toolchain found"
        notes.append("no QMK CLI with arm-none-eabi-gcc on PATH")
    if pref in ("auto", "docker"):
        if shutil.which("docker"):
            try:
                r = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, timeout=30)
                if r.returncode == 0:
                    return "docker", f"Docker {r.stdout.strip()}"
                notes.append("Docker is installed but not running (start Docker Desktop / the docker service)")
            except (OSError, subprocess.TimeoutExpired):
                notes.append("Docker did not answer")
        else:
            notes.append("no Docker")
    return None, "; ".join(notes) + ". Install the QMK CLI (qmk setup) or Docker to build."


class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.lines = []
        self.state = "idle"  # idle | running | done | failed
        self.step = ""
        self.proc = None
        self.cancelled = False
        self.last_progress = False
        self.layers = None  # what a read job found on the keypad

    def log(self, line, progress=False):
        """progress=True: the line ended in a bare CR, so (as on a terminal)
        whatever comes next overwrites it instead of adding a new line."""
        with self.lock:
            if self.last_progress and self.lines:
                self.lines[-1] = line
            else:
                self.lines.append(line.rstrip("\r\n"))
            self.last_progress = progress

    def at(self, step):
        self.step = step

    def snapshot(self, since):
        with self.lock:
            return {"state": self.state, "step": self.step, "lines": self.lines[since:], "next": len(self.lines),
                    "layers": self.layers}


def run_streamed(job, cmd, **kw):
    """Run cmd, copy its output into the job log (progress lines ending in a
    bare CR become separate lines). Returns the exit code."""
    job.log("$ " + " ".join(str(c) for c in cmd))
    kw.setdefault("cwd", str(REPO))
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
    job.proc = p
    buf = b""
    while True:
        chunk = p.stdout.read1(4096) if hasattr(p.stdout, "read1") else p.stdout.read(1)
        if not chunk:
            break
        buf += chunk
        while True:
            cut = min([i for i in (buf.find(b"\n"), buf.find(b"\r")) if i >= 0], default=-1)
            if cut < 0 or (buf[cut:cut + 1] == b"\r" and cut + 1 == len(buf)):
                break  # a CR at the very end may still be followed by its LF
            progress = buf[cut:cut + 1] == b"\r" and buf[cut + 1:cut + 2] != b"\n"
            line, buf = buf[:cut], buf[cut + 1:]
            if not progress and buf[:1] == b"\n":
                buf = buf[1:]
            text = re.sub(r"\x1b\[[0-9;]*m", "", line.decode("utf-8", "replace")).strip()
            if text:
                job.log(text, progress)
    if buf.strip():
        job.log(buf.decode("utf-8", "replace"))
    p.wait()
    job.proc = None
    return p.returncode


def bin_name(keymap):
    return f"{KEYBOARD.replace('/', '_')}_{keymap}.bin"


def build_qmk(job, keymap):
    env = dict(os.environ, QMK_HOME=str(REPO))
    rc = run_streamed(job, ["qmk", "compile", "-kb", KEYBOARD, "-km", keymap], env=env)
    return rc == 0


def build_docker_bind(job, keymap):
    """Linux / macOS: bind-mount the repo; output lands in it directly. With --init,
    cancelling reaches make in the container."""
    user = [] if not hasattr(os, "getuid") else ["-u", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp"]
    rc = run_streamed(job, ["docker", "run", "--rm", "--init", "-v", f"{REPO}:/qmk_firmware", "-w", "/qmk_firmware", *user,
                            IMAGE, "make", f"{KEYBOARD}:{keymap}", "SKIP_GIT=yes"])
    return rc == 0


def git_lines(repo, *args):
    """The file names (or the one value) a git command prints, or None if it fails."""
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [f for f in re.split(r"[\0\n]", r.stdout.decode("utf-8", "replace")) if f] if r.returncode == 0 else None


def changes_since(repo, synced):
    """What differs between a copy of the repository and the repository now, for
    the note that copy was given last time: (files to copy, files to delete,
    the new note). None if git cannot tell, so that everything has to be copied."""
    head = git_lines(repo, "rev-parse", "HEAD")
    dirty = git_lines(repo, "ls-files", "-z", "-m", "-o", "--exclude-standard")
    if not head or dirty is None:
        return None
    note = {"commit": head[0], "dirty": dirty}
    try:
        # against the files as they are now, so commits, pulls and other branches count too
        changed = git_lines(repo, "diff", "-z", "--name-only", "--no-renames", "--ignore-submodules=dirty", synced["commit"], "--")
        before = synced["dirty"]  # some of these may have been put back since
    except (KeyError, TypeError):
        return None
    if changed is None:
        return None
    copy, delete = set(), set()
    for f in {*changed, *dirty, *before}:
        p = Path(repo) / f
        if p.is_dir():  # a submodule at another commit
            copy.update(q.relative_to(repo).as_posix() for q in p.rglob("*") if q.is_file() and q.name != ".git")
        else:
            (copy if p.is_file() else delete).add(f)
    return sorted(copy), sorted(delete), note


def every_file(repo):
    out = []
    for root, dirs, names in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in (".git", ".build", "__pycache__")]
        out += [Path(root, n).relative_to(repo).as_posix() for n in names]
    return out


def tar_into_volume(job, members, label, note=None):
    """Stream files from the repo into the Docker volume. The note goes last, so
    that a copy that was cut short does not count."""
    p = subprocess.Popen(["docker", "run", "--rm", "-i", "-v", f"{VOLUME}:/qmk_firmware", "-w", "/qmk_firmware",
                          IMAGE, "tar", "-xf", "-"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    n = 0
    with tarfile.open(fileobj=p.stdin, mode="w|") as tar:
        for rel in members:
            tar.add(str(REPO / rel), arcname=rel, recursive=False)
            n += 1
            if n % 2000 == 0:
                job.log(f"  {label}: {n} files ...")
        if note:
            data = json.dumps(note).encode()
            info = tarfile.TarInfo(SYNCED)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    p.stdin.close()
    out = p.stdout.read().decode("utf-8", "replace").strip()
    p.wait()
    if out:
        job.log(out)
    return p.returncode == 0


def build_docker_volume(job, keymap):
    """Windows: keep a copy of the tree in a Docker volume and sync changes."""
    in_volume = ["docker", "run", "--rm", "-i", "-v", f"{VOLUME}:/qmk_firmware", "-w", "/qmk_firmware", IMAGE]
    r = subprocess.run(in_volume + ["cat", SYNCED], capture_output=True)
    try:
        synced = json.loads(r.stdout)
    except ValueError:
        synced = None  # a new volume, or one from before it had a note
    changes = changes_since(REPO, synced)
    if changes:
        copy, delete, note = changes
        job.log(f"syncing {len(copy)} changed files into the build volume")
        if delete:
            names = "".join(f + "\0" for f in delete).encode()
            if subprocess.run(in_volume + ["xargs", "-0", "rm", "-f", "--"], input=names, capture_output=True).returncode != 0:
                job.log("could not delete old files in the build volume")
                return False
    else:
        job.log(f"copying the QMK tree into Docker volume '{VOLUME}' (a few minutes, once) ...")
        if subprocess.run(in_volume + ["find", ".", "-mindepth", "1", "-delete"], capture_output=True).returncode != 0:
            job.log("could not empty the build volume")
            return False
        head = git_lines(REPO, "rev-parse", "HEAD")
        dirty = git_lines(REPO, "ls-files", "-z", "-m", "-o", "--exclude-standard")
        copy, note = every_file(REPO), {"commit": head[0], "dirty": dirty} if head and dirty is not None else None
    if keymap_path(keymap).exists():  # whatever git thinks of it
        copy = sorted({*copy, keymap_path(keymap).relative_to(REPO).as_posix()})
    if not tar_into_volume(job, copy, "copy", note):
        return False
    if run_streamed(job, ["docker", "run", "--rm", "--init", "-v", f"{VOLUME}:/qmk_firmware", "-w", "/qmk_firmware",
                          IMAGE, "make", f"{KEYBOARD}:{keymap}", "SKIP_GIT=yes"]) != 0:
        return False
    out = subprocess.run(["docker", "run", "--rm", "-v", f"{VOLUME}:/qmk_firmware", IMAGE, "cat",
                          f"/qmk_firmware/{bin_name(keymap)}"], capture_output=True)
    if out.returncode != 0 or not out.stdout:
        job.log("could not copy the firmware out of the build volume")
        return False
    (REPO / bin_name(keymap)).write_bytes(out.stdout)
    return True


def build(job, builder, keymap):
    if builder == "prebuilt":
        try:
            layers = load_keymap(keymap, len(load_layout()))["layers"]
            image = keypad_keymap.firmware_with_layers(PREBUILT.read_bytes(), layers)
        except ValueError as e:
            job.log(f"error: {e}. That takes a build from the QMK source (util/razer_orbweaver_editor.py there).")
            return None
        out = Path(tempfile.gettempdir()) / bin_name(keymap)
        out.write_bytes(image)
        job.log(f"firmware: {PREBUILT.name} with this keymap")
        return out
    if builder == "qmk":
        ok = build_qmk(job, keymap)
    elif sys.platform == "win32":
        ok = build_docker_volume(job, keymap)
    else:
        ok = build_docker_bind(job, keymap)
    out = REPO / bin_name(keymap)
    if ok and out.exists():
        job.log(f"firmware: {out}")
        return out
    if any("overflowed" in l for l in job.lines[-40:]):
        job.log("The firmware no longer fits in the 16 KiB Razer's bootloader can write. "
                "Remove features from the keymap (or turn others off in keyboards/razer/orbweaver/stock/rules.mk).")
    return None


def job_logger(job):
    """A print() for the flasher and the keymap reader: progress lines come with end=""."""
    def log(*parts, end="\n", **_):
        job.log(" ".join(str(p) for p in parts).strip("\r"), progress=end == "")
    return log


def run_job(job, keymap, builder_pref, flash):
    try:
        job.step = "checking the build tools"
        builder, note = detect_builder(builder_pref)
        job.log(f"build tools: {builder or 'none'} ({note})")
        if not builder:
            job.state = "failed"
            return
        job.step = "building"
        fw = build(job, builder, keymap)
        if not fw or job.cancelled:
            job.log("build cancelled" if job.cancelled else "build failed")
            job.state = "failed"
            return
        if not flash:
            job.state = "done"
            job.step = "built"
            return
        job.step = "waiting for the bootloader"
        # keeps a copy of Razer's firmware first, if the keypad still has it
        razer_stock.install(fw.read_bytes(), OEM_BACKUP, job_logger(job), 300, lambda: job.cancelled, job.at)
        job.log("done")
        job.state = "done"
        job.step = "flashed"
    except keypad_keymap.FlashError as e:
        job.log(f"error: {e}")
        job.state = "failed"
        job.step = "flash failed"
    except Exception as e:  # report anything unexpected in the page instead of dying silently
        job.log(f"error: {e!r}")
        job.state = "failed"


def run_restore_job(job):
    """Razer's firmware back on, from the copy run_job kept."""
    try:
        job.step = "waiting for the bootloader"
        razer_stock.restore(OEM_BACKUP.read_bytes(), job_logger(job), 300, lambda: job.cancelled, job.at)
        job.log("done")
        job.state = "done"
        job.step = "restored"
    except (keypad_keymap.FlashError, OSError) as e:
        job.log(f"error: {e}")
        job.state = "failed"


def run_read_job(job, nkeys):
    try:
        job.step = "waiting for the bootloader"
        job.layers = validate_layers(keypad_keymap.read_keypad(job_logger(job), 300, lambda: job.cancelled), nkeys)
        job.step = "read"
        job.state = "done"
    except keypad_keymap.FlashError as e:
        job.log(f"error: {e}")
        job.state = "failed"
    except Exception as e:  # as in run_job
        job.log(f"error: {e!r}")
        job.state = "failed"


def keypad_status():
    """'qmk' | 'bootloader' | 'none', or None where there is no sysfs to ask."""
    try:
        if razer_stock.razer_present():
            return "razer"
    except Exception:
        pass  # no pyusb here: then not that either
    usb = Path("/sys/bus/usb/devices")
    if not usb.is_dir():  # Windows: ask the keypad itself
        try:
            keypad_keymap.keypad_request(0x01)
            return "qmk"
        except keypad_keymap.KeypadError:
            return "bootloader" if keypad_keymap.usbflash.bootloader_present() else "none"
    ids = set()
    for d in usb.iterdir():
        try:
            ids.add((d / "idVendor").read_text().strip() + ":" + (d / "idProduct").read_text().strip())
        except OSError:
            pass  # an interface or hub port, or unplugged just now
    return "bootloader" if "1532:110d" in ids else "qmk" if "feed:0113" in ids else "none"


stopping = threading.Event()  # set when the program ends; libusb crashes if it is still in use then


def live_states():
    """What the keypad is doing, until stopping is set: (problem, reply) whenever it changes,
    where reply is the 6 bytes of ORBWEAVER_REQ_LIVE_STATE (stock.c) or None."""
    last = 0
    while not stopping.is_set():
        problem, reply = None, None
        try:
            reply = list(keypad_keymap.keypad_request(0x01))
        except keypad_keymap.KeypadError as e:
            problem = e.problem
            if problem == "unsupported":
                yield problem, None
                return
        if (problem, reply) != last:
            last = (problem, reply)
            yield last
        else:
            yield None
        stopping.wait(1 if problem else 0.012)  # a quick tap holds a key for 30 ms or more


# --------------------------------------------------------------------------- web server

class Editor:
    def __init__(self, keymap, builder_pref, apps=None, private=False):
        """apps: util/linux/orbweaver_apps.py, for its maps. private: every
        request needs the token, which only the desktop app's window gets
        (application maps can run commands)."""
        self.apps = apps
        self.private = private or bool(apps)
        self.keymap = keymap
        self.builder_pref = builder_pref
        self.token = secrets.token_urlsafe(24)
        self.layout = load_layout()
        self.job = Job()

    def start(self, target, *args):
        self.job = Job()
        self.job.state = "running"
        threading.Thread(target=target, args=(self.job, *args), daemon=True).start()

    def cancel(self):
        self.job.cancelled = True
        proc = self.job.proc
        if proc and proc.poll() is None:
            proc.terminate()


def make_handler(ed):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self):
            # DNS rebinding guard: only answer requests addressed to this machine
            port = self.server.server_port
            return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            path, _, query = self.path.partition("?")
            if ed.private and not secrets.compare_digest(parse_qs(query).get("t", [""])[0].encode(), ed.token.encode()):
                return self._send(403, {"error": "forbidden"})
            if path == "/":
                page = PAGE.replace("__TOKEN__", ed.token).replace("__KEYMAP__", ed.keymap)
                return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/api/state":
                try:
                    km = load_keymap(ed.keymap, len(ed.layout))
                except (ValueError, OSError, json.JSONDecodeError) as e:
                    km = {"layers": [list(l) for l in DEFAULT_LAYERS], "exists": False, "error": str(e)}
                return self._send(200, {"layout": ed.layout, "keymap": ed.keymap, "km": km,
                                        "defaults": DEFAULT_LAYERS, "maxLayers": MAX_LAYERS, "platform": sys.platform})
            if path == "/api/apps" and ed.apps:
                try:
                    config, error = ed.apps.load_config(), None
                except (OSError, ValueError) as e:
                    config, error = None, f"{ed.apps.CONFIG}: {e}"
                return self._send(200, {"config": config, "error": error, "state": ed.apps.read_state(),
                                        "names": {kc: name for kc, name, _ in ed.apps.KEY_TABLE}})
            if path == "/api/live":
                return self._live()
            if path == "/api/keypad":
                return self._send(200, {"keypad": keypad_status()})
            if path == "/api/job":
                since = 0
                if "since=" in self.path:
                    try:
                        since = int(self.path.split("since=")[1].split("&")[0])
                    except ValueError:
                        pass
                return self._send(200, ed.job.snapshot(since))
            return self._send(404, {"error": "not found"})

        def _live(self):
            """Server-sent events, until the page goes away."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            sent = time.monotonic()
            try:
                for state in live_states():
                    if state:
                        self.wfile.write(b"data: " + json.dumps({"problem": state[0], "reply": state[1]}).encode() + b"\n\n")
                        sent = time.monotonic()
                    elif time.monotonic() - sent > 5:
                        self.wfile.write(b":\n\n")  # notices a page that has gone
                        sent = time.monotonic()
            except OSError:
                pass

        def do_POST(self):
            if not self._host_ok() or self.headers.get("X-Token") != ed.token:
                return self._send(403, {"error": "forbidden"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"error": "bad request"})
            path = self.path.split("?")[0]
            if path == "/api/apps" and ed.apps:
                try:
                    ed.apps.save_config(body)
                except (OSError, ValueError) as e:
                    return self._send(400, {"error": str(e)})
                return self._send(200, {"saved": True})
            if path == "/api/save" or path == "/api/build":
                try:
                    layers = validate_layers(body.get("layers"), len(ed.layout))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                p = save_keymap(ed.keymap, layers)
                if path == "/api/save":
                    return self._send(200, {"saved": str(p)})
                if ed.job.state == "running":
                    return self._send(409, {"error": "a build is already running"})
                ed.start(run_job, ed.keymap, ed.builder_pref, bool(body.get("flash", True)))
                return self._send(200, {"started": True})
            if path == "/api/send":
                # at once if the keypad can save it, else the page goes on to build and flash
                try:
                    layers = validate_layers(body.get("layers"), len(ed.layout))
                    save_keymap(ed.keymap, layers)
                    return self._send(200, {"sent": keypad_keymap.send_layers(layers), "why": None})
                except keypad_keymap.FlashError as e:
                    return self._send(502, {"error": str(e)})
                except ValueError as e:
                    return self._send(200, {"sent": False, "why": str(e)})
            if path == "/api/restore":
                if ed.job.state == "running":
                    return self._send(409, {"error": "a build is already running"})
                if not OEM_BACKUP.exists():
                    return self._send(400, {"error": "There is no copy of Razer's firmware on this computer. "
                                                     "It is kept when the app first puts QMK on a keypad."})
                ed.start(run_restore_job)
                return self._send(200, {"started": True})
            if path == "/api/read":
                if ed.job.state == "running":
                    return self._send(409, {"error": "a build is already running"})
                layers = keypad_keymap.keypad_layers()
                if layers:
                    return self._send(200, {"layers": layers})
                ed.start(run_read_job, len(ed.layout))
                return self._send(200, {"started": True})
            if path == "/api/cancel":
                ed.cancel()
                return self._send(200, {"cancelled": True})
            return self._send(404, {"error": "not found"})

    return Handler


class Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second server bind a port that is in
    # use; fail instead, so a second copy cannot share the port.
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = False  # so that server_close() waits for them

    def server_close(self):
        stopping.set()
        super().server_close()


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except AttributeError:
            pass
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--keymap", default="mine", help="keymap folder under keyboards/razer/orbweaver/stock/keymaps")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--builder", choices=["auto", "qmk", "docker"], default="auto")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args(argv)
    if not re.match(r"^[a-z0-9_]+$", args.keymap):
        ap.error("keymap names are lower case letters, digits and _")

    ed = Editor(args.keymap, args.builder)
    try:
        server = Server(("127.0.0.1", args.port), make_handler(ed))
    except OSError as e:
        print(f"cannot listen on 127.0.0.1:{args.port} ({e}); is the editor already running? Open http://127.0.0.1:{args.port}/")
        return 2
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Orbweaver keymap editor: {url}  (keymap: {keymap_path(args.keymap)})")
    print("Close this window or press Ctrl+C to stop it.", flush=True)
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()
    return 0


# --------------------------------------------------------------------------- the page

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Orbweaver Keymap</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
/* --light is the colour the keypad's three layer LEDs (blue, red, green) mix to on the layer being edited */
:root { color-scheme: light dark; --desk:#d9dde2; --panel:#eceff2; --cap:#ffffff; --edge:#b9c0c8; --ink:#1c2126; --soft:#56606b; --go:#1c2126; --go-ink:#ffffff; --bad:#b3261e;
  --shell:#191b1f; --shell-edge:#33373e; --key:#2a2d33; --key-top:#34383f; --key-soft:#8d95a0; --u:60px; --light:#6cabff; }
@media (prefers-color-scheme: dark) { :root { --desk:#343a42; --panel:#282d34; --cap:#3a414a; --edge:#505964; --ink:#eef1f4; --soft:#aab3bd; --go:#eef1f4; --go-ink:#1c2126; --bad:#ff9d94; } }
* { box-sizing:border-box; }
[hidden] { display:none !important; }
html, body { height:100%; }
body { margin:0; font:14px/1.45 system-ui, "Noto Sans", "Segoe UI", sans-serif; background:var(--desk); color:var(--ink); display:grid; grid-template-rows:auto 1fr auto; }
button, select, input { font:inherit; color:inherit; }
button { border:1px solid var(--edge); border-radius:5px; background:var(--cap); padding:6px 12px; cursor:pointer; }
button:hover:not(:disabled) { border-color:var(--ink); }
button:active:not(:disabled) { transform:translateY(1px); filter:brightness(.88); }
button:disabled { opacity:.45; cursor:default; }
:focus-visible { outline:2px solid var(--ink); outline-offset:2px; }
h2 { font-size:14px; font-weight:600; margin:22px 0 8px; }
.soft { color:var(--soft); }

header { display:flex; flex-wrap:wrap; gap:8px 20px; align-items:center; padding:10px 18px; background:var(--panel); border-bottom:1px solid var(--edge); }
#tabs { display:flex; flex-wrap:wrap; gap:2px; }
#tabs button { display:flex; align-items:center; gap:8px; border-color:transparent; background:none; }
#tabs button:hover { border-color:var(--edge); }
#tabs button[aria-pressed=true] { background:var(--cap); border-color:var(--edge); font-weight:600; }
#tabs button.live { box-shadow:inset 0 -3px 0 var(--ink); }
#mapBox { display:flex; align-items:center; gap:8px; }
select { padding:6px 9px; border:1px solid var(--edge); border-radius:5px; background:var(--cap); max-width:260px; }
textarea { font:inherit; color:inherit; width:100%; max-width:520px; min-height:130px; padding:8px 10px; border:1px solid var(--edge); border-radius:5px; background:var(--cap); resize:vertical; }
#listen { display:flex; gap:8px; align-items:center; margin-top:10px; width:fit-content; cursor:pointer; }
#listen input { width:17px; height:17px; margin:0; accent-color:var(--ink); }
dialog { width:min(460px, 92vw); padding:20px 22px; color:var(--ink); background:var(--panel); border:1px solid var(--edge); border-radius:9px; }
dialog::backdrop { background:rgba(0,0,0,.45); }
dialog h2 { margin-top:0; }
dialog .chips { margin-bottom:18px; }
.notice { margin:12px 0 0; padding:9px 12px; border-left:3px solid var(--bad); background:var(--cap); }
.leds { display:inline-flex; gap:3px; }
.leds i { width:7px; height:7px; border-radius:50%; border:1px solid var(--soft); }
.leds i.on { background:var(--c); border-color:var(--c); }
.actions { display:flex; gap:8px; margin-left:auto; align-items:center; }
.go { background:var(--go); color:var(--go-ink); border-color:var(--go); font-weight:600; }
#more { position:relative; }
#more summary { list-style:none; cursor:pointer; padding:6px 12px; border:1px solid var(--edge); border-radius:5px; background:var(--cap); }
#more summary::-webkit-details-marker { display:none; }
#more div { position:absolute; right:0; top:calc(100% + 6px); z-index:5; display:grid; min-width:220px; padding:5px; background:var(--panel); border:1px solid var(--edge); border-radius:7px; box-shadow:0 8px 24px rgba(0,0,0,.28); }
#more div button { text-align:left; border-color:transparent; background:none; }
#more div button:hover:not(:disabled) { background:var(--cap); }

main { display:grid; grid-template-columns:auto minmax(0,1fr); min-height:0; }
#pad { padding:26px 30px; overflow:auto; display:grid; align-content:safe center; }
#board { position:relative; width:calc(9.5 * var(--u)); height:calc(7.65 * var(--u)); }
#board svg { position:absolute; inset:0; width:100%; height:100%; overflow:visible; }
#board .shell { fill:var(--shell); stroke:var(--shell-edge); stroke-width:.03; }
#board .well { fill:#101114; }
.led { position:absolute; width:calc(.17 * var(--u)); height:calc(.17 * var(--u)); border-radius:50%; background:#3a3e45; }
.led.on { background:var(--c); box-shadow:0 0 calc(.2 * var(--u)) var(--c); }
.key { position:absolute; padding:0 3px; border:0; border-radius:calc(.11 * var(--u)); color:var(--light); display:grid; place-content:center; text-align:center; overflow:hidden;
  background:linear-gradient(var(--key-top), var(--key)); box-shadow:0 2px 0 #0b0c0e, inset 0 1px 0 rgba(255,255,255,.09); }
.key.dpad { border-radius:50%; }
.key:hover { background:var(--key-top); }
.key b { font-size:calc(.3 * var(--u)); font-weight:600; line-height:1.1; text-shadow:0 0 12px color-mix(in srgb, var(--light) 55%, transparent); }
.key b.mid { font-size:calc(.23 * var(--u)); }
.key b.long { font-size:calc(.185 * var(--u)); }
.key small { font-size:calc(.17 * var(--u)); color:var(--key-soft); }
.key .num { position:absolute; top:3px; left:6px; }
.key .num ~ small { margin-bottom:calc(-.12 * var(--u)); }
.key.through b { color:var(--key-soft); font-weight:400; text-shadow:none; }
.key[aria-pressed=true] { outline:2px solid #fff; outline-offset:2px; }
.key.down, .key:active:not(:disabled) { transform:translateY(2px); box-shadow:0 0 0 #0b0c0e; filter:none; }
.key.down { background:var(--light); box-shadow:0 0 calc(.35 * var(--u)) color-mix(in srgb, var(--light) 60%, transparent); }
.key.down b, .key.down small { color:#14161a; text-shadow:none; }
.key.press { outline:3px solid #fff; outline-offset:2px; animation:press 1.1s ease-in-out infinite alternate; }
@keyframes press { to { outline-color:transparent; transform:translateY(2px); } }
@media (prefers-reduced-motion: reduce) { .key.press { animation:none; } }

#side { background:var(--panel); border-left:1px solid var(--edge); padding:18px 22px 26px; overflow:hidden scroll; container-type:inline-size; }
#what { font-size:21px; font-weight:600; line-height:1.25; margin:0; }
#side h2:first-of-type { margin-top:16px; }
.chips { display:flex; flex-wrap:wrap; gap:5px; }
.chips button { padding:4px 10px; }
#side button[aria-pressed=true] { background:var(--go); color:var(--go-ink); border-color:var(--go); }
.kbd { --k:min(42px, 100cqw / 18.3); position:relative; width:calc(18.25 * var(--k)); height:calc(6.25 * var(--k)); }
.kbd button, .num-pad button { position:absolute; padding:0; font-size:calc(.34 * var(--k)); line-height:1.05; overflow:hidden; }
.kbd button.tight { font-size:calc(.27 * var(--k)); }
.num-pad { --k:36px; position:relative; width:calc(4 * var(--k)); height:calc(5 * var(--k)); }
.cols { display:flex; flex-wrap:wrap; gap:0 34px; }
.cols > div { flex:1 1 250px; }
.cols > div.fit { flex:0 0 auto; }
table { border-spacing:4px 4px; margin-left:-4px; }
th { font-weight:400; text-align:left; padding-right:10px; }
td button { padding:3px 11px; }
form { display:flex; gap:6px; }
form input { flex:1; min-width:0; max-width:300px; padding:5px 9px; border:1px solid var(--edge); border-radius:5px; background:var(--cap); }

footer { border-top:1px solid var(--edge); background:var(--panel); }
#bar { display:flex; align-items:center; gap:16px; padding:9px 18px; min-height:50px; }
#msg { flex:1; font-weight:600; }
#msg.bad { color:var(--bad); }
#plug { display:flex; align-items:center; gap:7px; }
#plug::before { content:""; width:9px; height:9px; border-radius:50%; border:2px solid var(--soft); }
#plug.in::before { background:#35b56a; border-color:#35b56a; }
#plug:empty { display:none; }
#log { margin:0; padding:10px 18px; height:200px; overflow:auto; white-space:pre-wrap; border-top:1px solid var(--edge); font:12px/1.4 ui-monospace, Consolas, monospace; }
@media (max-width:1180px) { :root { --u:50px; } }
@media (min-width:1500px) and (min-height:860px) { :root { --u:74px; } }
@media (max-width:980px) { body { display:block; } main { display:block; } #side { border-left:0; border-top:1px solid var(--edge); } #pad { padding:20px; } footer { position:sticky; bottom:0; } }
@media (max-width:560px) { :root { --u:calc((100vw - 40px) / 9.5); } }
</style></head>
<body>
<header>
  <label id="mapBox" hidden>Map <select id="map"></select></label>
  <div id="tabs" role="group" aria-label="Layer"></div>
  <span id="appNote" class="soft" hidden>Changes work right away, without flashing.</span>
  <div class="actions" id="actions">
    <button id="read">Read from keypad</button>
    <button id="save">Save</button>
    <button id="send" class="go">Send to keypad</button>
    <details id="more"><summary>More</summary><div>
      <button id="addLayer">Add a layer</button>
      <button id="delLayer">Remove the last layer</button>
      <button id="revert">Go back to the saved keymap</button>
      <button id="defaults">Start over from the defaults</button>
      <button id="import">Import a keymap.json</button>
      <button id="export">Export a keymap.json</button>
      <button id="flash">Build and flash the firmware</button>
      <button id="restore">Put Razer's firmware back</button>
      <button id="build">Build without flashing</button>
    </div></details>
    <input type="file" id="file" accept=".json,application/json" hidden>
  </div>
</header>
<main>
  <section id="pad" aria-label="Keypad"><div id="board"></div></section>
  <section id="side" aria-label="Selected key"></section>
</main>
<dialog id="add" aria-labelledby="addTitle">
  <h2 id="addTitle">Which application?</h2>
  <div class="chips" id="addList"></div>
  <form id="addForm"><input id="addId" aria-label="Window class" placeholder="or type its window class, like steam_app_570"><button>Add</button></form>
  <p class="soft">Not listed? Open the application, then come back here.</p>
  <button id="addClose">Cancel</button>
</dialog>
<footer>
  <div id="bar"><span id="plug" class="soft"></span><span id="msg" role="status"></span>
    <button id="cancel" hidden>Cancel</button><button id="logBtn" aria-expanded="false" aria-controls="log">Show log</button></div>
  <pre id="log" hidden></pre>
</footer>
<script>
const TOKEN = "__TOKEN__", $ = id => document.getElementById(id);
let S = null, layers = [], cur = 0, sel = 0, dirty = false, logNext = 0, polling = null, found = false, press = [];
let held = new Set(), liveLayer = null, liveProblem = null;  // what the keypad reports

// Application maps, only in the Linux desktop app: what /api/apps answers, and which map is
// being edited: null is the keypad's own keymap, "" the map for any application, else an application id.
let A = null, map = null;

const LED = ["#6cabff", "#ff7a6e", "#5fdc93"];  // farthest, middle, closest
const LIGHT = ["#6cabff", "#ff8a7e", "#dc9bff", "#5fdc93", "#5cdde6", "#f3d05a", "#f2f4f6", "#b4bac2"];  // what they mix to, per layer
const ledOn = (layer, i) => layer < 7 && (layer + 1 >> i & 1) === 1;

const L = {};
"ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890".split("").forEach(c => L["KC_" + c] = c);
for (let i = 1; i <= 24; i++) L["KC_F" + i] = "F" + i;
for (let i = 0; i <= 9; i++) L["KC_P" + i] = "Num " + i;
Object.assign(L, {
  KC_GRV:"`", KC_MINS:"-", KC_EQL:"=", KC_LBRC:"[", KC_RBRC:"]", KC_BSLS:"\\", KC_SCLN:";", KC_QUOT:"'", KC_COMM:",", KC_DOT:".", KC_SLSH:"/",
  KC_ESC:"Esc", KC_TAB:"Tab", KC_SPC:"Space", KC_ENT:"Enter", KC_BSPC:"Bksp", KC_DEL:"Del", KC_INS:"Ins", KC_CAPS:"Caps",
  KC_PSCR:"PrtSc", KC_SCRL:"ScrLk", KC_PAUS:"Pause", KC_APP:"Menu",
  KC_UP:"↑", KC_DOWN:"↓", KC_LEFT:"←", KC_RGHT:"→", KC_RIGHT:"→", KC_HOME:"Home", KC_END:"End", KC_PGUP:"PgUp", KC_PGDN:"PgDn",
  KC_LCTL:"Ctrl", KC_LSFT:"Shift", KC_LALT:"Alt", KC_LGUI:"Super", KC_RCTL:"R Ctrl", KC_RSFT:"R Shift", KC_RALT:"R Alt", KC_RGUI:"R Super",
  KC_PDOT:"Num .", KC_PENT:"Num Ent", KC_PPLS:"Num +", KC_PMNS:"Num −", KC_PAST:"Num *", KC_PSLS:"Num /", KC_NUM:"NumLk",
  KC_MUTE:"Mute", KC_VOLD:"Vol −", KC_VOLU:"Vol +", KC_MPLY:"Play", KC_MNXT:"Next", KC_MPRV:"Prev", KC_MSTP:"Stop",
  KC_CALC:"Calc", KC_MAIL:"Mail", KC_WHOM:"Web", KC_MYCM:"Files",
  BL_TOGG:"Light on/off", BL_UP:"Light +", BL_DOWN:"Light −", BL_BRTG:"Breathe", BL_ON:"Light on", BL_OFF:"Light off", BL_STEP:"Light step",
  KC_TRNS:"See-through", KC_NO:"Nothing", QK_BOOT:"Boot", QK_RBT:"Restart", EE_CLR:"Clear settings"
});
const MODS = { LCTL:"Ctrl", LSFT:"Shift", LALT:"Alt", LGUI:"Super", RCTL:"R Ctrl", RSFT:"R Shift", RALT:"R Alt", RGUI:"R Super" };
const VERB = { MO:["while held", "Use layer # while held"], TO:["switch", "Switch to layer #"], TG:["toggle", "Turn layer # on or off"], TT:["hold or tap", "Hold for layer #, tap 5 times to keep it on"], DF:["default", "Make layer # the base"] };

// keycode -> { k: legend, h: what holding does, say: a sentence about it }
function label(kc) {
  if (L[kc]) return { k: L[kc], say: kc === "KC_TRNS" ? "See-through" : kc === "KC_NO" ? "Does nothing" : L[kc] };
  let m;
  const hold = (tap, what, say) => ({ k: label(tap).k, h: what, say: label(tap).k + ", or " + say + " when held" });
  if ((m = kc.match(/^LT\((\d+),(.+)\)$/))) return hold(m[2], "layer " + m[1], "layer " + m[1]);
  if ((m = kc.match(/^(MO|TO|TG|TT|DF)\((\d+)\)$/))) return { k: "Layer " + m[2], h: VERB[m[1]][0], say: VERB[m[1]][1].replace("#", m[2]) };
  if ((m = kc.match(/^MT\(([A-Z_|]+),(.+)\)$/))) { const n = m[1].split("|").map(x => MODS[x.replace("MOD_", "")] || x).join("+"); return hold(m[2], n, n); }
  if ((m = kc.match(/^([LR](?:CTL|SFT|ALT|GUI))_T\((.+)\)$/))) return hold(m[2], MODS[m[1]], MODS[m[1]]);
  if ((m = kc.match(/^([LR](?:CTL|SFT|ALT|GUI))\((.+)\)$/))) { const k = MODS[m[1]] + "+" + label(m[2]).k; return { k, say: k }; }
  return { k: kc.replace(/^KC_/, ""), say: kc };
}
const tapOf = kc => { const m = kc.match(/^(?:LT\(\d+,|MT\([A-Z_|]+,|[LR](?:CTL|SFT|ALT|GUI)_T\()(.+)\)$/); return m ? m[1] : kc; };
const holdOf = kc => { const m = kc.match(/^LT\((\d+),|^([LR](?:CTL|SFT|ALT|GUI))_T\(/); return m ? m[1] || m[2] : ""; };
const canHold = tap => /^KC_/.test(tap) && L[tap] && tap !== "KC_TRNS" && tap !== "KC_NO";
const keyName = i => { const n = S.layout[i].label; return /^\d+$/.test(n) ? "Key " + n : n || "Key " + i; };

function api(path, body) {
  if (body === undefined) path += (path.includes("?") ? "&" : "?") + "t=" + TOKEN;
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json", "X-Token": TOKEN }, body: JSON.stringify(body) };
  return fetch(path, opt).then(async r => { const j = await r.json(); if (!r.ok) throw new Error(j.error || r.status); return j; });
}
function el(tag, props, ...kids) {
  const e = document.createElement(tag), { data, style, ...rest } = props || {};
  Object.assign(e, rest); Object.assign(e.style, style || {});
  for (const k in data || {}) e.setAttribute(k, data[k]);
  e.append(...kids.filter(k => k !== null)); return e;
}
function say(text, bad) { $("msg").textContent = text || ""; $("msg").className = bad ? "bad" : ""; }
function setDirty(d) { dirty = d; $("save").textContent = d ? "Save changes" : "Saved"; $("save").disabled = !d; $("revert").disabled = !d; }

function drawTabs() {
  $("tabs").replaceChildren(...layers.map((_, i) => {
    const leds = el("span", { className: "leds" });
    LED.forEach((c, n) => { const d = el("i", { className: ledOn(i, n) ? "on" : "" }); d.style.setProperty("--c", c); leds.append(d); });
    return el("button", { className: i === liveLayer ? "live" : "", onclick: () => { cur = i; draw(); }, data: { "aria-pressed": i === cur } }, leds, "Layer " + i);
  }));
  $("addLayer").disabled = layers.length >= S.maxLayers;
  $("delLayer").disabled = layers.length <= 1;
}

// x, y in key units around the layout from keyboard.json
const SHELL = '<svg viewBox="-.35 -.35 9.5 7.65" aria-hidden="true">' +
  '<path class="shell" d="M5.0 2.35 H8.1 Q9.1 2.7 9.1 4.2 V5.2 Q9.05 6.6 7.6 7.05 L5.9 7.28 Q5.2 7.3 5.1 6.6 Z"/>' +
  '<path class="shell" d="M.1 -.33 H4.85 Q5.3 -.3 5.34 .15 L5.5 2.6 Q5.5 4.1 5.25 4.3 Q4.9 4.6 2.5 4.6 Q.1 4.6 -.2 4.3 Q-.38 4.1 -.3 2 L-.28 .1 Q-.25 -.3 .1 -.33Z"/>' +
  '<rect class="well" x="-.1" y="-.1" width="5.14" height="4.14" rx=".14"/><circle class="well" cx="7.22" cy="4.72" r="1.56"/></svg>';

// ---- application maps

const mapKeys = id => id === "" ? A.config.any : A.config.apps.find(a => a.id === id).keys;
const mapName = id => id === "" ? "any application" : A.config.apps.find(a => a.id === id).name;
const arrows = s => s.replace(/\bUp$/, "↑").replace(/\bDown$/, "↓").replace(/\bLeft$/, "←").replace(/\bRight$/, "→");
function actionLabel(a) {
  if (a.keys !== undefined) return a.keys ? { k: arrows(a.keys), say: a.keys } : { k: "", h: "nothing", say: "does nothing" };
  if (a.steps) return { k: "Sequence", h: a.steps.length + (a.steps.length === 1 ? " step" : " steps"), say: "a sequence" };
  if (a.run !== undefined) return { k: "Run", h: a.run.trim().split(/\s/)[0].split("/").pop(), say: "runs " + (a.run || "nothing yet") };
  return { k: "", say: "the keypad's own key" };
}
// What key i does with the map being edited in force: [action or null, whether this map itself says so]
function actionOf(i) {
  const n = S.layout[i].label, own = mapKeys(map)[n], a = own || map !== "" && A.config.any[n] || null;
  return [a, !!own];
}
function saveApps(then) {
  api("/api/apps", A.config).then(() => say(then || "")).catch(e => {
    say(e.message, true);
    // what was not accepted must not block the next change; the text stays in its box to be corrected
    return api("/api/apps").then(r => { if (r.config) A.config = r.config; });
  });
}
function setAction(a) {
  const keys = mapKeys(map), n = S.layout[sel].label;
  if (a) keys[n] = a; else delete keys[n];
  draw(); saveApps();
}
function drawMaps() {
  $("mapBox").hidden = !A; $("tabs").hidden = $("actions").hidden = map !== null; $("appNote").hidden = map === null;
  if (!A) return;
  const opt = (value, text) => el("option", { value, textContent: text, selected: value === (map === null ? "keypad" : "app:" + map) });
  $("map").replaceChildren(opt("keypad", "On the keypad"), opt("app:", "Any application"), ...A.config.apps.map(a => opt("app:" + a.id, a.name)), opt("add", "Add an application…"));
}
function loadApps() {
  return api("/api/apps").then(r => {
    if (r.error) return say(r.error, true);
    A = r; drawMaps();
  }).catch(() => {});  // not the desktop app
}
$("map").onchange = e => {
  const v = e.target.value;
  if (v === "add") { drawMaps(); return openAdd(); }
  map = v === "keypad" ? null : v.slice(4); draw();
};
function openAdd() {
  api("/api/apps").then(r => {
    A.state = r.state;
    const have = new Set(["orbweaver-keymap", ...A.config.apps.map(a => a.id.toLowerCase())]);
    $("addList").replaceChildren(...(r.state ? r.state.seen : []).filter(a => !have.has(a.id.toLowerCase())).map(a => el("button", { title: a.id, onclick: () => addApp(a.id, a.name) }, a.name)));
    $("addId").value = ""; $("add").showModal();
  });
}
function addApp(id, name) {
  $("add").close();
  const old = A.config.apps.find(a => a.id.toLowerCase() === id.toLowerCase());
  if (!old) A.config.apps.push({ id, name, keys: {} });
  map = old ? old.id : id; draw();
  if (!old) saveApps("Added " + name + ". Pick a key and say what it does there.");
}
$("addForm").onsubmit = e => { e.preventDefault(); const v = $("addId").value.trim(); if (v) addApp(v, v); };
$("addClose").onclick = () => $("add").close();

function appsProblem() {
  const s = A.state;
  return !s ? "The background service is not running, so these maps do nothing now. Run util/linux/install.sh to start it."
    : s.problem === "old firmware" ? "The keypad needs newer firmware for this. Choose the map “On the keypad” and press “Send to keypad” once."
    : s.problem === "denied" ? "No permission to talk to the keypad. Run util/linux/install.sh again." : null;
}

let editKind = null;  // which editor is open for the selected key, before it has an action of that kind
function drawAppSide(side) {
  const n = S.layout[sel].label, own = mapKeys(map)[n], [action] = actionOf(sel), problem = appsProblem();
  const kindOf = a => !a ? "" : a.keys === "" ? "none" : Object.keys(a)[0], kind = editKind || kindOf(own);
  const inherits = map !== "" && A.config.any[n];
  const kindBtn = (k, text, go) => el("button", { onclick: () => { editKind = null; go(); }, data: { "aria-pressed": kind === k } }, text);
  const open = k => () => { editKind = k; draw(); };
  const raw = layers[0][sel], says = action && !action.keypad ? actionLabel(action).say : "same as on the keypad (" + (raw === "KC_TRNS" ? "nothing" : label(raw).say) + ")";
  const parts = [
    el("p", { id: "what" }, keyName(sel) + " in " + mapName(map) + ": " + says),
    problem ? el("p", { className: "notice" }, problem) : "",
    el("h2", {}, "What it does"),
    el("div", { className: "chips" },
      kindBtn("", inherits ? "Same as in any application" : "Same as on the keypad", () => setAction(null)),
      kindBtn("keys", "Press keys", open("keys")), kindBtn("steps", "Run a sequence", open("steps")), kindBtn("run", "Run a command", open("run")),
      kindBtn("none", "Nothing", () => setAction({ keys: "" })),
      inherits ? kindBtn("keypad", "Same as on the keypad", () => setAction({ keypad: true })) : ""),
  ];
  if (kind !== "steps" && kind !== "run") parts.splice(1, 0, listenBox());
  if (kind === "keys") {
    const all = own && own.keys ? own.keys.split(/(?<!Num )\+/) : [], MOD = ["Ctrl", "Shift", "Alt", "Super"];
    const main = all.length ? all[all.length - 1] : "", mods = all.slice(0, -1);
    const put = (ms, key) => { editKind = "keys"; if (key || ms.length) setAction({ keys: [...MOD.filter(m => ms.includes(m) && m !== key), ...ms.filter(m => !MOD.includes(m)), ...(key ? [key] : [])].join("+") }); };
    const modsOn = MOD.includes(main) ? [...mods, main] : mods, key = MOD.includes(main) ? "" : main;
    const btn = (kc, text, style) => { const name = A.names[kc]; return name ? el("button", { title: name, style, onclick: () => MOD.includes(name) ? toggle(name) : put(modsOn, name), data: { "aria-pressed": key === name || modsOn.includes(name), "aria-label": name } }, text || arrows(name)) : ""; };
    const toggle = m => { const next = modsOn.includes(m) ? modsOn.filter(x => x !== m) : [...modsOn, m]; if (!key && !next.length) { editKind = "keys"; setAction(null); } else put(next, key); };
    const row = (...codes) => el("div", { className: "chips" }, ...codes.map(c => btn(c)));
    parts.push(el("h2", {}, "Together with"), el("div", { className: "chips" }, ...MOD.map(m => el("button", { onclick: () => toggle(m), data: { "aria-pressed": modsOn.includes(m) } }, m))),
      el("h2", {}, "Key"), caps("kbd", KB, true, btn),
      el("div", { className: "cols" },
        el("div", { className: "fit" }, el("h2", {}, "Number pad"), caps("num-pad", NUM, false, btn)),
        el("div", {}, el("h2", {}, "Mouse"), row("MS_BTN1", "MS_BTN2", "MS_BTN3", "MS_BTN4", "MS_BTN5"),
          el("h2", {}, "Media and apps"), row("KC_MUTE", "KC_VOLD", "KC_VOLU", "KC_MPRV", "KC_MPLY", "KC_MNXT", "KC_MSTP", "KC_CALC", "KC_MAIL", "KC_WHOM", "KC_MYCM"),
          el("h2", {}, "More function keys"), row(...Array.from({ length: 12 }, (_, i) => "KC_F" + (i + 13))))));
  } else if (kind === "steps") {
    const t = el("textarea", { id: "steps", value: own && own.steps ? own.steps.join("\n") : "", spellcheck: false, placeholder: "Ctrl+C\nwait 100\ntype hello", data: { "aria-label": "Steps, one per line" },
      onchange: () => { const s = t.value.split("\n").map(l => l.trim()).filter(Boolean); if (s.length) setAction({ steps: s }); } });
    parts.push(el("h2", {}, "Steps"), t, el("p", { className: "soft" }, "One per line: keys to press (Ctrl+C), a pause in milliseconds (wait 100), or text (type hello). It runs once each time you press the key."));
  } else if (kind === "run") {
    const c = el("input", { id: "cmd", value: own && own.run || "", spellcheck: false, placeholder: "firefox https://example.com", data: { "aria-label": "Command" } });
    parts.push(el("h2", {}, "Command"), el("form", { onsubmit: e => { e.preventDefault(); if (c.value.trim()) setAction({ run: c.value.trim() }); } }, c, el("button", {}, "Set")));
  }
  if (map !== "") parts.push(el("h2", {}, "This map"), el("button", { onclick: () => {
    if (!confirm("Remove the map for " + mapName(map) + "?")) return;
    const name = mapName(map); A.config.apps = A.config.apps.filter(a => a.id !== map); map = null; draw(); saveApps("Removed the map for " + name + ".");
  } }, "Remove the map for " + mapName(map)));
  side.replaceChildren(...parts);
}

function drawBoard() {
  const b = $("board"), at = v => "calc(" + (v + .35) + " * var(--u))", focus = b.contains(document.activeElement);
  b.innerHTML = SHELL;
  const on = map === null ? cur : liveLayer ?? 0;  // an application map leaves the layer to the keypad
  b.style.setProperty("--light", map === null ? LIGHT[cur] : "#ffffff");
  LED.forEach((c, i) => {
    const d = el("span", { className: "led" + (ledOn(on, i) ? " on" : ""), style: { left: at(8.78), top: at(4.15 + i * .42) } });
    d.style.setProperty("--c", c); b.append(d);
  });
  S.layout.forEach((k, i) => {
    const own = (layers[on] || layers[0])[i], [action, mine] = map === null ? [null] : actionOf(i), ours = action && !action.keypad;
    const through = map === null ? own === "KC_TRNS" : !ours || !mine;
    // a see-through key shows what it falls through to; on the base layer that is nothing
    const lb = ours ? actionLabel(action) : own === "KC_TRNS" ? (on && !/^KC_(TRNS|NO)$/.test(layers[0][i]) ? label(layers[0][i]) : { k: "" }) : own === "KC_NO" ? { k: "" } : label(own);
    const size = lb.k.length > 6 ? "long" : lb.k.length > 2 ? "mid" : "";
    b.append(el("button", {
      className: "key" + (through ? " through" : "") + (/^D-pad/.test(k.label) ? " dpad" : "") + (press.includes(i) ? " press" : "") + (held.has(i) ? " down" : ""),
      title: ours ? lb.say : own, onclick: () => { sel = i; editKind = null; draw(); },
      data: { "aria-pressed": i === sel, "aria-label": keyName(i) + ": " + (ours ? lb.say : label(own).say) },
      style: { left: at(k.x), top: at(k.y), width: "calc(" + (k.w - .06) + " * var(--u))", height: "calc(" + (k.h - .06) + " * var(--u))" }
    }, /^\d+$/.test(k.label) ? el("small", { className: "num" }, k.label) : "", el("b", { className: size }, lb.k.replace(/\+(?=.)/g, "+\u200b")), lb.h ? el("small", {}, lb.h) : ""));
  });
  if (focus) b.querySelectorAll(".key")[sel].focus();
}

// the shortest way from layer 0 to each layer that keys lead to: layer -> steps
function routes() {
  const found = new Map([[0, []]]);
  for (const [l, steps] of found) layers[l].forEach((own, i) => {
    const m = (own === "KC_TRNS" ? layers[0][i] : own).match(/^(MO|TO|TG|TT|DF|LT|PDF)\((\d+)/);
    if (m && +m[2] < layers.length && !found.has(+m[2])) found.set(+m[2], [...steps, { key: i, hold: /MO|TT|LT/.test(m[1]) }]);
  });
  return found;
}

// How to reach the bootloader with the keymap being shown, or null
function bootRoute() {
  for (const [l, steps] of routes()) {
    const i = layers[l].indexOf("QK_BOOT"); if (i < 0) continue;
    const parts = [];
    [...steps, { key: i }].forEach(s => { const last = parts[parts.length - 1]; if (last && last.key === s.key) last.n++; else parts.push({ ...s, n: 1 }); });
    return parts.map(s => (s.hold ? "hold " : "press ") + keyName(s.key).replace(/^K/, "k") + ["", "", " twice", " three times", " four times", " five times", " six times", " seven times"][s.n]).join(", then ");
  }
  return null;
}

function assign(kc) { layers[cur][sel] = kc; setDirty(true); draw(); }
// a new tap key keeps what the key does when held
function pick(kc) { const h = holdOf(layers[cur][sel]); assign(h && canHold(kc) ? withHold(kc, h) : kc); }
const withHold = (tap, h) => !h ? tap : /^\d+$/.test(h) ? "LT(" + h + "," + tap + ")" : h + "_T(" + tap + ")";

// ---- setting the selected key from a press on another keyboard

const CODE = { Backquote:"GRV", Minus:"MINS", Equal:"EQL", BracketLeft:"LBRC", BracketRight:"RBRC", Backslash:"BSLS", Semicolon:"SCLN", Quote:"QUOT", Comma:"COMM",
  Period:"DOT", Slash:"SLSH", Escape:"ESC", Tab:"TAB", Space:"SPC", Enter:"ENT", Backspace:"BSPC", Delete:"DEL", Insert:"INS", CapsLock:"CAPS", PrintScreen:"PSCR",
  ScrollLock:"SCRL", Pause:"PAUS", ContextMenu:"APP", ArrowUp:"UP", ArrowDown:"DOWN", ArrowLeft:"LEFT", ArrowRight:"RGHT", Home:"HOME", End:"END", PageUp:"PGUP", PageDown:"PGDN",
  ControlLeft:"LCTL", ShiftLeft:"LSFT", AltLeft:"LALT", MetaLeft:"LGUI", ControlRight:"RCTL", ShiftRight:"RSFT", AltRight:"RALT", MetaRight:"RGUI",
  NumpadDecimal:"PDOT", NumpadEnter:"PENT", NumpadAdd:"PPLS", NumpadSubtract:"PMNS", NumpadMultiply:"PAST", NumpadDivide:"PSLS", NumLock:"NUM",
  AudioVolumeMute:"MUTE", AudioVolumeDown:"VOLD", AudioVolumeUp:"VOLU", MediaPlayPause:"MPLY", MediaTrackNext:"MNXT", MediaTrackPrevious:"MPRV", MediaStop:"MSTP" };
function codeOf(e) {  // by position on the keyboard, as the keypad's keycodes are
  const m = e.code.match(/^(?:Key([A-Z])|Digit(\d)|(F\d+)|Numpad(\d))$/);
  return m ? "KC_" + (m[1] || m[2] || m[3] || "P" + m[4]) : CODE[e.code] ? "KC_" + CODE[e.code] : null;
}
const isMod = kc => /^KC_[LR](CTL|SFT|ALT|GUI)$/.test(kc);
let listening = false, loneMod = null, lastKeypad = -1e9;  // lastKeypad: when a key of the keypad was last down
const canListen = () => listening && S && !$("add").open && !document.activeElement.matches("input:not([type=checkbox]), textarea, select") &&
  !$("steps") && !$("cmd");

function setFromKeyboard(kc, mods) {
  const key = sel, where = map, layer = cur, at = performance.now();
  // The keypad types here too, and its report can arrive a little after the key itself: wait, then see whose key it was.
  setTimeout(() => {
    if (held.size || lastKeypad > at - 60 || key !== sel || where !== map || layer !== cur) return;
    if (map === null) mods.length ? assign(mods.reduceRight((k, m) => m + "(" + k + ")", kc)) : pick(kc);
    else { editKind = null; setAction({ keys: [...mods.map(m => A.names["KC_" + m]), A.names[kc]].join("+") }); }
    say(keyName(sel) + " is set to " + (map === null ? label(layers[cur][sel]).say : actionLabel(actionOf(sel)[0]).say) + ".");
  }, 80);
}
document.addEventListener("keydown", e => {
  if (!canListen()) return;
  const kc = codeOf(e);
  e.preventDefault(); e.stopPropagation();
  if (!kc || e.repeat) return;
  if (isMod(kc)) { loneMod = kc; return; }  // set when it comes up, unless another key joins it
  loneMod = null;
  setFromKeyboard(kc, [["ctrlKey", "LCTL"], ["shiftKey", "LSFT"], ["altKey", "LALT"], ["metaKey", "LGUI"]].filter(([p]) => e[p]).map(([, m]) => m));
}, true);
document.addEventListener("keyup", e => {
  if (!canListen()) return;
  e.preventDefault(); e.stopPropagation();
  if (loneMod && codeOf(e) === loneMod) setFromKeyboard(loneMod, []);
  loneMod = null;
}, true);
function listenBox() {
  const box = el("input", { type: "checkbox", checked: listening, onchange: () => { listening = box.checked; box.blur(); drawSide(); } });
  return el("label", { id: "listen" }, box, listening ? "Press a key on another keyboard, or click one below" : "Set it by pressing a key on another keyboard");
}

const KB = [  // main block and cursor keys: keycode, width; a number is a gap
  ["KC_ESC", 1, "KC_F1", "KC_F2", "KC_F3", "KC_F4", .5, "KC_F5", "KC_F6", "KC_F7", "KC_F8", .5, "KC_F9", "KC_F10", "KC_F11", "KC_F12", .25, "KC_PSCR", "KC_SCRL", "KC_PAUS"],
  ["KC_GRV", "KC_1", "KC_2", "KC_3", "KC_4", "KC_5", "KC_6", "KC_7", "KC_8", "KC_9", "KC_0", "KC_MINS", "KC_EQL", ["KC_BSPC", 2], .25, "KC_INS", "KC_HOME", "KC_PGUP"],
  [["KC_TAB", 1.5], "KC_Q", "KC_W", "KC_E", "KC_R", "KC_T", "KC_Y", "KC_U", "KC_I", "KC_O", "KC_P", "KC_LBRC", "KC_RBRC", ["KC_BSLS", 1.5], .25, "KC_DEL", "KC_END", "KC_PGDN"],
  [["KC_CAPS", 1.75], "KC_A", "KC_S", "KC_D", "KC_F", "KC_G", "KC_H", "KC_J", "KC_K", "KC_L", "KC_SCLN", "KC_QUOT", ["KC_ENT", 2.25]],
  [["KC_LSFT", 2.25], "KC_Z", "KC_X", "KC_C", "KC_V", "KC_B", "KC_N", "KC_M", "KC_COMM", "KC_DOT", "KC_SLSH", ["KC_RSFT", 2.75], 1.25, "KC_UP"],
  [["KC_LCTL", 1.25], ["KC_LGUI", 1.25], ["KC_LALT", 1.25], ["KC_SPC", 6.25], ["KC_RALT", 1.25], ["KC_RGUI", 1.25], ["KC_APP", 1.25], ["KC_RCTL", 1.25], .25, "KC_LEFT", "KC_DOWN", "KC_RGHT"],
];
const NUM = [["KC_NUM", "KC_PSLS", "KC_PAST", "KC_PMNS"], ["KC_P7", "KC_P8", "KC_P9", ["KC_PPLS", 1, 2]], ["KC_P4", "KC_P5", "KC_P6"],
  ["KC_P1", "KC_P2", "KC_P3", ["KC_PENT", 1, 2]], [["KC_P0", 2], "KC_PDOT"]];

function pickBtn(kc, text, style) {
  return el("button", { title: kc, onclick: () => pick(kc), style, data: { "aria-pressed": tapOf(layers[cur][sel]) === kc, "aria-label": label(kc).k } }, text || label(kc).k);
}
function caps(cls, rows, gapAfterFirst, button = pickBtn) {
  const box = el("div", { className: cls });
  rows.forEach((row, r) => {
    let x = 0; const y = r + (gapAfterFirst && r ? .25 : 0);
    row.forEach(c => {
      if (typeof c === "number") { x += c; return; }
      const [kc, w = 1, h = 1] = Array.isArray(c) ? c : [c], u = v => "calc(" + v + " * var(--k))";
      const text = kc === "KC_NUM" ? "Lock" : label(kc).k.replace(/^(Num|R) /, "");
      const b = button(kc, text, { left: u(x), top: u(y), width: u(w - .08), height: u(h - .08) });
      if (w === 1 && text.length > 3) b.className = "tight";
      box.append(b);
      x += w;
    });
  });
  return box;
}
const chips = (...codes) => el("div", { className: "chips" }, ...codes.map(c => pickBtn(c)));

function drawSide() {
  const kc = layers[cur][sel], tap = tapOf(kc), hold = holdOf(kc), side = $("side"), top = side.scrollTop;
  const active = document.activeElement, back = side.contains(active) ? [...side.querySelectorAll("button, input, textarea")].indexOf(active) : -1;
  const holdBtn = (h, text) => el("button", { disabled: !canHold(tap), onclick: () => assign(withHold(tap, h)), data: { "aria-pressed": canHold(tap) && hold === h } }, text);
  const raw = el("input", { id: "raw", value: kc, spellcheck: false, data: { "aria-label": "QMK keycode" } });
  const restore = () => {
    side.scrollTop = top;
    if (back >= 0) side.querySelectorAll("button, input, textarea")[back]?.focus({ preventScroll: true });
  };
  if (map !== null) { drawAppSide(side); return restore(); }
  side.replaceChildren(
    el("p", { id: "what" }, keyName(sel) + ": " + label(kc).say), listenBox(),
    el("h2", {}, "Tap"), caps("kbd", KB, true),
    el("h2", {}, "Hold"),
    el("div", { className: "chips" }, holdBtn("", "Same as tap"), ...["LCTL", "LSFT", "LALT", "LGUI"].map(m => holdBtn(m, MODS[m])),
      ...layers.map((_, i) => i).filter(i => i !== cur).map(i => holdBtn(String(i), "Layer " + i))),
    el("div", { className: "cols" },
      el("div", {}, el("h2", {}, "Layer keys"),
        el("table", {}, ...["MO", "TO", "TG", "TT"].map(v => el("tr", {}, el("th", { scope: "row" }, { MO:"While held", TO:"Switch to", TG:"Turn on or off", TT:"Hold or tap" }[v]),
          ...layers.map((_, i) => el("td", {}, el("button", { title: VERB[v][1].replace("#", i), onclick: () => assign(v + "(" + i + ")"),
            data: { "aria-pressed": kc === v + "(" + i + ")", "aria-label": VERB[v][1].replace("#", i) } }, String(i)))))))),
      el("div", {}, el("h2", {}, "Keypad"), chips("KC_TRNS", "KC_NO", "QK_BOOT", "QK_RBT", "EE_CLR"),
        el("h2", {}, "Keypad light"), chips("BL_TOGG", "BL_DOWN", "BL_UP", "BL_BRTG", "BL_ON", "BL_OFF", "BL_STEP"))),
    el("div", { className: "cols" },
      el("div", { className: "fit" }, el("h2", {}, "Number pad"), caps("num-pad", NUM)),
      el("div", {}, el("h2", {}, "Media and apps"), chips("KC_MUTE", "KC_VOLD", "KC_VOLU", "KC_MPRV", "KC_MPLY", "KC_MNXT", "KC_MSTP", "KC_CALC", "KC_MAIL", "KC_WHOM", "KC_MYCM"),
        el("h2", {}, "More function keys"), chips(...Array.from({ length: 12 }, (_, i) => "KC_F" + (i + 13))))),
    el("h2", {}, "QMK keycode"),
    el("form", { onsubmit: e => { e.preventDefault(); const v = raw.value.replace(/\s+/g, ""); if (v) assign(v); } }, raw, el("button", {}, "Set")),
    el("p", { className: "soft" }, "For anything not shown above, such as LCTL(KC_C) for Ctrl+C."));
  restore();
}

function draw() { drawMaps(); drawTabs(); drawBoard(); drawSide(); }

// ---- build, flash, read

function busy(on) {
  ["send", "flash", "build", "read"].forEach(id => $(id).disabled = on);
  $("cancel").hidden = !on;
}
function showLog(on) { $("log").hidden = !on; $("logBtn").textContent = on ? "Hide log" : "Show log"; $("logBtn").setAttribute("aria-expanded", on); }
function setPress(keys) { if (String(keys) !== String(press)) { press = keys; drawBoard(); } }

let asked = 0, missing = false;  // when the keypad was told to start its bootloader; whether it was not there at first
let cancelled = false;
let buildNote = "";  // why a keymap that was to be sent gets built instead
let route = null;  // another way into the bootloader, if the keymap shown is what the keypad has
function poll(kind) {
  api("/api/job?since=" + logNext).then(j => {
    const log = $("log");
    if (j.lines.length) { log.textContent += j.lines.join("\n") + "\n"; log.scrollTop = log.scrollHeight; }
    logNext = j.next;
    if (j.lines.some(l => l.startsWith("Razer bootloader found"))) found = true;
    if (!asked && j.lines.some(l => l.startsWith("asked the keypad"))) asked = performance.now();
    if (j.lines.some(l => l.startsWith("waiting up to"))) missing = true;
    if (j.state === "running") {
      if (j.step === "backing up Razer's firmware") return say("Keeping a copy of Razer's firmware first, so it can go back on later. This takes a minute or two; leave the keypad plugged in.");
      if (j.step === "flashing") return say("Flashing. Leave the keypad plugged in.");
      if (j.step !== "waiting for the bootloader") return say(buildNote + "Building the firmware. This takes about half a minute.");
      const waiting = !found && (!missing || asked && performance.now() - asked < 8000);  // it takes about a second
      setPress(found || waiting ? [] : [0]);
      if (found) say(kind === "read" ? "Reading. Leave the keypad plugged in." : "Flashing. Leave the keypad plugged in.");
      else if (waiting) say(asked ? "Putting the keypad in flashing mode." : "Looking for the keypad.");
      else say("Unplug the keypad, hold key 01 (top left) and plug it back in." + (route ? " Or, " + route + "." : ""));
      return;
    }
    clearInterval(polling); polling = null; busy(false); setPress([]);
    if (j.state === "done" && kind === "read") showRead(j.layers);
    else if (j.state === "done") say(kind === "restore" ? "Razer's firmware is back, with its factory settings." : kind === "flash" ? "Flashed. The keypad is restarting with this keymap." : "Built. The firmware is ready to flash.");
    else if (cancelled) say(found && kind === "flash" ? "Cancelled. Unplug the keypad and plug it back in if it does not work again by itself." : "Cancelled.");
    else { const why = log.textContent.match(/^error: (.*)$/m); say(why ? why[1] : kind === "read" ? "The keymap could not be read. The log says why." : "That did not work. The log says why.", true); showLog(true); }
  }).catch(e => { clearInterval(polling); polling = null; busy(false); setPress([]); say("Lost contact with the editor program: " + e.message, true); });
}

function showRead(read) {
  const same = JSON.stringify(read) === JSON.stringify(layers);
  layers = read; cur = Math.min(cur, layers.length - 1);
  if (!same) setDirty(true);
  draw(); say(same ? "The keypad has this same keymap." : "This is the keymap on your keypad. Save to keep it.");
}

function send() {
  busy(true); $("cancel").hidden = true; say("Sending.");
  api("/api/send", { layers }).then(r => {
    setDirty(false); busy(false);
    if (r.sent) return say("Sent. The keypad uses this keymap now.");
    buildNote = r.why ? "This keymap needs a build: " + r.why + ". " : "";
    start("flash");
  }).catch(e => { busy(false); say(e.message, true); });
}

function start(kind) {
  $("more").open = false; $("log").textContent = ""; logNext = 0; found = missing = cancelled = false; asked = 0; busy(true);
  const r = bootRoute(); route = r && "if this keymap is already on it, " + r;
  say(kind === "read" ? "Looking for the keypad." : "Saving and building.");
  (kind === "read" ? api("/api/read", {}) : kind === "restore" ? api("/api/restore", {}) : api("/api/build", { layers, flash: kind === "flash" }))
    .then(r => {
      if (r.layers) { busy(false); return showRead(r.layers); }
      if (kind !== "read") setDirty(false);
      polling = setInterval(() => poll(kind), 600);
    })
    .catch(e => { say(e.message, true); busy(false); });
}

// The keypad's reply: active layers as a bit mask, then the held keys per matrix row.
// The page follows the keypad when its layer changes; in between you can look at any layer.
function live(e) {
  const { problem, reply } = JSON.parse(e.data), was = liveLayer;
  liveProblem = problem;
  held = new Set(reply ? S.layout.map((_, i) => i).filter(i => { const [r, c] = S.layout[i].matrix; return reply[1 + r] >> c & 1; }) : []);
  if (held.size) lastKeypad = performance.now();
  liveLayer = reply ? 31 - Math.clz32(reply[0] | 1) : null;
  if (liveLayer === was || map !== null && $("side").contains(document.activeElement)) $("board").querySelectorAll(".key").forEach((k, i) => k.classList.toggle("down", held.has(i)));
  else {
    if (liveLayer !== null && liveLayer < layers.length) cur = liveLayer;
    draw();
  }
  checkPlug();
}
let stream = null;
function watch() {  // only while the window can be seen
  if (document.hidden) { if (stream) stream.close(); stream = null; }
  else if (!stream) { stream = new EventSource("/api/live?t=" + TOKEN); stream.onmessage = live; }
}
document.addEventListener("visibilitychange", watch);
// The keypad types into this page as well: without this its Space would press the button you last clicked.
document.addEventListener("click", e => { if (e.detail && document.activeElement.matches("button, summary")) document.activeElement.blur(); });

function usedMap() {
  const s = A && A.state, app = s && !s.problem && A.config.apps.find(a => a.id.toLowerCase() === s.app.toLowerCase());
  return app ? ", using the map for " + app.name : "";
}

function checkPlug() {
  api("/api/keypad").then(r => {
    $("plug").textContent = { qmk: { "old firmware": "Keypad connected. Press “Send to keypad” once to see key presses here.", denied: "Keypad connected. Run util/linux/install.sh again to see key presses here." }[liveProblem] || "Keypad connected" + (liveLayer === null ? "" : ", on layer " + liveLayer) + usedMap(), razer: "Keypad with Razer's firmware. Flashing puts QMK on and keeps a copy of Razer's first.", bootloader: "Keypad ready to flash", none: "Keypad not connected" }[r.keypad] || "";
    $("plug").className = r.keypad === "none" ? "soft" : "soft in";
  }).catch(() => {});
  if (A) api("/api/apps").then(r => {
    const before = A && appsProblem(); A.state = r.state;
    if (map !== null && appsProblem() !== before && !$("side").contains(document.activeElement)) draw();
  }).catch(() => {});
}

function load() {
  return api("/api/state").then(s => {
    S = s; layers = s.km.layers.map(l => l.slice()); cur = Math.min(cur, layers.length - 1); setDirty(false);
    if (s.platform === "win32") { L.KC_LGUI = MODS.LGUI = "Win"; L.KC_RGUI = MODS.RGUI = "R Win"; }
    if (s.km.error) say("Could not read the keymap file (" + s.km.error + "). These are the defaults.", true);
    else if (!s.km.exists) say("New keymap, starting from the defaults.");
    draw();
  });
}

const menu = (id, fn) => $(id).onclick = () => { $("more").open = false; fn(); };
const replace = ls => { layers = ls; cur = 0; setDirty(true); draw(); };
$("save").onclick = () => api("/api/save", { layers }).then(() => { setDirty(false); say("Saved on this computer. Send it to use it on the keypad."); }).catch(e => say(e.message, true));
$("read").onclick = () => { if (!dirty || confirm("Reading replaces your unsaved changes. Continue?")) start("read"); };
$("send").onclick = send;
$("cancel").onclick = () => { cancelled = true; api("/api/cancel", {}); };
$("logBtn").onclick = () => showLog($("log").hidden);
menu("flash", () => { buildNote = ""; start("flash"); });
menu("restore", () => { if (confirm("Put Razer's firmware back on the keypad? QMK and your keymap come off it; this app keeps your keymap.")) start("restore"); });
menu("build", () => { buildNote = ""; start("build"); });
menu("revert", () => { if (confirm("Throw away your unsaved changes?")) load(); });
menu("defaults", () => { if (confirm("Replace every layer with the default keymap?")) replace(S.defaults.map(l => l.slice())); });
menu("addLayer", () => { layers.push(Array(S.layout.length).fill("KC_TRNS")); cur = layers.length - 1; setDirty(true); draw(); });
menu("delLayer", () => { if (confirm("Remove layer " + (layers.length - 1) + "?")) { layers.pop(); cur = Math.min(cur, layers.length - 1); setDirty(true); draw(); } });
menu("export", () => {
  const blob = new Blob([JSON.stringify({ version: 1, keyboard: "razer/orbweaver/stock", keymap: "__KEYMAP__", layout: "LAYOUT", layers }, null, 4)], { type: "application/json" });
  el("a", { href: URL.createObjectURL(blob), download: "orbweaver___KEYMAP__.json" }).click();
});
menu("import", () => $("file").click());
$("file").onchange = e => {
  const f = e.target.files[0]; if (!f) return;
  f.text().then(t => {
    const ls = JSON.parse(t).layers;
    if (!Array.isArray(ls) || !ls.length || ls.some(l => !Array.isArray(l) || l.length !== S.layout.length)) throw new Error("it needs " + S.layout.length + " keys on every layer");
    replace(ls.slice(0, S.maxLayers).map(l => l.map(String))); say("Imported " + f.name + ". Save to keep it.");
  }).catch(err => say("Could not import " + f.name + ": " + err.message, true));
  e.target.value = "";
};
document.addEventListener("click", e => { if (!$("more").contains(e.target)) $("more").open = false; });
document.addEventListener("keydown", e => { if (e.key === "Escape") $("more").open = false; });
// what would be lost by closing now; the desktop app asks this too
function closeWarning() {
  return polling ? "The keypad is being built for, read or flashed. Stop that and quit?" : dirty ? "Quit without saving your changes?" : "";
}
window.addEventListener("beforeunload", e => { if (closeWarning()) { e.preventDefault(); e.returnValue = ""; } });
load().then(() => { return loadApps(); }).then(() => { checkPlug(); setInterval(checkPlug, 2000); watch(); }).catch(e => say("Could not load: " + e.message, true));
</script>
</body></html>
"""

if __name__ == "__main__":
    sys.exit(main())
