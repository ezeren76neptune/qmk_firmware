#!/bin/sh
# Adds "Orbweaver Keymap" to the application menu of the current user, and
# (with sudo, only if it is not there yet) the udev rule that lets you flash
# the keypad and use application maps without root. It also starts the service
# for those maps (orbweaver_apps.py) now and at login. The app runs from where
# it is, so keep this folder: the QMK repository, or the unpacked download.
#
#   util/linux/install.sh          (in the repository)
#   ./install.sh                   (in the download)
#   ... --uninstall
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -x "$here/OrbweaverKeymap" ]; then  # the download: everything is in the app
    app="\"$here/OrbweaverKeymap\""
    rules=$here/50-razer-orbweaver.rules
    ico=$here/_internal/util/windows/orbweaver_keymap.ico
else
    repo=$(CDPATH= cd -- "$here/../.." && pwd)
    app="python3 -u \"$repo/util/razer_orbweaver_app.py\""
    rules=$repo/util/udev/50-razer-orbweaver.rules
    ico=$repo/util/windows/orbweaver_keymap.ico
fi
data=${XDG_DATA_HOME:-$HOME/.local/share}
desktop=$data/applications/orbweaver-keymap.desktop
unit=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/orbweaver-keymap.service
icon=$data/icons/hicolor/256x256/apps/orbweaver-keymap.png
rule=/etc/udev/rules.d/50-razer-orbweaver.rules

if [ "${1:-}" = --uninstall ]; then
    systemctl --user disable --now orbweaver-keymap 2>/dev/null || true
    rm -f "$desktop" "$icon" "$unit"
    systemctl --user daemon-reload
    if [ -e "$rule" ]; then sudo rm "$rule"; fi
    echo "Removed. Your keymaps and application maps (~/.config/orbweaver-keymap) and this folder are still here."
    exit 0
fi

missing=
if [ -n "${repo:-}" ]; then  # the download has all it needs inside
    python3 -c 'import PySide6.QtWebEngineWidgets' 2>/dev/null || missing="$missing PySide6-with-QtWebEngine"
    python3 -c 'import usb.core' 2>/dev/null || missing="$missing pyusb"
    command -v docker >/dev/null || { command -v qmk >/dev/null && command -v arm-none-eabi-gcc >/dev/null; } ||
        missing="$missing docker-or-the-QMK-CLI"
fi
if [ -n "$missing" ]; then
    echo "Install these first:$missing"
    echo "  Fedora:  sudo dnf install python3-pyside6 python3-pyusb"
    echo "  Others:  your distribution's packages, or pip install PySide6 pyusb"
    exit 1
fi

if [ -n "${repo:-}" ]; then  # the libraries this firmware is built from
    git -C "$repo" submodule update --init --depth 1 lib/chibios lib/chibios-contrib lib/printf lib/lufa
fi

mkdir -p "$(dirname "$desktop")" "$(dirname "$icon")" "$(dirname "$unit")"
# the largest image in the Windows .ico is a 256 px PNG
python3 - "$ico" "$icon" <<'PY' || echo "(no icon: that needs python3)"
import sys
ico = open(sys.argv[1], "rb").read()
open(sys.argv[2], "wb").write(ico[ico.rindex(b"\x89PNG"):])
PY
cat > "$desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Orbweaver Keymap
Comment=Edit and flash the Razer Orbweaver QMK keymap
Exec=$app
Icon=orbweaver-keymap
Categories=Settings;HardwareSettings;
Keywords=razer;qmk;keypad;
StartupWMClass=orbweaver-keymap
EOF
update-desktop-database "$data/applications" 2>/dev/null || true

if ! cmp -s "$rules" "$rule"; then
    echo "Adding the udev rule for flashing, live view and application maps without root ($rule):"
    sudo install -m 644 "$rules" "$rule"
    sudo udevadm control --reload-rules
    sudo udevadm trigger --subsystem-match=usb --attr-match=idVendor=1532
    sudo udevadm trigger --subsystem-match=usb --attr-match=idVendor=feed
    sudo modprobe uinput
    sudo udevadm trigger --sysname-match=uinput
    sudo udevadm settle
fi

cat > "$unit" <<EOF
[Unit]
Description=Application maps for the Razer Orbweaver
PartOf=graphical-session.target
After=graphical-session.target

[Service]
ExecStart=$app --apps-service
Restart=on-failure
RestartSec=3
# leave programs that keys have started running
KillMode=process

[Install]
WantedBy=graphical-session.target
EOF
systemctl --user daemon-reload
systemctl --user enable -q orbweaver-keymap
systemctl --user restart orbweaver-keymap
echo "Installed. Open \"Orbweaver Keymap\" from your application menu."
