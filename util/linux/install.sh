#!/bin/sh
# Adds "Orbweaver Keymap" to the application menu of the current user, and
# (with sudo, only if it is not there yet) the udev rule that lets you flash
# the keypad without root. The app runs from this repository, so keep it.
#
#   util/linux/install.sh
#   util/linux/install.sh --uninstall
set -eu
repo=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
data=${XDG_DATA_HOME:-$HOME/.local/share}
desktop=$data/applications/orbweaver-keymap.desktop
icon=$data/icons/hicolor/256x256/apps/orbweaver-keymap.png
rule=/etc/udev/rules.d/50-razer-orbweaver.rules

if [ "${1:-}" = --uninstall ]; then
    rm -f "$desktop" "$icon"
    if [ -e "$rule" ]; then sudo rm "$rule"; fi
    echo "Removed. Your keymap and this repository are still here."
    exit 0
fi

missing=
python3 -c 'import PySide6.QtWebEngineWidgets' 2>/dev/null || missing="$missing PySide6-with-QtWebEngine"
python3 -c 'import usb.core' 2>/dev/null || missing="$missing pyusb"
command -v docker >/dev/null || { command -v qmk >/dev/null && command -v arm-none-eabi-gcc >/dev/null; } ||
    missing="$missing docker-or-the-QMK-CLI"
if [ -n "$missing" ]; then
    echo "Install these first:$missing"
    echo "  Fedora:  sudo dnf install python3-pyside6 python3-pyusb"
    echo "  Others:  your distribution's packages, or pip install PySide6 pyusb"
    exit 1
fi

# the libraries this firmware is built from
git -C "$repo" submodule update --init --depth 1 lib/chibios lib/chibios-contrib lib/printf lib/lufa

mkdir -p "$(dirname "$desktop")" "$(dirname "$icon")"
# the largest image in the Windows .ico is a 256 px PNG
python3 - "$repo/util/windows/orbweaver_keymap.ico" "$icon" <<'PY'
import sys
ico = open(sys.argv[1], "rb").read()
open(sys.argv[2], "wb").write(ico[ico.rindex(b"\x89PNG"):])
PY
cat > "$desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Orbweaver Keymap
Comment=Edit and flash the Razer Orbweaver QMK keymap
Exec=python3 "$repo/util/linux/orbweaver_keymap.py"
Icon=orbweaver-keymap
Categories=Settings;HardwareSettings;
Keywords=razer;qmk;keypad;
StartupWMClass=orbweaver-keymap
EOF
update-desktop-database "$data/applications" 2>/dev/null || true

if ! cmp -s "$repo/util/udev/50-razer-orbweaver.rules" "$rule"; then
    echo "Adding the udev rule for flashing and live view without root ($rule):"
    sudo install -m 644 "$repo/util/udev/50-razer-orbweaver.rules" "$rule"
    sudo udevadm control --reload-rules
    sudo udevadm trigger --subsystem-match=usb --attr-match=idVendor=1532
    sudo udevadm trigger --subsystem-match=usb --attr-match=idVendor=feed
fi
echo "Installed. Open \"Orbweaver Keymap\" from your application menu."
