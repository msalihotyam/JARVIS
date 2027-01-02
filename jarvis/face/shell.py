"""FACESHELL2: the window shell. Three fixed states (ring, reader, full); hosts components only.

python -m jarvis.face.shell            reader on the paired server, else LocalService.default(), else unpaired
python -m jarvis.face.shell --sample   reader on sample data ("örnek veri") only on request
python -m jarvis.face.shell --check    load once offscreen-safe and exit 0
python -m jarvis.face.shell --shots D  write ring.png, reader.png, full.png from sample data into D
python -m jarvis.face.shell --first-log F  also write first text / first sound times (ms only) to the new file F
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from PySide6.QtCore import QLockFile, QStandardPaths, QUrl
from PySide6.QtGui import QDesktopServices      # CHATFILEWIRE1: "Aç" hands one checked file to Windows
from PySide6.QtWidgets import QApplication   # WINTRAY2: the tray menu needs a widgets app
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow
from PySide6.QtQuickControls2 import QQuickStyle

from jarvis.face.checked_open import local_path, read_checked   # PPSHELL2: the drive and the checked read
from jarvis.face import geometry, view
import jarvis.face.connect as connect                # module level: the import guards walk the whole file
import jarvis.face.net_client as net_client
import jarvis.face.shot_attach as shot_attach       # SHOTWIRE1: the screenshot attach on a paired window
import jarvis.face.ui_gc as ui_gc                   # UIGC1: the collector runs on the UI thread only

QML = Path(__file__).resolve().parent / "qml" / "FaceWindow.qml"
ROOT = Path(__file__).resolve().parents[2]          # same default root as service_host --root
SHOTS = ("ring", "reader", "full")
RESERVED = ({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
            | {f"{p}{n}" for p in ("COM", "LPT") for n in (*"123456789", *"¹²³")})
SAMPLE_LOCK = ROOT / "talk" / "state" / "face-sample.lock"   # one sample window per root, like the service lock
LINK_NOTICE = "Bağlantı kopyalandı"
COPY_NOTICE = "Kopyalandı"
SERVICE_OFF_SCREEN = True  # LOCALOFF1 rollback: False = the in-process _NoBrain local fallback exactly as before
BUSY = "JARVIS zaten açık."
ENDED = "JARVIS yanıt verirken kapandı. Yeniden başlat."
NO_HOME = "JARVIS açılamadı: bu sürümün ana klasörü bulunamadı."


def data_root():
    """The folder that owns talk/ and data/: ROOT, or for a marked copy the checkout its marker names; None when that
    marker cannot be trusted or now names another one, or a link leads the state into a copy. ROOT stays the code folder."""
    try:
        import jarvis.app_home as app_home  # lazy: the client-only face pack ships without it and is never a copy
    except ImportError:
        try:
            (ROOT / "app_home.json").lstat()
        except FileNotFoundError:
            return ROOT
        except OSError:
            pass
        return None                                     # a marked copy without the reader of its marker
    home = app_home.settled(ROOT)
    return home.path if type(home) is app_home.Home and not app_home.state_in_copy(home.path) else None


def say(text):
    """One line to the person who started this: stderr, or a Windows message box where there is none (pythonw)."""
    if sys.stderr is not None:
        print(text, file=sys.stderr)
        return
    import jarvis.face.hotkey_bind as hotkey_bind  # lazy: it holds the shell's Windows calls
    hotkey_bind.hotkey.message_box(text)


class _NoBrain:
    def ask(self, _packet):
        return None


def _card(value):
    """Restore both fields together or use a fresh reader at the centre."""
    if (type(value) is dict and value.keys() == {"slot", "panel"}
            and type(value["slot"]) is str and value["slot"] in geometry.SLOTS
            and type(value["panel"]) is str and value["panel"] in ("reader", "full")):
        return value.copy()
    return {"slot": "center", "panel": "reader"}


CARD_MAX_BYTES = 256   # the valid record is under 64 bytes


def _redirected(st):
    """An lstat result of a symlink, junction or other reparse point: the name leads somewhere else."""
    return (st.st_mode & 0o170000 == 0o120000   # S_IFMT == S_IFLNK
            or bool(getattr(st, "st_file_attributes", 0) & 0x400))   # FILE_ATTRIBUTE_REPARSE_POINT


def _plain(st):
    """An lstat result of a regular file that is no symlink, junction or other reparse point."""
    return st.st_mode & 0o170000 == 0o100000 and not _redirected(st)   # S_IFMT == S_IFREG


class MemoryStore:
    """Window state for tests and --shots. Nothing touches the disk."""

    def __init__(self, pos=None, card=None):
        self.pos = pos
        self._card = _card(card)

    def load(self):
        return self.pos

    def save(self, pos):
        self.pos = pos

    def load_card(self):
        return self._card.copy()

    def save_card(self, card):
        self._card = _card(card)


class FileStore:
    """Independent ring position and card preferences under <root>/talk/state."""

    def __init__(self, path):
        self.path = Path(path).absolute()               # read_checked takes no relative path

    def load(self):
        try:
            x, y = json.loads(self.path.read_text(encoding="utf-8"))
            return (int(x), int(y)) if type(x) is int and type(y) is int else None
        except (OSError, ValueError, TypeError):
            return None

    def save(self, pos):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps([int(pos[0]), int(pos[1])]), encoding="utf-8")
        except OSError:
            pass

    def load_card(self):
        try:
            raw = read_checked(self.path.with_name("card.json"), CARD_MAX_BYTES)
            if type(raw) is not bytes:
                return _card(None)
            # Preserve pairs until the field count is checked, including duplicate keys.
            pairs = json.loads(raw.decode("utf-8"), object_pairs_hook=tuple)
            return _card(dict(pairs) if type(pairs) is tuple and len(pairs) == 2 else None)
        except (OSError, ValueError, RecursionError, OverflowError, MemoryError):
            return _card(None)

    def save_card(self, card):
        try:
            path = self.path.with_name("card.json")
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                if not _plain(path.lstat()):
                    return   # never write through a link, junction or non-regular entry
            except FileNotFoundError:
                pass
            tmp = path.with_name("card.json.tmp")
            tmp.unlink(missing_ok=True)   # a leftover, even a link, is removed and never written through
            with tmp.open("x", encoding="utf-8") as f:   # "x" = exclusive create, refuses a link planted meanwhile
                f.write(json.dumps(_card(card)))
            tmp.replace(path)   # atomic: never a torn record; a Windows reader or handle racing it fails to the default card or drops this save, the next save retries
            # shortcut: one fixed temp name assumes one FileStore writer per root (true today); unique names if a second writer appears.
        except (OSError, ValueError):
            pass


class FirstLog:
    """FIRSTANSWIRE1: the window's recorder: a first_answer clock plus the explicit file its numbers go to.
    The file is a JSON list of {"text_ms", "sound_ms"} (whole ms or null), oldest first; no ids, no text.
    The exclusive create here claims the file: an OSError when the path is taken or cannot be written."""

    def __init__(self, clock, ns, path):
        with path.open("x", encoding="utf-8") as f:
            f.write("[]")
        self._clock, self.now, self._path = clock, ns, path
        # this recorder's own name (process id, start time, object), so only its own file is ever removed;
        # without the log's name in it, which may already be as long as a name can be
        self._tmp = path.with_name(f"{QApplication.applicationPid():x}-{time.time_ns():x}-{id(self):x}.tmp")
        self.sent = clock.sent

    def text_shown(self, turn, at):
        return self._save(self._clock.text_shown(turn, at))

    def sound_started(self, turn, at):
        return self._save(self._clock.sound_started(turn, at))

    def cancel(self, turn):
        return self._save(self._clock.cancel(turn))   # the turn's row leaves the file too

    def lost(self):
        """The window calls this once, when it stops stamping first sounds; the file holds numbers only."""
        print("--first-log: the answer to a speak request was lost, so first sounds are no longer recorded "
              "until the window is opened again", file=sys.stderr)

    def _save(self, ms):
        if ms is not None and type(ms) is not int:
            return ms   # refused: nothing changed (None is a done cancel)
        try:
            self._tmp.unlink(missing_ok=True)   # left by a failed replace
            with self._tmp.open("x", encoding="utf-8") as f:
                f.write(json.dumps([{"text_ms": r.text_ms, "sound_ms": r.sound_ms} for r in self._clock.rows()]))
            self._tmp.replace(self._path)
        except OSError:
            pass   # the next save writes all rows again
        return ms


def first_log_path(raw, root=ROOT, home=None):
    """--first-log's file, or None when refused: _pick's rules and an existing folder.
    FirstLog's exclusive create decides whether the place is free: a check here could be outdated by then."""
    try:
        path = _pick(raw, root, home)
        if type(path) is str or not path.parent.is_dir():
            return None
        return path
    except (OSError, ValueError, RuntimeError):
        return None


