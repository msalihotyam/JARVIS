"""WINTRAY2: the tray icon while the shell runs - click or "Aç" shows the window, the other two ask in it.

The caller shows the icon; this module only builds it. WINCTL1: "Yeniden Başlat" and "JARVIS'i Kapat" are the caller's.
"""
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

OPEN = "Aç"
RESTART = "Yeniden Başlat"
QUIT = "JARVIS'i Kapat"


def picture(app, path):
    """(icon, True) from JARVIS's own file, or (a standard icon, False) when the file is missing or draws nothing."""
    icon = QIcon(str(path))
    im = icon.pixmap(16, 16).toImage()                 # icon.isNull() passes a cut file and a fully transparent one
    if any(im.pixelColor(x, y).alpha() for x in range(im.width()) for y in range(im.height())):
        return icon, True
    style = app.style()
    return style.standardIcon(style.StandardPixmap.SP_ComputerIcon), False


class _Icon(QSystemTrayIcon):
    """Also the shell's clock: it starts the timer, each tick calls on_tick."""
    on_tick = None

    def timerEvent(self, _event):
        self.on_tick()


def make(app, icon, on_show, on_restart, on_quit) -> QSystemTrayIcon:
    tray = _Icon(icon, app)
    tray.setToolTip("JARVIS")
    menu = QMenu()
    menu.addAction(OPEN).triggered.connect(on_show)
    menu.addAction(RESTART).triggered.connect(on_restart)
    menu.addAction(QUIT).triggered.connect(on_quit)
    tray.setContextMenu(menu)

    def activated(reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            on_show()
    tray.activated.connect(activated)
    return tray
