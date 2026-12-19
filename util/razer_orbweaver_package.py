#!/usr/bin/env python3
"""Package the Orbweaver Keymap app (util/razer_orbweaver_app.py) for the system
this runs on, with PyInstaller: Linux gives a .tar.gz, Windows a .zip. The same
script on both, so the two match; MANIFEST.txt in each lists the checksums of
what they share, the firmware included.

    pip install PySide6 pyinstaller (and pyusb on Linux)
    python util/razer_orbweaver_package.py razer_orbweaver_stock_default.bin
"""

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NAME = "OrbweaverKeymap"
# what the app needs from the repository, where it finds it in the package
DATA = [
    ("keyboards/razer/orbweaver/stock/keyboard.json", "keyboards/razer/orbweaver/stock"),
    ("quantum/keycodes.h", "quantum"),
    ("util/windows/orbweaver_keymap.ico", "util/windows"),
]
SOURCES = ["util/razer_orbweaver_app.py", "util/razer_orbweaver_editor.py", "util/razer_orbweaver_keymap.py", "util/razer_orbweaver_stock.py",
           "util/razer_orbweaver_usb_flash.py", "util/linux/orbweaver_apps.py"]


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main(firmware):
    firmware = Path(firmware).resolve()
    linux = sys.platform.startswith("linux")
    work = REPO / ".build" / "package"
    shutil.rmtree(work, ignore_errors=True)
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--windowed", "--name", NAME,
           "--icon", str(REPO / "util/windows/orbweaver_keymap.ico"),
           "--paths", str(REPO / "util"), "--paths", str(REPO / "util/linux"),
           "--distpath", str(work / "dist"), "--workpath", str(work / "build"), "--specpath", str(work),
           "--add-data", f"{firmware}{os.pathsep}firmware"]
    for src, dest in DATA:
        cmd += ["--add-data", f"{REPO / src}{os.pathsep}{dest}"]
    if linux:
        cmd += ["--hidden-import", "orbweaver_apps"]
    subprocess.run(cmd + [str(REPO / "util/razer_orbweaver_app.py")], check=True)
    app = work / "dist" / NAME
    if firmware.name != "razer_orbweaver_stock_default.bin":  # the name the app looks for
        (app / "_internal/firmware" / firmware.name).rename(app / "_internal/firmware/razer_orbweaver_stock_default.bin")
    if linux:
        # PyInstaller takes these from the build machine (Ubuntu 22.04). The system's
        # own are newer and match its graphics drivers; these made OpenGL fail on Fedora.
        for lib in ("libstdc++.so.6", "libgcc_s.so.1", "libgbm.so.1"):
            (app / "_internal" / lib).unlink(missing_ok=True)
        shutil.copy(REPO / "util/linux/install.sh", app)
        shutil.copy(REPO / "util/udev/50-razer-orbweaver.rules", app)

    version = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    lines = [f"version {version}", f"firmware {sha(firmware)}"]
    lines += [f"{src} {sha(REPO / src)}" for src, _ in DATA] + [f"{src} {sha(REPO / src)}" for src in SOURCES]
    (app / "MANIFEST.txt").write_text("\n".join(lines) + "\n")

    out = REPO / f"{NAME}-{'linux' if linux else 'windows'}-{version}"
    if linux:
        with tarfile.open(f"{out}.tar.gz", "w:gz") as tar:
            tar.add(app, arcname=NAME)
        print(f"{out}.tar.gz")
    else:
        print(shutil.make_archive(str(out), "zip", app.parent, NAME))


if __name__ == "__main__":
    main(sys.argv[1])