def sample_service():
    rows = (
        view.port.Row("s1", "text", "Salih", "", "Bugünkü işleri özetler misin?", "09:24"),
        view.port.Row("j1", "text", "JARVIS", "", "Üç iş açık: pencere kabuğu, kira çiti ve rapor.", "09:24"),
    )
    return view.port.FakeService([view.port.ViewModel(rows, "idle", "Proje · Konu", "yazili", "reader")])


def screens():
    """Work areas in device px (primary first) and the primary scale."""
    app = QApplication.instance()
    primary = app.primaryScreen()
    ordered = [primary] + [s for s in app.screens() if s is not primary]
    areas = []
    for s in ordered:
        g, d = s.availableGeometry(), s.devicePixelRatio()
        areas.append((round(g.x() * d), round(g.y() * d), round(g.width() * d), round(g.height() * d)))
    # shortcut: one scale for all screens (the primary's), per-screen scale when mixed-DPI matters
    return areas, primary.devicePixelRatio()


def rects(work_areas, scale, saved, slot="center"):
    out = {}
    for name in geometry.STATES:
        r = geometry.rect(name, work_areas, scale, saved, slot=slot)   # every state follows the ring's screen
        out[name] = {"x": r.x, "y": r.y, "width": r.width, "height": r.height}
    return out


def _nearest_slot(area, x, window_x):
    """Equal card widths cancel from the centre distances. First slot wins a tie."""
    if type(x) is float and -float("inf") < x < float("inf"):
        x = max(-geometry.COORD_LIMIT, min(x, geometry.COORD_LIMIT))
    elif type(x) is not int:
        x = window_x
    screen = (area["x"], area["y"], area["width"], area["height"])
    return min(geometry.SLOTS, key=lambda name: abs(x - geometry.card_slot(screen, name)[0]))


class _Stamp:
    """SHOTWIRE1: a wall-clock moment with strftime for the screenshot name (time only, no new import)."""

    def __init__(self, seconds):
        self.seconds = seconds

    def strftime(self, fmt):
        return time.strftime(fmt, time.localtime(self.seconds))


def look_for_dora():
    """DORASHOT2: ShotAttach's question. A client that cannot look raises, and ShotAttach asks then."""
    try:
        import jarvis.dora_shot as dora_shot  # lazy; the client-only face pack ships without it
    except ImportError:
        raise LookupError("this client has no window check") from None
    return dora_shot.look()


def copy_still(face, entry_id, block_index):
    """ASIMGCOPY1: put the picture of one block that stands in the chat as a picture on the clipboard; False = nothing
    was copied. The one place that sets an image: it takes a key, never an image, so only what this window drew goes."""
    key = (entry_id, block_index)
    if not face.stillOf(*key)["url"]:                   # not drawn yet, live again, or its row is gone
        return False
    image = face._stills[key]["shot"].image()
    if image.isNull() or max(image.width(), image.height()) > face.PICTURE_SIDE:
        return False
    QApplication.clipboard().setImage(image)
    return True


