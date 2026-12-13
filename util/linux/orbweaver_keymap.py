#!/usr/bin/env python3
# Copyright 2026 QMK
# SPDX-License-Identifier: GPL-2.0-or-later
"""Desktop app for util/razer_orbweaver_editor.py: the same editor in a window
of its own. Needs PySide6 with QtWebEngine. util/linux/install.sh adds it to
the application menu."""

import sys
import threading
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import orbweaver_apps  # noqa: E402
import razer_orbweaver_editor as editor  # noqa: E402

APP_ID = "orbweaver-keymap"


class Window(QWebEngineView):
    def __init__(self, ed):
        super().__init__()
        self.ed = ed
        self.leaving = False
        self.setWindowTitle("Orbweaver Keymap")
        self.resize(1360, 900)
        self.page().profile().downloadRequested.connect(self.save_export)

    def save_export(self, item):
        path, _ = QFileDialog.getSaveFileName(self, "Export keymap", str(Path.home() / item.suggestedFileName()), "Keymap (*.json)")
        if not path:
            return item.cancel()
        item.setDownloadDirectory(str(Path(path).parent))
        item.setDownloadFileName(Path(path).name)
        item.accept()

    def closeEvent(self, event):
        if self.leaving:
            return event.accept()
        event.ignore()
        self.page().runJavaScript("typeof closeWarning === 'function' ? closeWarning() : ''", self.close_if_ok)

    def close_if_ok(self, warning):
        if warning and QMessageBox.question(self, "Orbweaver Keymap", warning) != QMessageBox.StandardButton.Yes:
            return
        self.leaving = True
        self.ed.cancel()  # a running build, read or flash
        self.close()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Orbweaver Keymap")
    app.setDesktopFileName(APP_ID)
    app.setWindowIcon(QIcon.fromTheme(APP_ID))

    # one window at a time: a second start brings up the first one
    other = QLocalSocket()
    other.connectToServer(APP_ID)
    if other.waitForConnected(500):
        return 0
    QLocalServer.removeServer(APP_ID)  # left over from a crash
    single = QLocalServer()
    single.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    single.listen(APP_ID)

    ed = editor.Editor("mine", "auto", orbweaver_apps)
    server = editor.Server(("127.0.0.1", 0), editor.make_handler(ed))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    win = Window(ed)
    win.load(QUrl(f"http://127.0.0.1:{server.server_port}/?t={ed.token}"))
    win.show()

    def raise_window():
        win.showNormal() if win.isMinimized() else win.show()
        win.raise_()
        win.activateWindow()

    single.newConnection.connect(raise_window)
    status = app.exec()
    server.shutdown()
    server.server_close()
    return status


if __name__ == "__main__":
    sys.exit(main())
