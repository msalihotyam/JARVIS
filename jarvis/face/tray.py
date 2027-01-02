"""WINTRAY2: the tray icon while the shell runs - click or "Aç" shows the window, the others ask in it.

The caller shows the icon; this module only builds it. WINCTL1: "Yeniden Başlat" and "JARVIS'i Kapat" are the caller's.
SETTINGS1: so is "Ayarlar", the settings page in the window; a caller without one gets no such item.
VXBACK1: so is "Önceki Sürüme Dön", grey while the caller names no version before; asked each time the menu opens.
"""
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

OPEN = "Aç"
SETTINGS = "Ayarlar"
RESTART = "Yeniden Başlat"
BACK = "Önceki Sürüme Dön"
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


def make(app, icon, on_show, on_restart, on_quit, on_settings=None, on_back=None, before=None) -> QSystemTrayIcon:
    tray = _Icon(icon, app)
    tray.setToolTip("JARVIS")
    menu = QMenu()
    menu.addAction(OPEN).triggered.connect(on_show)
    if on_settings is not None:
        menu.addAction(SETTINGS).triggered.connect(on_settings)
    menu.addAction(RESTART).triggered.connect(on_restart)
    if on_back is not None and before is not None:
        back = menu.addAction(BACK)
        back.triggered.connect(on_back)
        back.setEnabled(False)                         # until the menu opens and the caller names a version
        menu.aboutToShow.connect(lambda: back.setEnabled(before() is not None))
    menu.addAction(QUIT).triggered.connect(on_quit)
    tray.setContextMenu(menu)

    def activated(reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            on_show()
    tray.activated.connect(activated)
    tray.messageClicked.connect(on_show)
    return tray


# E3TOAST1: the tray step of the attention ladder. VYTOAST1: the window passes "live" (shell.main). The one
# switch is the mode of the service: while it is silent the view shows no alert at all, so nothing comes here.
MODES = ("shadow", "live")
CHANNEL = "toast"
ID_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-")
ID_MAX = 128


class Refused:
    """Not shown and not counted as shown by this call; ``reason`` is a fixed code, never the caller's text."""

    def __init__(self, reason: str) -> None:
        self.reason = reason


class Toast:
    """shadow = would be shown; shown = handed to the system; unknown = it raised, so it may be on the screen."""

    def __init__(self, state: str) -> None:
        self.state = state


def notify(icon: object, alert_id: object, text: object, store: object,
           mode: object = "shadow") -> "Toast | Refused":
    """Show ``text`` once per ``alert_id`` from ``icon`` (made by ``make``). Call it on the window's thread.

    ``store.claim(alert_id, CHANNEL)`` is one atomic step: True = ours, False = taken before. The claim is never
    given back: Qt does not say whether a notification appeared.
    """
    try:
        why = _why_not(icon, alert_id, text, mode)
        if why:
            return Refused(why)
        if mode == "shadow":
            return Toast("shadow")
        claimed = store.claim(alert_id, CHANNEL)  # type: ignore[attr-defined]
    except Exception:  # a dead icon or a broken store; a claim that raised may be recorded, so it stands
        return Refused("internal")
    if claimed is False:
        return Refused("already_claimed")
    if claimed is not True:
        return Refused("claim_failed")
    try:
        icon.showMessage("JARVIS", text, QSystemTrayIcon.MessageIcon.Information)  # type: ignore[attr-defined]
    except Exception:
        return Toast("unknown")
    return Toast("shown")


def _why_not(icon: object, alert_id: object, text: object, mode: object) -> str:
    """The code of the first thing in the way, or "" when it can be shown."""
    if type(mode) is not str or mode not in MODES:
        return "bad_mode"
    if type(alert_id) is not str or not 0 < len(alert_id) <= ID_MAX or not ID_CHARS.issuperset(alert_id):
        return "bad_id"
    if type(text) is not str or not text.strip() or not text.isprintable():  # one line, no NUL or half character
        return "bad_text"
    if not isinstance(icon, QSystemTrayIcon):
        return "bad_icon"
    if not QSystemTrayIcon.isSystemTrayAvailable() or not QSystemTrayIcon.supportsMessages():
        return "no_tray"
    if not icon.isVisible():  # Qt drops the message of a hidden icon without a word
        return "icon_hidden"
    return ""