def build(engine, service, clock, store, work_areas=None, scale=None, sample=False, start=None, wall=None, first=None,
          outputs=None):
    """Load FaceWindow with ONE FaceView as the "face" context object; return (window, face)."""
    live = work_areas is None or scale is None
    if live:
        work_areas, scale = screens()

    def shooter_for(service):
        """SHOTWIRE1: only an uploading service (the paired remote one) gets a shooter; win is bound late, below."""
        if not (callable(getattr(service, "upload", None)) and callable(getattr(service, "send", None))):
            return None
        stamp = wall or time.time
        return shot_attach.ShotAttach(lambda: shot_attach.screen_of(win)(), lambda: move(win.hide), lambda: move(win.show),
                                      None, service, lambda: _Stamp(stamp()),
                                      ask=look_for_dora, now=clock)
    face = view.FaceView(service, clock, engine, shooter=shooter_for(service), wall=wall, first=first)
    face.setShooterMaker(shooter_for)                   # SETTINGS1: a window paired while it runs changes its service
    engine.rootContext().setContextProperty("face", face)
    face.setExporter(export_file)                       # FACEEXPORT1: refused unless local or loopback
    face.setPictureEncoder(shot_attach._encode)         # BLOCKPNG1: the screenshot's own in-memory encoder
    face.setFileAttacher(attach_file)                   # FILEATT1: off unless local or loopback with an uploader
    if outputs is not None and not sample:
        outputs.attach(face, engine)                    # CHATFILEWIRE1: before load, the chips ask for pictures at once
    engine.load(QML)
    roots = engine.rootObjects()
    if not roots:
        raise RuntimeError("FaceWindow.qml did not load")
    win = roots[-1]
    shown = {}                                          # the rects last handed to QML
    card = store.load_card()
    slot = card["slot"]

    def place(animate=False):
        shown["rects"] = rects(work_areas, scale, store.load(), slot)
        win.setProperty("rects", shown["rects"])
        if animate:
            win.snapCard()
        else:
            win.snap()

    def replace(areas, new_scale):
        """FACECILA13: a screen or work-area change recomputes once; the same rects write nothing (no loop)."""
        nonlocal work_areas, scale
        try:
            new = rects(areas, new_scale, store.load(), slot)
        except geometry.GeometryRefused:                # a screen mid-change can report an unusable area
            return False
        work_areas, scale = areas, new_scale
        if new == shown.get("rects"):
            return False
        shown["rects"] = new
        win.setProperty("rects", new)
        if not win.property("animating"):              # settle() snaps when the animation ends
            win.snap()
        return True

    if live:                                            # injected areas (tests, --shots) stay fixed
        watched = []

        def recompute(*_):
            replace(*screens())

        def watch(screen):
            while watched:
                try:
                    watched.pop().availableGeometryChanged.disconnect(recompute)
                except (RuntimeError, TypeError):       # the old screen is already gone
                    pass
            if screen is not None:
                screen.availableGeometryChanged.connect(recompute)
                watched.append(screen)

        def moved(screen):
            watch(screen)
            recompute()

        watch(win.screen())
        win.screenChanged.connect(moved)
        win.destroyed.connect(lambda *_: watch(None))  # a screen outliving the window keeps no stale hook

    def ring_moved(x, y):
        store.save((x, y))
        place()

    def panel_settled(panel):
        store.save_card({"slot": slot, "panel": panel})

    own_moves = []                                      # not empty: the screenshot hides or shows the window, nobody closed it

    def move(step):
        own_moves.append(step)
        try:
            step()
        finally:
            own_moves.pop()

    def hidden():                                       # DORASHOT2: to the ring or the tray, no unanswered screenshot stays
        if not own_moves and not win.isVisible():
            face.shotCancel()

    def to_ring():
        if win.property("shellState") == "ring":
            face.shotCancel()

    def card_dropped(x):
        nonlocal slot
        area = shown["rects"]["full"]  # the ring's logical work area even for a drop on another screen
        slot = _nearest_slot(area, x, win.x())
        panel_settled("reader")
        place(animate=True)

    def link(url):
        QApplication.clipboard().setText(url)       # decision 2: a link click copies, never opens
        win.setProperty("notice", LINK_NOTICE)

    def copy(text):
        QApplication.clipboard().setText(text)      # Kopyala: the turn text, only from a known entry
        win.setProperty("notice", COPY_NOTICE)

    def block_menu():                                   # looked up each time: no wrapper of a QML object is kept
        return next(c for item in win.children() for c in item.children() if c.objectName() == "blockMenu")

    def copy_picture(entry_id, block_index):            # Kopyala of a table or chart that stands there as a picture
        if copy_still(face, entry_id, block_index):
            block_menu().setProperty("copied", True)
            win.setProperty("notice", COPY_NOTICE)

    place()
    win.setProperty("sample", bool(sample))
    win.panelSettled.connect(panel_settled)
    win.visibleChanged.connect(hidden)
    win.shellStateChanged.connect(to_ring)
    win.stowingChanged.connect(face.shotCancel)         # the fade to the tray may end while the screenshot hides the window
    win.cardDropped.connect(card_dropped)
    win.go(card["panel"] if start is None else start)
    win.ringMoved.connect(ring_moved)
    face.linkRequested.connect(link)
    face.copyRequested.connect(copy)
    block_menu().stillCopyAsked.connect(copy_picture)
    win._face, win._store, win._outputs = face, store, outputs   # keep Python owners alive with the window
    win._replace = replace                              # FACECILA13: the screen-change path, drivable from tests
    return win, face


def _bad(part):
    """A Windows device name (any extension, trailing spaces) or a name Windows would trim."""
    if part in (".", ".."):
        return False
    return part[-1:] in (".", " ") or part.partition(".")[0].rstrip(" ").upper() in RESERVED


def shots_target(directory, name):
    """Return the png path inside directory, or None for UNC, ADS, reserved names or an escape."""
    raw = str(directory)
    drive = 2 if raw[1:2] == ":" and raw[:1].isascii() and raw[:1].isalpha() else 0
    if (not raw or "\x00" in raw or raw.replace("/", "\\").startswith(("\\\\", "\\??\\"))
            or ":" in raw[drive:] or _bad(name)):
        return None
    base = Path(raw).resolve()
    if str(base).replace("/", "\\").startswith("\\\\"):
        return None
    if any(_bad(part) for part in Path(raw).parts[bool(Path(raw).anchor):] + base.parts[1:]):
        return None
    target = (base / f"{name}.png").resolve()
    return target if target.parent == base else None


def _pick(path, root, home):
    """The dialog's path resolved, or "bad_path" / "protected": UNC, ADS, NUL, reserved names, a link as the last
    component and anything under the repo root, data or ~/.jarvis are refused. Callers keep their own try."""
    raw = path if type(path) is str else ""
    drive = 2 if (raw[1:2] == ":" and raw[2:3] in ("\\", "/")       # C:answer.md is drive-relative
                  and raw[:1].isascii() and raw[:1].isalpha()) else 0
    if (not drive or "\x00" in raw or raw.replace("/", "\\").startswith(("\\\\", "\\??\\"))
            or ":" in raw[drive:]):
        return "bad_path"
    local = local_path(raw)                             # the drive and every linked parent, before any probe below
    if type(local) is not str:
        return "bad_path"
    link = Path(local)
    # shortcut: the walk, the link check, resolve() and the replace are separate steps, so a same-user process that
    # swaps in a link or junction between them can redirect the save (it can already reach those files; no privilege
    # is crossed). After the answer the attach read is not redirected: this path is resolved, so read_checked refuses
    # every link it then meets (no_links) and reads only when the open file lies at this path
    if link.is_symlink() or getattr(link, "is_junction", lambda: False)():
        return "bad_path"                               # the last component is a link: never followed
    target = link.resolve()
    if str(target).replace("/", "\\").startswith("\\\\") or not target.name:
        return "bad_path"
    if any(_bad(part) for part in Path(raw).parts[1:] + target.parts[1:]):
        return "bad_path"
    home = Path.home() if home is None else Path(home)
    # This protects against a file or folder that the user picks and that is, or leads through a link that was there,
    # to a protected place. A process of the same Windows user that swaps folders for junctions within the instant of
    # a call is outside what it protects against (accepted limit): such a process can read and send the protected file
    # itself, no boundary is crossed.
    own = data_root()                                   # a marked copy: the main checkout is as protected as the copy
    if own is None:
        return "protected"
    for guard in (Path(root), Path(root) / "data", own, own / "data", home / ".jarvis"):
        guard = guard.resolve()
        if target == guard or guard in target.parents:
            return "protected"
    return target


FILE_LIMIT = 8 * 1024 * 1024   # FILEATT1: net_server.BLOB_LIMIT; the server refuses a bigger blob anyway


# PPSHELL2: read_checked's refusals in the words the window already has; anything else is file_read_failed
_READ_WORDS = {"bad_path": "file_bad_path", "missing": "file_not_a_file", "not_plain": "file_not_a_file",
               "linked": "file_linked", "too_big": "file_too_big", "empty": "file_empty"}


