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
Flashing goes through util/razer_orbweaver_usb_flash.py: on Windows it uses
Razer's WinUSB driver (installed with Synapse), on Linux pyusb plus
util/udev/50-razer-orbweaver.rules. Reading goes through
util/razer_orbweaver_read_keymap.py and needs the same.

usage: python util/razer_orbweaver_editor.py [--keymap mine] [--port 8765]
                                             [--builder auto|qmk|docker] [--no-browser]
"""

import argparse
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

REPO = Path(__file__).resolve().parents[1]
KEYBOARD = "razer/orbweaver/stock"
KB_DIR = REPO / "keyboards" / "razer" / "orbweaver" / "stock"
FLASHER = REPO / "util" / "razer_orbweaver_usb_flash.py"
READER = REPO / "util" / "razer_orbweaver_read_keymap.py"
IMAGE = "ghcr.io/qmk/qmk_cli"
VOLUME = "qmk_orbweaver"  # Windows: building in a Docker volume is far faster than a bind mount
MAX_LAYERS = 8  # LAYER_STATE_8BIT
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
    return KB_DIR / "keymaps" / name / "keymap.json"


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
    """('qmk' | 'docker' | None, explanation)"""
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
    """Linux / macOS: bind-mount the repo; output lands in it directly."""
    user = [] if not hasattr(os, "getuid") else ["-u", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp"]
    rc = run_streamed(job, ["docker", "run", "--rm", "-v", f"{REPO}:/qmk_firmware", "-w", "/qmk_firmware", *user,
                            IMAGE, "make", f"{KEYBOARD}:{keymap}", "SKIP_GIT=yes"])
    return rc == 0


def repo_files_for_sync():
    """Files in this fork that differ from what a plain QMK checkout has: the
    ones git sees as modified or untracked."""
    try:
        r = subprocess.run(["git", "-C", str(REPO), "ls-files", "-m", "-o", "--exclude-standard"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            return [f for f in r.stdout.splitlines() if f and (REPO / f).is_file()]
    except OSError:
        pass
    roots = ["keyboards/razer", "platforms", "builddefs", "data", "lib/python/qmk", "util"]
    return [str(p.relative_to(REPO)).replace("\\", "/") for r in roots for p in (REPO / r).rglob("*") if p.is_file()]


def tar_into_volume(job, members, label):
    """Stream files from the repo into the Docker volume."""
    p = subprocess.Popen(["docker", "run", "--rm", "-i", "-v", f"{VOLUME}:/qmk_firmware", "-w", "/qmk_firmware",
                          IMAGE, "tar", "-xf", "-"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    n = 0
    with tarfile.open(fileobj=p.stdin, mode="w|") as tar:
        for rel in members:
            tar.add(str(REPO / rel), arcname=rel, recursive=False)
            n += 1
            if n % 2000 == 0:
                job.log(f"  {label}: {n} files ...")
    p.stdin.close()
    out = p.stdout.read().decode("utf-8", "replace").strip()
    p.wait()
    if out:
        job.log(out)
    return p.returncode == 0


def build_docker_volume(job, keymap):
    """Windows: keep a copy of the tree in a Docker volume and sync changes."""
    have = subprocess.run(["docker", "run", "--rm", "-v", f"{VOLUME}:/q", IMAGE, "test", "-f", "/q/Makefile"],
                          capture_output=True).returncode == 0
    if not have:
        job.log(f"first build: copying the QMK tree into Docker volume '{VOLUME}' (a few minutes, once) ...")
        files = []
        for root, dirs, names in os.walk(REPO):
            dirs[:] = [d for d in dirs if d not in (".git", ".build", "__pycache__")]
            for n in names:
                files.append(os.path.relpath(os.path.join(root, n), REPO).replace("\\", "/"))
        if not tar_into_volume(job, files, "copy"):
            return False
    changed = repo_files_for_sync()
    km_dir = f"keyboards/razer/orbweaver/stock/keymaps/{keymap}/keymap.json"
    if km_dir not in changed:
        changed.append(km_dir)
    job.log(f"syncing {len(changed)} changed files into the build volume")
    if not tar_into_volume(job, changed, "sync"):
        return False
    if run_streamed(job, ["docker", "run", "--rm", "-v", f"{VOLUME}:/qmk_firmware", "-w", "/qmk_firmware",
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
    if builder == "qmk":
        ok = build_qmk(job, keymap)
    elif sys.platform == "win32":
        ok = build_docker_volume(job, keymap)
    else:
        ok = build_docker_bind(job, keymap)
    out = REPO / bin_name(keymap)
    if ok and out.exists():
        job.log(f"firmware: {out} ({out.stat().st_size} bytes of 16384)")
        return out
    if any("overflowed" in l for l in job.lines[-40:]):
        job.log("The firmware no longer fits in the 16 KiB Razer's bootloader can write. "
                "Remove features from the keymap (or turn others off in keyboards/razer/orbweaver/stock/rules.mk).")
    return None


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
        rc = run_streamed(job, [sys.executable, "-u", str(FLASHER), str(fw), "--wait", "300"])
        job.state = "done" if rc == 0 and not job.cancelled else "failed"
        job.step = "flashed" if job.state == "done" else "flash failed"
    except Exception as e:  # report anything unexpected in the page instead of dying silently
        job.log(f"error: {e!r}")
        job.state = "failed"


def run_read_job(job, nkeys):
    try:
        job.step = "waiting for the bootloader"
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "keymap.json"
            rc = run_streamed(job, [sys.executable, "-u", str(READER), "-o", str(out), "--wait", "300"])
            if rc == 0 and not job.cancelled:
                job.layers = validate_layers(json.loads(out.read_text(encoding="utf-8"))["layers"], nkeys)
        job.step = "read" if job.layers else "read failed"
        job.state = "done" if job.layers else "failed"
    except Exception as e:  # as in run_job
        job.log(f"error: {e!r}")
        job.state = "failed"


def keypad_status():
    """'qmk' | 'bootloader' | 'none', or None where there is no sysfs to ask."""
    usb = Path("/sys/bus/usb/devices")
    if not usb.is_dir():
        return None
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
    if sys.platform == "win32":  # the keyboard's own driver does not pass vendor requests on
        yield "unsupported", None
        return
    try:
        import usb.core
    except ImportError:
        yield "unsupported", None
        return
    dev, last = None, 0
    while not stopping.is_set():
        problem, reply = None, None
        try:
            dev = dev or usb.core.find(idVendor=0xFEED, idProduct=0x0113)
            if dev:
                reply = list(dev.ctrl_transfer(0xC0, 0x01, 0, 0, 6, timeout=500))
            else:
                problem = "unplugged"
        except usb.core.NoBackendError:
            yield "unsupported", None
            return
        except usb.core.USBError as e:
            # 13: no permission, 32: the request was refused, so older firmware; else it was unplugged
            problem, dev = {13: "denied", 32: "old firmware"}.get(e.errno, "unplugged"), None
        if (problem, reply) != last:
            last = (problem, reply)
            yield last
        else:
            yield None
        stopping.wait(1 if problem else 0.012)  # a quick tap holds a key for 30 ms or more


# --------------------------------------------------------------------------- web server

class Editor:
    def __init__(self, keymap, builder_pref):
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
            path = self.path.split("?")[0]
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
            if path == "/api/read":
                if ed.job.state == "running":
                    return self._send(409, {"error": "a build is already running"})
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
form input { flex:1; max-width:300px; padding:5px 9px; border:1px solid var(--edge); border-radius:5px; background:var(--cap); }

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
  <div id="tabs" role="group" aria-label="Layer"></div>
  <div class="actions">
    <button id="read">Read from keypad</button>
    <button id="save">Save</button>
    <button id="flash" class="go">Flash to keypad</button>
    <details id="more"><summary>More</summary><div>
      <button id="addLayer">Add a layer</button>
      <button id="delLayer">Remove the last layer</button>
      <button id="revert">Go back to the saved keymap</button>
      <button id="defaults">Start over from the defaults</button>
      <button id="import">Import a keymap.json</button>
      <button id="export">Export a keymap.json</button>
      <button id="build">Build without flashing</button>
    </div></details>
    <input type="file" id="file" accept=".json,application/json" hidden>
  </div>
</header>
<main>
  <section id="pad" aria-label="Keypad"><div id="board"></div></section>
  <section id="side" aria-label="Selected key"></section>
</main>
<footer>
  <div id="bar"><span id="plug" class="soft"></span><span id="msg" role="status"></span>
    <button id="cancel" hidden>Cancel</button><button id="logBtn" aria-expanded="false" aria-controls="log">Show log</button></div>
  <pre id="log" hidden></pre>
</footer>
<script>
const TOKEN = "__TOKEN__", $ = id => document.getElementById(id);
let S = null, layers = [], cur = 0, sel = 0, dirty = false, logNext = 0, polling = null, found = false, press = [];
let held = new Set(), liveLayer = null, liveProblem = null;  // what the keypad reports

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

function drawBoard() {
  const b = $("board"), at = v => "calc(" + (v + .35) + " * var(--u))", focus = b.contains(document.activeElement);
  b.innerHTML = SHELL;
  b.style.setProperty("--light", LIGHT[cur]);
  LED.forEach((c, i) => {
    const d = el("span", { className: "led" + (ledOn(cur, i) ? " on" : ""), style: { left: at(8.78), top: at(4.15 + i * .42) } });
    d.style.setProperty("--c", c); b.append(d);
  });
  S.layout.forEach((k, i) => {
    const own = layers[cur][i], through = own === "KC_TRNS";
    // a see-through key shows what it falls through to; on the base layer that is nothing
    const lb = through ? (cur && !/^KC_(TRNS|NO)$/.test(layers[0][i]) ? label(layers[0][i]) : { k: "" }) : own === "KC_NO" ? { k: "" } : label(own);
    const size = lb.k.length > 6 ? "long" : lb.k.length > 2 ? "mid" : "";
    b.append(el("button", {
      className: "key" + (through ? " through" : "") + (/^D-pad/.test(k.label) ? " dpad" : "") + (press.includes(i) ? " press" : "") + (held.has(i) ? " down" : ""),
      title: own, onclick: () => { sel = i; draw(); },
      data: { "aria-pressed": i === sel, "aria-label": keyName(i) + ": " + label(own).say },
      style: { left: at(k.x), top: at(k.y), width: "calc(" + (k.w - .06) + " * var(--u))", height: "calc(" + (k.h - .06) + " * var(--u))" }
    }, /^\d+$/.test(k.label) ? el("small", { className: "num" }, k.label) : "", el("b", { className: size }, lb.k), lb.h ? el("small", {}, lb.h) : ""));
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
function caps(cls, rows, gapAfterFirst) {
  const box = el("div", { className: cls });
  rows.forEach((row, r) => {
    let x = 0; const y = r + (gapAfterFirst && r ? .25 : 0);
    row.forEach(c => {
      if (typeof c === "number") { x += c; return; }
      const [kc, w = 1, h = 1] = Array.isArray(c) ? c : [c], u = v => "calc(" + v + " * var(--k))";
      const text = kc === "KC_NUM" ? "Lock" : label(kc).k.replace(/^(Num|R) /, "");
      const b = pickBtn(kc, text, { left: u(x), top: u(y), width: u(w - .08), height: u(h - .08) });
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
  const active = document.activeElement, back = side.contains(active) ? [...side.querySelectorAll("button, input")].indexOf(active) : -1;
  const holdBtn = (h, text) => el("button", { disabled: !canHold(tap), onclick: () => assign(withHold(tap, h)), data: { "aria-pressed": canHold(tap) && hold === h } }, text);
  const raw = el("input", { id: "raw", value: kc, spellcheck: false, data: { "aria-label": "QMK keycode" } });
  side.replaceChildren(
    el("p", { id: "what" }, keyName(sel) + ": " + label(kc).say),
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
  side.scrollTop = top;
  if (back >= 0) side.querySelectorAll("button, input")[back]?.focus({ preventScroll: true });
}

function draw() { drawTabs(); drawBoard(); drawSide(); }

// ---- build, flash, read

function busy(on) {
  ["flash", "build", "read"].forEach(id => $(id).disabled = on);
  $("cancel").hidden = !on;
}
function showLog(on) { $("log").hidden = !on; $("logBtn").textContent = on ? "Hide log" : "Show log"; $("logBtn").setAttribute("aria-expanded", on); }
function setPress(keys) { if (String(keys) !== String(press)) { press = keys; drawBoard(); } }

let route = null;  // another way into the bootloader, if the keymap shown is what the keypad has
function poll(kind) {
  api("/api/job?since=" + logNext).then(j => {
    const log = $("log");
    if (j.lines.length) { log.textContent += j.lines.join("\n") + "\n"; log.scrollTop = log.scrollHeight; }
    logNext = j.next;
    if (j.lines.some(l => l.startsWith("Razer bootloader found"))) found = true;
    if (j.state === "running") {
      if (j.step !== "waiting for the bootloader") return say("Building the firmware. This takes about half a minute.");
      setPress(found ? [] : [0]);
      if (found) say(kind === "read" ? "Reading. Leave the keypad plugged in." : "Flashing. Leave the keypad plugged in.");
      else say("Unplug the keypad, hold key 01 (top left) and plug it back in." + (route ? " Or, " + route + "." : ""));
      return;
    }
    clearInterval(polling); polling = null; busy(false); setPress([]);
    if (j.state === "done" && kind === "read") {
      const same = JSON.stringify(j.layers) === JSON.stringify(layers);
      layers = j.layers; cur = Math.min(cur, layers.length - 1);
      if (!same) setDirty(true);
      draw(); say(same ? "The keypad has this same keymap." : "This is the keymap on your keypad. Save to keep it.");
    } else if (j.state === "done") say(kind === "flash" ? "Flashed. The keypad is restarting with this keymap." : "Built. The firmware is ready to flash.");
    else { const why = log.textContent.match(/^error: (.*)$/m); say(why ? why[1] : kind === "read" ? "The keymap could not be read. The log says why." : "That did not work. The log says why.", true); showLog(true); }
  }).catch(e => { clearInterval(polling); polling = null; busy(false); setPress([]); say("Lost contact with the editor program: " + e.message, true); });
}

function start(kind) {
  $("more").open = false; $("log").textContent = ""; logNext = 0; found = false; busy(true);
  const r = bootRoute(); route = r && "if this keymap is already on it, " + r;
  say(kind === "read" ? "Looking for the keypad." : "Saving and building.");
  (kind === "read" ? api("/api/read", {}) : api("/api/build", { layers, flash: kind === "flash" }))
    .then(() => { if (kind !== "read") setDirty(false); polling = setInterval(() => poll(kind), 600); })
    .catch(e => { say(e.message, true); busy(false); });
}

// The keypad's reply: active layers as a bit mask, then the held keys per matrix row.
// The page follows the keypad when its layer changes; in between you can look at any layer.
function live(e) {
  const { problem, reply } = JSON.parse(e.data), was = liveLayer;
  liveProblem = problem;
  held = new Set(reply ? S.layout.map((_, i) => i).filter(i => { const [r, c] = S.layout[i].matrix; return reply[1 + r] >> c & 1; }) : []);
  liveLayer = reply ? 31 - Math.clz32(reply[0] | 1) : null;
  if (liveLayer === was) $("board").querySelectorAll(".key").forEach((k, i) => k.classList.toggle("down", held.has(i)));
  else {
    if (liveLayer !== null && liveLayer < layers.length) cur = liveLayer;
    draw();
  }
  checkPlug();
}
let stream = null;
function watch() {  // only while the window can be seen
  if (document.hidden) { if (stream) stream.close(); stream = null; }
  else if (!stream) { stream = new EventSource("/api/live"); stream.onmessage = live; }
}
document.addEventListener("visibilitychange", watch);
// The keypad types into this page as well: without this its Space would press the button you last clicked.
document.addEventListener("click", e => { if (e.detail && document.activeElement.matches("button, summary")) document.activeElement.blur(); });

function checkPlug() {
  api("/api/keypad").then(r => {
    $("plug").textContent = { qmk: { "old firmware": "Keypad connected. Flash it once to see key presses here.", denied: "Keypad connected. Run util/linux/install.sh again to see key presses here." }[liveProblem] || "Keypad connected" + (liveLayer === null ? "" : ", on layer " + liveLayer), bootloader: "Keypad ready to flash", none: "Keypad not connected" }[r.keypad] || "";
    $("plug").className = r.keypad === "none" ? "soft" : "soft in";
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
$("save").onclick = () => api("/api/save", { layers }).then(() => { setDirty(false); say("Saved. Flash it to use it on the keypad."); }).catch(e => say(e.message, true));
$("read").onclick = () => { if (!dirty || confirm("Reading replaces your unsaved changes. Continue?")) start("read"); };
$("flash").onclick = () => start("flash");
$("cancel").onclick = () => api("/api/cancel", {});
$("logBtn").onclick = () => showLog($("log").hidden);
menu("build", () => start("build"));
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
load().then(() => { checkPlug(); setInterval(checkPlug, 2000); watch(); }).catch(e => say("Could not load: " + e.message, true));
</script>
</body></html>
"""

if __name__ == "__main__":
    sys.exit(main())
