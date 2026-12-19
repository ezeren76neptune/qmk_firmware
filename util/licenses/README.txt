Licences of the Orbweaver Keymap app
====================================

You may use, share and change this app. Its own code is free software under the
GNU General Public License, version 2 or (at your option) any later version.
The download as a whole, with the libraries in it, is under version 3. There is
no warranty. The texts are in this folder.

The exact source of this download is the commit named in ../MANIFEST.txt:

    https://github.com/ezeren76neptune/qmk_firmware   (branch razer-orbweaver)

@VERSIONS@

The app (OrbweaverKeymap)
    Orbweaver Keymap     GPL-2.0-or-later     GPL-2.0.txt
    Qt, PySide6          LGPL-3.0, some Qt modules GPL-3.0     LGPL-3.0.txt, GPL-3.0.txt
                         source: https://download.qt.io/official_releases/QtForPython/
                         and https://download.qt.io/official_releases/qt/
    Chromium, in Qt WebEngine     BSD and others
                         https://doc.qt.io/qt-6/qtwebengine-licensing.html
    Python               PSF-2.0              Python.txt
                         (its notices for the libraries that come with it are in the same file)
    OpenSSL              Apache-2.0           Apache-2.0.txt
    PyInstaller's loader GPL-2.0-or-later, with an exception for programs packaged with it
                                              PyInstaller.txt
    pyusb (Linux)        BSD-3-Clause         pyusb.txt

Qt and PySide6 are separate library files in _internal. You may replace them
with your own builds of the same version.

The firmware (_internal/firmware/razer_orbweaver_stock_default.bin)
    QMK                  GPL-2.0-or-later     GPL-2.0.txt
    ChibiOS/RT           GPL-3.0              GPL-3.0.txt
    ChibiOS/HAL and ChibiOS-Contrib   Apache-2.0     Apache-2.0.txt
    LUFA (USB descriptors)   MIT-style        LUFA.txt
    printf               MIT                  printf-MIT.txt
    As a whole: GPL-3.0. It has none of Razer's code in it.

Not affiliated with Razer. "Razer" and "Orbweaver" are trademarks of Razer Inc.