def attach_file(path, client, root=ROOT, home=None):
    """FILEATT1: read the file the open dialog picked and upload it as a draft chip through client.

    Returns "eklendi" or a refusal reason. The path rules are export_file's; the kind is one of port.CHIP_KINDS by
    extension; the size is checked before the read and the read takes at most FILE_LIMIT + 1 bytes."""
    try:
        target = _pick(path, root, home)
        if type(target) is str:
            return "file_" + target
        if target.suffix.lower().lstrip(".") not in view.port.CHIP_KINDS:
            return "file_kind"
        # one_name: a hard link may name a protected file (FILEATT1FIX); no_links: target is resolved, a link is new
        data = read_checked(target, FILE_LIMIT, one_name=True, no_links=True)
        if type(data) is not bytes:
            return _READ_WORDS.get(data.reason, "file_read_failed")
        if not data:
            return "file_empty"
        done = shot_attach.send_blob(client, target.name, data)
        return done.reason if isinstance(done, shot_attach.Refused) else "eklendi"
    except Exception:
        return "internal"


_PICTURES = {".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff"}   # BLOCKPNG1: ending -> first bytes


def _fits(name, data):
    """BLOCKPNG1: a picture ending takes only its own picture bytes, .xlsx only other bytes, every other kind only text."""
    ending = next((e for e in (*_PICTURES, ".xlsx") if name.lower().endswith(e)), "")
    if not ending:
        return type(data) is str
    if type(data) is not bytes:
        return False
    if ending in _PICTURES:
        return data.startswith(_PICTURES[ending])
    return not data.startswith(tuple(_PICTURES.values()))


PICTURE_WIDTH = 720   # CHATFILEWIRE1: the drawn width in pixels; the chat scales it down to its column


class Outputs:
    """CHATFILEWIRE1: the files JARVIS made, for this window: "Aç", "İndir" and the drawing of an .svg.

    One step runs at a time, on a pool thread; the state below belongs to the UI thread. The service is asked by row id
    and chip number, never by a name or a path. output_root is the folder JARVIS writes into (None: not on this
    machine), receive the folder "İndir" fills. Both, and opener(path) -> bool, come from the caller; without a receive
    folder, an opener or the file modules nothing is switched on."""

    def __init__(self, output_root, receive, opener, root=ROOT, home=None, render=None):
        self._output_root, self._receive, self._opener = output_root, receive, opener
        self._root, self._home, self._render = root, home, render
        self._face = self._pictures = self._files = self._open = self._paint = self._place = None
        self._busy = False
        self._click = None          # the one click in flight or next in line; another is dropped
        self._waiting = []          # pictures; face hands over at most svg_paint.MAX_PICTURES

    def attach(self, face, engine):
        """True when the buttons are on. Called once, on the UI thread, before the QML loads."""
        if type(self._receive) is not str or not callable(self._opener):
            return False
        try:                        # lazy: the client-only face pack ships without these
            import jarvis.output_file as output_file
            import jarvis.open_output as open_output
            import jarvis.face.svg_paint as svg_paint
            import jarvis.face.tg_render as tg_render
        except ImportError:
            return False
        self._files, self._open, self._paint = output_file, open_output, svg_paint
        if self._render is None:
            self._render = tg_render.render_svg
        self._face, self._pictures = face, svg_paint.Pictures()
        engine.addImageProvider(svg_paint.PROVIDER, self._pictures)
        face.outputOpenRequested.connect(lambda entry_id, index: self._clicked("open", entry_id, index))
        face.outputSaveRequested.connect(lambda entry_id, index: self._clicked("keep", entry_id, index))
        face.outputPictureRequested.connect(self._picture_asked)
        face.outputPlaceRequested.connect(lambda entry_id, index: self._clicked("place", entry_id, index))
        self._place = engine.rootContext()  # V2OUTPLACE1: QML learns only yes or no, the folder stays in this class
        face.exportChanged.connect(self._place_tell)
        self._place_tell()
        face.setOutputReady(True)
        return True

    def _place_tell(self):
        """ "Klasörde göster" is drawn only where this window is on the machine that made the file."""
        try:
            here = self._place_folder(bool(self._face._export_local())) != ""
        except Exception:
            here = False
        self._place.setContextProperty("outputPlaceHere", here)

    def _clicked(self, kind, entry_id, index):
        if self._click is not None:
            return
        self._click = (kind, entry_id, index)
        self._next()

    def _picture_asked(self, entry_id, index):
        self._waiting.append(("picture", entry_id, index))
        self._next()

    def _next(self):
        """Start the next step: the click first, then the pictures in the order they were asked for."""
        while not self._busy and (self._click is not None or self._waiting):
            step = self._click or self._waiting.pop(0)
            kind, entry_id, index = step
            chip = self._face._output_chip(entry_id, index)
            if isinstance(chip, view.port.Refusal):     # the row left the window while the step waited
                self._report(step, None)
                continue
            name, service, here = str(chip["name"]), self._face._service, self._face._export_local()
            self._busy = True
            try:
                self._face.runAside(lambda: self._work(kind, entry_id, index, name, service, here),
                                    lambda answer: self._done(step, answer))
            except Exception:
                self._busy = False
                self._report(step, None)

    def _done(self, step, answer):
        self._busy = False
        try:
            self._report(step, answer)
        finally:
            self._next()

    def _report(self, step, answer):
        """answer is (code, picture id or None); None when the step broke."""
        code, picture = answer or ("failed", None)
        kind, entry_id, index = step
        if kind == "picture":
            self._face.outputPictureResult(entry_id, index, picture, code)
            return
        self._click = None
        self._face.outputResult(entry_id, index, code)

    def _work(self, kind, entry_id, index, name, service, here):
        """On a pool thread. Nothing here tells the service that a file is opened: that stays on this machine."""
        if kind == "open" and here:
            if type(self._output_root) is not str:
                return "failed", None
            return self._show(self._output_root, name), None
        if kind == "place":         # V2OUTPLACE1: before the fetch below, so the service is never asked
            return self._show_folder(name, here), None
        # 32 hex that differ per step; not a secret: the outbox shows a job to the device that asked only
        job = f"{time.time_ns():016x}{time.perf_counter_ns():016x}"
        data = self._fetch(service, entry_id, index, job)
        if type(data) is str:
            return data, None
        if kind == "picture":
            return self._draw(job, data)
        kept = self._keep(name, data)
        if kept is None:
            return "failed", None
        return ("saved" if kind == "keep" else self._show(*kept)), None

    def _place_folder(self, here):
        """The folder "Klasörde göster" shows, or "": only on the machine that made the file."""
        return self._output_root if here and type(self._output_root) is str else ""

    def _show_folder(self, name, here):
        """Hand the folder of a made file to the opener: the folder itself, never the file or another path."""
        folder = self._place_folder(here)
        if not folder or Path(name).name != name:
            return "failed"
        try:
            try:
                place = Path(folder).lstat()
            except FileNotFoundError:                   # the folder itself was removed, the output with it
                return "gone"
            if _redirected(place):                      # a link or junction put in its place shows another folder
                return "failed"
            try:
                if Path(folder, name).lstat().st_mode & 0o170000 == 0o040000:   # S_IFMT == S_IFDIR
                    return "gone"
            except FileNotFoundError:                   # any other error: it may well be there
                return "gone"
            return "failed" if self._opener(folder) is False else "opened"
        except Exception:
            return "failed"

    @staticmethod
    def _fetch(service, entry_id, index, job):
        """The file's bytes, or a code. RemoteService raises when the link is gone."""
        try:
            asked = service.send({"name": "output_get", "entry_id": entry_id, "index": index, "job": job})
            if not isinstance(asked, view.port.Command):
                return _output_code(getattr(asked, "reason", None))
            remote = getattr(service, "fetch_output", None)
            if callable(remote):
                data = remote(job)
                return data if type(data) is bytes else _output_code(getattr(data, "reason", None))
            status, data = service.fetch("output", job, 0)
            return data if status == 200 and type(data) is bytes else "failed"
        except net_client.ServiceUnavailable:
            return "no_link"
        except Exception:
            return "failed"

    def _show(self, folder, name):
        """Open folder/name with this machine's own program."""
        refused = self._open.open_output(folder, str(Path(folder) / name), self._opener)
        if refused is None:
            return "opened"
        return "gone" if refused.reason == "missing" else "failed"

    def _keep(self, name, data):
        """(folder, name) of a new file in the receive folder, or None. Never overwrites; nothing is made before the
        folder is known to be allowed, and a missing parent (no Downloads here) refuses."""
        target = _pick(self._receive, self._root, self._home)
        if type(target) is str:
            return None
        try:
            target.mkdir(exist_ok=True)
        except OSError:
            return None
        folder = str(target.resolve())
        path = self._files.save(folder, name, data)
        if type(path) is not str:
            return None
        kept = Path(path).name
        # the returned name counts only once read() takes it back: save() can give a number that read() refuses
        return (folder, kept) if self._files.read(folder, kept) == data else None

    def _draw(self, job, data):
        png = self._render(data, PICTURE_WIDTH)         # a closed list, drawn in a child process
        refused = self._pictures.add(job, self._paint.picture(png))   # a Refused picture is refused there too
        return ("failed", None) if refused is not None else ("shown", job)


def _output_code(reason):
    """The view's code for a refusal of the service, the outbox or the link."""
    if reason in ("unreachable", "unpaired"):
        return "no_link"
    if reason in ("too_large", "too_big"):
        return "too_large"
    return "gone" if reason == "gone" else "failed"


def user_outputs(root=ROOT):
    """Outputs of the signed-in user: <Downloads>\\JARVIS and Windows' own opener. Creates nothing."""
    downloads = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    try:
        import jarvis.job_sources as job_sources        # lazy, like the modules in Outputs.attach
        made = job_sources.out_root(root, root)
    except ImportError:
        made = None
    return Outputs(None if made is None else str(made), str(Path(downloads) / "JARVIS") if downloads else None,
                   lambda path: QDesktopServices.openUrl(QUrl.fromLocalFile(path)), root)


def export_file(path, data, root=ROOT, home=None):
    """FACEEXPORT1: write data to the file the save dialog picked; the dialog already asked about overwriting.
    TABLEXLSX2: a .xlsx target takes only bytes; BLOCKPNG1: .png and .jpg/.jpeg only PNG and JPEG; every other kind only text.

    Returns "kaydedildi" or a refusal reason. UNC, ADS, reserved names, folders and anything under the repo
    root, data or ~/.jarvis are refused; a tmp file in the same folder is moved over the target."""
    try:
        if type(data) not in (str, bytes):
            return "export_bad_text"
        target = _pick(path, root, home)
        if type(target) is str:
            return "export_" + target
        if target.suffix.lower() != Path(path).suffix.lower():   # a short name: REPORT~1.CSV can be report.csvx
            return "export_bad_kind"
        if not _fits(target.name, data):
            return "export_bad_text"
        if target.is_dir() or not target.parent.is_dir():
            return "export_not_a_file"
        made = None                                     # our own tmp, removed on every failure
        try:
            for n in range(8):
                tmp = target.with_name(f"{target.name[:100]}.{time.time_ns():x}{n}.export-tmp")   # stays under 255
                try:
                    handle = open(tmp, "xb")
                except FileExistsError:                 # not ours: never removed, try another name
                    continue
                made = tmp
                with handle:
                    handle.write(data if type(data) is bytes else data.encode("utf-8"))
                tmp.replace(target)
                made = None
                return "kaydedildi"
            return "export_busy"
        except OSError:
            return "export_write_failed"
        finally:
            if made is not None:
                try:
                    made.unlink(missing_ok=True)
                except OSError:
                    pass
    except Exception:
        return "internal"


_REAL_APP = QApplication  # WINTRAY2: tests patch QApplication with a stub; the gate needs the real class


def _got(lock):
    """True when lock is now ours. A crash's leftover (empty, half-written) goes first: Windows deletes no open file."""
    if lock.tryLock(0):
        return True
    if lock.error() != QLockFile.LockError.LockFailedError:
        return False
    try:
        Path(lock.fileName()).unlink()
    except OSError:
        return False
    return lock.tryLock(0)


def instance_lock(root):
    """WINTRAY2: one shell per root; a crashed holder's lock is stale (QLockFile) and never blocks a start.

    None: another shell holds it. OSError: the lock cannot be made here, which says nothing about another shell.
    """
    path = Path(root) / "talk" / "state" / "face-shell.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(path))
    if _got(lock):
        return lock
    if lock.error() != QLockFile.LockError.LockFailedError:
        raise OSError(f"{path}: {lock.error().name}")
    return None


NOTE_MAX = 64          # bytes; a note is the word "show"
NOTE_TICK_MS = 250     # how often the running shell looks for one
CTL_FAIL = "JARVIS kapatılamadı: kapatma işlemi başlamadı."          # WINCTL1: the window stays
CTL_BUSY = "Önceki sürüme dönüş daha bitmedi, biraz sonra yeniden dene."
CTL_LINES = range(1, 11)   # VXBACK1FIX2: exit codes of jarvis_ctl that always come with its own message box
CTL_TICKS = 720            # looks of NOTE_TICK_MS (180 s, longer than COMMAND_WAIT of jarvis_ctl), then nobody waits any more
CTL_ELSEWHERE = "Servis bu bilgisayarda değil, buradan yeniden başlatılamaz."
START_WAIT_S = 15.0    # shortcut: a first shell slower than this from lock to window still gives BUSY; raise it if seen


def note_file(root):
    """What a second start leaves for the running shell: one file beside its lock."""
    return Path(root) / "talk" / "state" / "face-shell.show"


def take_note(root, wall=None):
    """True when a note lay there and this call deleted it: deleted first, so one note never shows the window twice.

    A note older than the time its start waits (or from the future) is deleted and shows nothing: nobody waits for it.
    A link, a folder and a large file are no note; a note that cannot be deleted now is looked at again later.
    ACCEPTED LIMIT: a program that may write talk/state can delete the note (the second start then ends without a
    window) or write one (the window comes to the front), and another Windows account that may write there can point
    the file somewhere else. Each can already change every JARVIS file there.
    """
    path = note_file(root)
    try:
        st = path.lstat()
        if not _plain(st) or st.st_size > NOTE_MAX:
            return False
        path.unlink()
    except OSError:
        return False
    return abs((wall or time.time)() - st.st_mtime) <= START_WAIT_S


def leave_note(root):
    """True once the note lies there whole; False: not written, the caller tries again."""
    path = note_file(root)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.unlink(missing_ok=True)
        with tmp.open("x", encoding="ascii") as f:
            f.write("show")
        tmp.replace(path)
    except OSError:
        _gone(tmp.unlink)
        return False
    return True


def _gone(step):
    """True only when the file is not there; any other error says nothing about that."""
    try:
        step()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _still_runs(root):
    """After the note is gone: False when the lock is free, so the shell that took the note has ended."""
    try:
        lock = instance_lock(root)
    except OSError:                        # unreadable is not free
        return True
    if lock is None:
        return True
    lock.unlock()
    return False


def lock_or_show(root, now, sleep):
    """The lock (this start is the shell), True (the running shell took this start's note), False (it took it and
    ended) or None (not in time).

    A starting shell holds the lock while it builds its service and window and looks for a note only then: wait for
    it, or take the lock when it ended. The lock is tried before the note is looked at, so a shell that took the note
    and ended is no answer. Starts that wait together are answered one after the other, so of very many the last ones
    can end with None. OSError when the lock cannot be made.
    """
    note, until = note_file(root), now() + START_WAIT_S
    turn = QLockFile(f"{note}.lock")   # one note out at a time: a start that gives up would take away another's note
    left = refused = False
    try:
        while True:
            try:
                lock = instance_lock(root)
            except OSError:            # Windows gives a rare permission error while another start takes or frees the lock
                if refused:
                    raise
                refused = True
            else:
                refused = False
                if lock is not None:
                    if turn.isLocked() or _got(turn):   # else a start still waits: its note is answered later
                        take_note(root)
                    return lock
                if left and _gone(note.lstat):
                    return _still_runs(root)
            if now() >= until:         # before every wait
                return _still_runs(root) if left and _gone(note.unlink) else None
            if not (left or refused) and (turn.isLocked() or _got(turn)):
                left = leave_note(root)
            sleep(0.2)
    finally:
        if left:
            _gone(note.unlink)
        turn.unlock()


ICON = Path(__file__).resolve().parents[1] / "ui" / "qml" / "assets" / "app.ico"  # the desktop shortcut's picture


def version_before(home):
    """VXBACK1: the version "geri" goes back to: (what the question calls it: date and time its copy was made and short
    commit, its full commit); None when there is none or it is no whole copy of ``home`` as far as that is cheap: its
    folder and the mark in it, without the hashes of jarvis_ctl. Read fresh on every call; it never raises."""
    try:
        import jarvis.app_home as app_home      # lazy, both: the client-only face pack ships without them
        import jarvis.app_switch as app_switch
    except ImportError:
        return None
    if type(home) not in (str, type(Path())):
        return None
    app = Path(home) / "build" / "app"                  # the same two places as STORE and SWITCH of jarvis_ctl
    state = app_switch.read(app / "switch.json")
    if type(state) is not app_switch.State or state.previous is None:
        return None
    copy = app / "store" / state.previous
    mark = app_home.find(copy / "app")                  # refused: no folder, a link, or a mark that cannot be trusted
    if type(mark) is not app_home.Home or mark.path != Path(home):     # no mark: its path is the copy itself
        return None
    try:                                                # the manifest is written once, when the copy is made
        made = time.strftime("%d.%m.%Y %H:%M", time.localtime((copy / "manifest.json").stat().st_mtime))
    except (OSError, ValueError, OverflowError):
        made = "tarihi okunamadı"
    return f"{made} ({state.previous[:7]})", state.previous


def may_close(path, text):
    """VXBACK1FIX2: True when the file that jarvis_ctl writes once geri is past its refusals holds exactly ``text``."""
    try:
        with open(path, "rb") as f:
            return f.read(len(text) + 1) == text
    except OSError:
        return False


def wire_ctl(app, win, launch, recorded):
    """WINCTL1: Evet starts jarvis_ctl hidden, like the shortcuts do; the window quits only once that process runs.
    VXBACK1FIX2: "geri" gets the commit that the question named, and geri alone judges it (VXBACK1FIX3): the window
    quits only once geri wrote that it is past its refusals, else it stays and the box of geri says why. CTL_FAIL is
    for a command that could not start. Returns the look at that, for the tick of the window; it never waits."""
    done, geri = False, None                            # geri: [process, sign file, its text, looks left]

    def leave():
        nonlocal done, geri
        done, geri = True, None
        win.setProperty("quitNow", True)

    def look():
        nonlocal geri
        if geri is None:
            return
        proc, sign, text, left = geri
        if launch._exited(proc):                        # first: whatever it wrote, nobody would open a window after this one
            geri = None
            if proc.poll() not in CTL_LINES:            # it died without a word of its own
                win.setProperty("notice", CTL_FAIL)
            return
        if may_close(sign, text) and win.quietMic() is True:   # a stop that fails is asked again at the next look
            leave()
            return
        geri[3] = left - 1
        if geri[3] <= 0:                                # a geri that comes later ends nothing: it refuses, this window is open
            geri = None

    def confirmed(cmd):
        nonlocal geri
        if done:                                        # one Evet, one process: the window is already on its way out
            return
        if geri is not None:
            win.setProperty("notice", CTL_BUSY)
            return
        proc, own = None, data_root()                   # ctl runs from the main checkout, also for a marked copy
        script = own and own / "scripts" / "jarvis_ctl.py"
        more, clear, sign = (), True, None
        if cmd == "geri" and own:
            more, sign = ("--commit", str(win.property("ctlCommit"))), own / "build" / "app" / "geri.txt"
            _gone(sign.unlink)                          # what an earlier geri left is no answer to this one
            clear = _gone(sign.lstat)
        if clear and recorded and script and script.is_file():   # without our own record ctl could not tell which window to wait for
            if win.quietMic() is not True:              # WINTRAY2D: a stop that fails keeps the window; Evet can be asked again
                return
            python = Path(sys.executable).with_name("pythonw.exe")
            proc = launch._start(launch.run, [str(python if python.is_file() else sys.executable), str(script), cmd,
                                              "--root", str(own), "--from-window", str(app.applicationPid()), *more])
        if proc is None or type(proc) is launch.Refused or (sign is None and launch._exited(proc)):
            win.setProperty("notice", CTL_FAIL)         # a geri that has already refused is for look(): it had its own box
            return
        if sign is None:
            leave()
            return
        geri = [proc, sign, f"{app.applicationPid()} {more[1]}\n".encode("ascii"), CTL_TICKS]
        look()
    win.ctlConfirmed.connect(confirmed)
    win.setProperty("ctlReady", True)
    return look


def network_door(launch, path):
    """SETTINGS1: the (address, port) the service of this machine is set to listen on for other PCs, read from its own
    config file; ("", 0) = the network door is closed, None = not known. The set address, not a live state."""
    load = getattr(getattr(launch, "service_config", None), "load", None)
    if load is None:
        return None
    config = load(str(path))
    address, port = getattr(config, "remote_bind", None), getattr(config, "port", None)
    if type(address) is not str or type(port) is not int:   # a Refusal: a file that cannot be read says nothing
        return None
    return (address, port) if address else ("", 0)


def stow(app, win, tray, before=None):
    """WINTRAY2: close hides into the tray; Aç (or a second start) shows. SETTINGS1: Ayarlar shows the settings page,
    a second one the talk again. WINCTL1: the other two ask in the window; one whose service is elsewhere (no
    ctlReady) has nothing to restart, and Kapat quits it like the ring menu. VXBACK1: ``before`` names the version
    before or gives None; without one, or with the service elsewhere, its entry is grey."""
    def show():
        win.stay()  # a close fade that still runs would hide it again: an active window gets no activation change
        win.show()
        win.raise_()
        win.requestActivate()
    asked = None                          # "geri" while the open question is the one of this menu's geri

    def over():                           # VXBACK1FIX3: every question opens through ctlAsk, so another one ends it
        nonlocal asked
        asked = None

    def settings():
        show()
        win.setProperty("settingsAsk", True)

    def restart():
        show()
        if win.property("ctlReady") is True:
            win.setProperty("ctlAsk", "restart")
        else:
            win.setProperty("notice", CTL_ELSEWHERE)

    def close():
        if win.property("ctlReady") is True:
            show()
            win.setProperty("ctlAsk", "stop")
        else:
            win.setProperty("quitNow", True)

    def older():
        return before() if win.property("ctlReady") is True else None

    def back():
        nonlocal asked
        found = older()                   # again: the menu can stand open while the switch file changes
        if found is None:
            return
        kept = asked == "geri" and win.property("ctlFrom") is not None
        show()
        if not kept:                      # an open question keeps the version it names
            win.setProperty("ctlVersion", found[0])
            win.setProperty("ctlCommit", found[1])
        win.setProperty("ctlAsk", "geri")
        asked = "geri"                    # after over(), which every new question calls
    win.ctlAskChanged.connect(over)
    icon, own = tray.picture(app, ICON)
    if not own:
        print(f"tray: {ICON.name} missing or unreadable, standard icon used", file=sys.stderr)
    app.setWindowIcon(icon)
    win.setIcon(icon)
    made = tray.make(app, icon, show, restart, close, settings, back, before and older)
    if made.isSystemTrayAvailable():  # else nothing could bring a hidden window back
        app.setQuitOnLastWindowClosed(False)
        win.setProperty("stowable", True)
    return show, made


class _OnceStore:
    """E3VIEW1: which alert this window process has notified about, in memory only: a restarted window may tell an
    alert that is still open once more. claim() is one atomic step (dict.setdefault) and is never given back."""

    def __init__(self):
        self._claimed = {}

    def claim(self, alert_id, channel):
        mine = object()
        return self._claimed.setdefault((alert_id, channel), mine) is mine


def wire_alert(face, icon, tray, store, mode="shadow"):
    """E3VIEW1: the alert the view shows at step "toast" goes to tray.notify, once per alert (the store's claim).
    shadow shows nothing. main passes "live" (VYTOAST1): a silent service shows the window no alert, so it is the one
    switch. No sound and no voice here (Salih, 23 Dec 12:40).
    Only a refusal's code is printed, never the alert. Returns the listener, None without a view."""
    changed = getattr(face, "alertChanged", None)
    if changed is None:
        return None

    def tell():
        try:
            alert = face.alert
            if alert.get("step") != "toast":
                return
            got = tray.notify(icon, alert["id"], alert["text"], store, mode)
            reason = getattr(got, "reason", None)
        except Exception:  # a listener that raises would only fill the log, with the alert's words in it
            reason = "internal"
        if reason is not None and reason != "already_claimed":
            print(f"alert: not notified, {reason}", file=sys.stderr)
    changed.connect(tell)
    tell()  # the first view may have come before the icon
    return tell


@ui_gc.uninstalled_after   # main's frame is gone then: the window it dropped is freed on the UI thread
def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    try:
        import jarvis.face.appid as appid  # APPID1: lazy; the client-only face pack ships without it
    except ImportError:
        appid = None
    refused = appid.set_process_id() if appid else None  # before the first window: Windows reads it then
    if refused is not None:
        print(f"appid: {refused.reason}", file=sys.stderr)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    ui_gc.install(app)
    QQuickStyle.setStyle("Basic")
    engine = QQmlApplicationEngine()
    if "--check" in argv:
        build(engine, sample_service(), lambda: 0.0, MemoryStore(), sample=True)
        return 0
    if "--shots" in argv:
        i = argv.index("--shots")
        directory = argv[i + 1] if i + 1 < len(argv) else ""
        targets = {name: shots_target(directory, name) for name in SHOTS}
        if not directory or None in targets.values():
            print("--shots: refused path", file=sys.stderr)
            return 2
        targets["ring"].parent.mkdir(parents=True, exist_ok=True)
        win, _face = build(engine, sample_service(), lambda: 0.0, MemoryStore(),
                           [(0, 0, 1920, 1040)], 1.0, sample=True)
        win.setProperty("reducedMotion", True)
        win.show()
        saved = []
        for name in SHOTS:
            win.go(name)
            for _ in range(5):
                app.processEvents()
            saved.append(QQuickWindow.grabWindow(win).save(str(targets[name])))
        if not all(saved):
            print("--shots: save failed", file=sys.stderr)
            return 1
        return 0
    log = first = None
    if "--first-log" in argv:                           # FIRSTANSWIRE1: no flag, no measuring and no file
        log = first_log_path("".join(argv[argv.index("--first-log") + 1:][:1]))
        if log is None:
            print("--first-log: refused path", file=sys.stderr)
            return 2
    instance = None
    root = data_root()
    if root is None:                                    # before any lock or file: nothing may land in the copy
        say(NO_HOME)
        return 2
    if isinstance(app, _REAL_APP):   # WINTRAY2: a stubbed app (tests) owns no lock, note or tray
        try:
            import jarvis.face.tray as tray  # lazy: the client-only pack may lack it
            instance = lock_or_show(root, time.monotonic, time.sleep)
        except (ImportError, OSError) as error:   # no tray module or no lock: a plain window, where X quits
            print(f"single_instance: off, {error}", file=sys.stderr)
        else:
            if instance is True:          # a shell already runs for this root and showed itself: never open a second
                return 0
            if instance is False:             # it took the note and ended: no window is there
                say(ENDED)
                return 4
            if instance is None:
                say(BUSY)
                return 3

    def local_factory():
        try:
            # lazy + ImportError: the client-only face pack (dev/face_pack) ships without local_service
            from jarvis.face import local_service
            if not SERVICE_OFF_SCREEN:
                return local_service.LocalService.default(root, _NoBrain())
            lock = local_service.InstanceLock.take(root / "talk" / "state", "face-probe")  # LOCALOFF1: probe only
            if type(lock) is not local_service.InstanceLock:
                return lock  # held: a running service or another window owns talk/state
            lock.release()  # free: no service runs, and the window builds none itself
            return connect.ServiceOffService()
        except (ImportError, Exception):                # no local service or any build failure -> not local
            return None

    choice = connect.choose(connect.keystore.default(), net_client.RemoteService, local_factory,
                            sample="--sample" in argv, sample_source=sample_service,
                            pair_factory=net_client.RemoteService)
    if choice.mode == "unpaired" and choice.service.reason == "busy":   # one window per process: the service lock
        say(BUSY)
        return 3
    lock = None
    if choice.mode != "local":                          # remote, unpaired and sample windows hold the window lock
        window_lock = SAMPLE_LOCK if str(root) == str(ROOT) else root / "talk" / "state" / SAMPLE_LOCK.name
        window_lock.parent.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(window_lock))
        if not lock.tryLock(0):
            say(BUSY)
            return 3
    try:
        import jarvis.run_registry as run_registry  # WINCLOSE2: lazy; the client-only face pack ships without it
    except ImportError:
        run_registry = None
    recorded = False
    if run_registry is not None:                        # WINCLOSE2: only a window that will show; Kapat ends it by identity
        registered = run_registry.register(root, "shell")
        if type(registered) is run_registry.Refused:
            print(f"run_registry: {registered.reason}", file=sys.stderr)
        else:
            recorded = True
    if log is not None:
        try:
            import jarvis.first_answer as first_answer  # FIRSTANSWIRE1: lazy; the client-only face pack ships without it
            first = FirstLog(first_answer.FirstAnswer(), time.monotonic_ns, log)
        except ImportError:
            print("--first-log: jarvis.first_answer is missing, nothing is recorded", file=sys.stderr)
        except OSError:
            print("--first-log: the file already exists or cannot be created, nothing is recorded", file=sys.stderr)
    win, _face = build(engine, choice.service, time.monotonic,
                       FileStore(root / "talk" / "state" / "ring.json"), sample=choice.mode == "sample", wall=time.time,
                       first=first, outputs=None if choice.mode == "sample" else user_outputs())
    win.setProperty("connectMode", choice.mode)
    win.setProperty("connectAddress", choice.address)
    if _face is not None:                               # build always returns a face; a stubbed build may not
        _face.setConnection(choice.mode, choice.address)
    try:
        import jarvis.face.launch as launch  # LOCALOFF1: lazy; the client-only face pack may ship without it
    except ImportError:
        launch = None
    if _face is not None and launch is not None:
        def start_service():  # worker thread: the SVCLAUNCH1 service start, "" once loopback answers
            port = launch.start(root, launch.run, time.monotonic, launch.probe, time.sleep)
            return launch.FAIL.format(port.reason) if type(port) is launch.Refused else ""

        def switch_service():  # Qt thread: re-choose; the started service paired this machine on loopback
            try:
                again = connect.choose(connect.keystore.default(), net_client.RemoteService, (lambda: None), sample="--sample" in argv, sample_source=sample_service, pair_factory=net_client.RemoteService)
                if again.mode != "remote" or again.address != view.LOCAL_ADDRESS:
                    return launch.FAIL.format("config")
                win.setProperty("connectMode", again.mode)
                win.setProperty("connectAddress", again.address)
                return again.service
            except Exception:
                return launch.FAIL.format("config")

        _face.setServiceStarter(start_service, switch_service)
    if _face is not None:
        def switch_paired():  # SETTINGS1, Qt thread: re-choose; the pairing just saved the key and the address
            again = connect.choose(connect.keystore.default(), net_client.RemoteService, (lambda: None),
                                   pair_factory=net_client.RemoteService)
            if again.mode != "remote":
                return None
            win.setProperty("connectMode", again.mode)
            win.setProperty("connectAddress", again.address)
            return again.service, again.address

        def dictate(service):  # LocalService has no upload yet: local dictation stays off
            if mic is not None:
                _face.setDictation(_mic, callable(getattr(service, "upload", None)))

        _face.setPairSwitch(switch_paired, dictate)
        _face.setDoorReader(lambda: network_door(launch, root / "talk" / "state" / "service.json"))
    binding, hotkey_bind = None, None
    try:                                                # a pack without the Qt mic or the key binder keeps the button off
        import jarvis.face.mic as mic
        import jarvis.face.mic_qt as mic_qt
        import jarvis.face.hotkey_bind as hotkey_bind
        try:                                            # mic_qt imports it lazily; probe here so talkAvailable is False
            import PySide6.QtMultimedia  # noqa: F401
        except Exception:
            print("QtMultimedia yok: dikte kapalı, yazı çalışır", file=sys.stderr)  # once, at window start
            raise
    except Exception:                                   # ImportError, or a broken Qt DLL raising otherwise: window still starts
        mic = None
    if _face is not None and mic is not None:
        talk = root / "talk"

        def _mic():
            spool = talk / "mic"
            spool.mkdir(parents=True, exist_ok=True)
            return mic.MicSession(mic_qt.QtSource(), time.monotonic, talk_root=talk, temp_dir=spool)
        has_upload = callable(getattr(choice.service, "upload", None))  # LocalService has none yet: local dictation stays off
        _face.setDictation(_mic, choice.mode in ("local", "remote") and has_upload)
    engine.quit.connect(app.quit)
    if instance is not None:
        here = choice.mode in ("local", "service_off") or choice.mode == "remote" and choice.address == view.LOCAL_ADDRESS
        answer = None
        if here and launch is not None and run_registry is not None:   # WINCTL1: only where the service is this machine's
            answer = wire_ctl(app, win, launch, recorded)
        _show, icon = stow(app, win, tray, lambda: version_before(data_root()))

        def look():
            if answer is not None:
                answer()
            if win.property("quitting") is not True and take_note(root):   # a window on its way out answers nobody
                _show()
        icon.on_tick = look
        icon.show()
        wire_alert(_face, icon, tray, _OnceStore(), "live")
    win.show()
    if instance is not None:
        tick = icon.startTimer(NOTE_TICK_MS)
    if _face is not None and hotkey_bind is not None:
        available = False

        def sync_hotkey():
            nonlocal available, binding
            now_available = _face.talkAvailable
            if now_available == available:
                return
            available = now_available
            held = binding
            if held is not None:  # false edge: release; true edge: retry a detach the OS refused before any attach
                held.detach()
                if held.state == "off":  # a refused unregister keeps the key, so the binding stays for a retry
                    binding = None
            if available and binding is None:
                candidate = hotkey_bind.attach(app, _face.talkToggle)
                if isinstance(candidate, hotkey_bind.Binding):
                    if candidate.state != "active":
                        candidate.detach()  # Release the binder's cache so the next edge can retry.
                    if candidate.state != "off":
                        binding = candidate

        _face.dictChanged.connect(sync_hotkey)
        sync_hotkey()
    code = app.exec()
    if instance is not None:
        icon.killTimer(tick)                            # a start from here on waits for the lock
        icon.hide()
    if _face is not None and hotkey_bind is not None:
        _face.dictChanged.disconnect(sync_hotkey)
    if binding is not None and binding.state != "off":  # The binder normally detaches on aboutToQuit; retry if refused.
        binding.detach()
    if lock is not None:
        lock.unlock()
    if instance is not None:
        instance.unlock()                               # last: the next start needs the window lock too
    return code


if __name__ == "__main__":
    raise SystemExit(main())
