"""Draw every face visual-check sample offscreen and compare it with its approved baseline (FACESHOTRUN1).

    python dev/face_qa/run_shots.py --out DIR [--only NAME]

Writes DIR/<name>.png only. When dev/face_qa/baseline/<name>.png exists it is compared through
dev/face_qa/compare.py at its defaults (tolerance 8, any differing pixel is a diff). Exit 0 when clean,
1 on any QML warning, load error or bad argument, 2 on a diff (1 wins over 2). Never writes or updates a
baseline: approving one is a human step. --qml-dir / --baseline-dir are test seams (default: main's).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import NamedTuple

os.environ["QT_QPA_PLATFORM"] = "offscreen"  # for this process itself; the only environment touch
REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from PySide6.QtCore import (  # noqa: E402
    Property, QCoreApplication, QEvent, QObject, QtMsgType, QUrl, qInstallMessageHandler)
from PySide6.QtGui import QFontDatabase, QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlComponent, QQmlEngine  # noqa: E402
import PySide6.QtQuick  # noqa: E402,F401  -- side effect: create() returns a QQuickWindow

from dev.face_qa.compare import MAX_BYTES, Refusal, compare  # noqa: E402
from dev.face_qa.fake_face import FakeFace, _prop  # noqa: E402
from jarvis.face import view  # noqa: E402
from jarvis.face.shot_samples import samples  # noqa: E402
from jarvis.face.tokens import FONT_DIR, as_qml_dict  # noqa: E402

QML = REPO / "jarvis" / "face" / "qml"
BASELINE = REPO / "dev" / "face_qa" / "baseline"
_T = as_qml_dict()
_CARD = (880, 1000)
SIZES = ((1920, 1080), (1920, 1200))  # the window sizes a canvas sample (f<frame>_) is checked at
_FULL = SIZES[0]
# The full-screen layout is not on main (FaceWindow.qml draws neither pane nor rail): each is drawn alone.
_PANE = (_T["size_pane"], 1080)
_RAIL = (_T["size_rail"], 1080)
SURFACES = {  # sample name -> (QML file or None for "no surface", window width, height)
    "card_plan_local": ("ApprovalCard.qml", *_CARD),
    "card_security_remote": ("ApprovalCard.qml", *_CARD),
    "card_decided": ("ApprovalCard.qml", *_CARD),
    "notice_error": ("NoticeBar.qml", *_CARD),
    "notice_secret": ("NoticeBar.qml", *_CARD),
    "pair_start": ("PairScreen.qml", *_CARD),
    "pair_failed": ("PairScreen.qml", *_CARD),
    "pair_done": ("PairScreen.qml", *_CARD),
    "pair_code": ("PairCodeCard.qml", *_CARD),
    "pane_kalanlar": ("RightPane.qml", *_PANE),
    "pane_konveyor": ("RightPane.qml", *_PANE),
    "rail_four_topics": ("TopicRail.qml", *_RAIL),
    "status_each_tone": (None, 0, 0),  # main has no header-status surface yet
    # FACECILA12: canvas frames 1 Main .. 7 Kisayol, drawn at each SIZES entry (default the first).
    "f1_header_full": ("Header.qml", *_FULL),
    "f1_header_reader": ("Header.qml", *_FULL),
    "f1_turn_blocks": ("ReadingView.qml", *_FULL),
    "f1_salih_long": ("ReadingView.qml", *_FULL),
    "f1_salih_short": ("ReadingView.qml", *_FULL),
    "f1_reply_actions": ("ReadingView.qml", *_FULL),
    "f1_turns_collapsed": ("ReadingView.qml", *_FULL),
    "f1_turn_read_minutes": ("ReadingView.qml", *_FULL),
    "f2_card_basis": ("ApprovalCard.qml", *_FULL),
    "f2_notice_info": ("NoticeBar.qml", *_FULL),
    "f3_ring_idle": ("StatusRing.qml", *_FULL),
    "f3_ring_listening": ("StatusRing.qml", *_FULL),
    "f3_ring_needs_you": ("StatusRing.qml", *_FULL),
    "f4_rail_recap": ("TopicRail.qml", *_FULL),
    "f5_composer_idle": ("Composer.qml", *_FULL),
    "f5_composer_typing": ("Composer.qml", *_FULL),
    "f5_composer_listening": ("Composer.qml", *_FULL),
    "f5_composer_understood": ("Composer.qml", *_FULL),
    "f5_talk_available": ("Composer.qml", *_FULL),
    "f6_konveyor_quota": ("RightPane.qml", *_FULL),
    "f7_dock_open": ("RingDock.qml", *_FULL),
    "f7_dock_closed": ("RingDock.qml", *_FULL),
}
_HOSTS = {  # sized from root: the unshown window's contentItem is still 0 x 0
    "ApprovalCard.qml": "ApprovalCard { x: 24; y: 24; width: root.width - 48; card: root.first(face.cards) }",
    "NoticeBar.qml": "NoticeBar { x: 24; y: 24; width: root.width - 48; notice: root.first(face.notices) }",
    "PairScreen.qml": "PairScreen { width: root.width; height: root.height }",
    "PairCodeCard.qml": "PairCodeCard { width: root.width; height: root.height }",
    "RightPane.qml": ("RightPane { height: root.height; kalanlarItem: Component { RemainingTab {} }\n"
                      "  konveyorItem: Component { BoardTab {} } }"),
    "TopicRail.qml": "TopicRail { height: root.height }",
    "Header.qml": "Header { width: root.width; full: true }",
    "f1_header_reader": "Header { width: root.width; full: false }",  # a sample name picks its own host
    "ReadingView.qml": "ReadingView { x: (root.width - width) / 2; width: 720; height: root.height }",
    "Composer.qml": 'Composer { x: 24; y: root.height - height - 24; width: root.width - 48; variant: "window" }',
    "RingDock.qml": "RingDock { x: 24; y: 24; width: root.width - 48; height: root.height - 48 }",
    # frame 3 shows the ring states large; at its dock size a 10px grid sees only the background
    "StatusRing.qml": ("StatusRing { x: (root.width - size) / 2; y: (root.height - size) / 2; size: 480; "
                       'mood: typeof face.ring === "string" ? face.ring : "idle" }'),
    # frame 7 dock, 3x from its corner: the closed dock is a ring, its mic and a button (talkAvailable set), too small for the blank check
    "f7_dock_open": ("Item { width: root.width; height: root.height; scale: 3; "
                     "transformOrigin: Item.BottomRight; RingDock {} }"),
    "f7_dock_closed": ("Item { width: root.width; height: root.height; scale: 3; "
                       "transformOrigin: Item.BottomRight; RingDock {} }"),
}
_COMPOSER = {"state": "empty", "text": "", "canSend": False, "sendReason": "internal", "talkLabel": "Konuş",
             "elapsed": -1, "mode": "yazili", "corrections": [], "splitNote": ""}  # view.py's empty composer
_ROW = {"kind": "text", "who": "", "sourceLabel": "", "time": "", "voiceSeconds": -1, "readMinutes": 0,
        "blocks": [], "cardId": "", "chips": [], "system": False}


class ShotFace(FakeFace):
    """FakeFace plus the header, reader, composer and ring bindings the canvas samples read (FACECILA12)."""

    status = Property("QVariantMap", lambda s: {"word": "", "tone": "", **s.get("status", {})}, constant=True)
    composer = Property("QVariantMap", lambda s: {**_COMPOSER, **s.get("composer", {})}, constant=True)
    link = _prop("link", str, "ok")
    talkAvailable = _prop("talkAvailable", bool, False)
    attachAvailable = _prop("attachAvailable", bool, False)
    levels = _prop("levels", list, [])

    def __init__(self, values):
        super().__init__(values)
        self._rows = view.Rows(self)  # the real list model: ReadingView needs its roles
        self._rows.apply([{**_ROW, **r, "entryId": str(k)} for k, r in self.get("rows", {}).items()
                          if isinstance(r, dict)])

    rows = Property(QObject, lambda s: s._rows, constant=True)
_FIRST = ("function first(m) { var k = m && typeof m === 'object' ? Object.keys(m) : []; "
          "return k.length ? m[k[0]] : ({}) }")
_HEARD: list[str] = []
_APP: list = []  # keeps the app alive
_FONTS_LOADED = False


class Shot(NamedTuple):
    state: str  # drawn / no surface / failed
    problems: tuple[str, ...]  # QML warnings and load errors
    path: Path | None


def _hear(kind, context, text) -> None:
    from_qml = (context.file or "").endswith(".qml") or (context.category or "").startswith("qml")
    if kind != QtMsgType.QtDebugMsg and (from_qml or re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", text)):
        _HEARD.append(str(text))


def _ready() -> None:
    """One QGuiApplication and the bundled fonts (FONTS1: tokens.FONT_DIR, loaded as jarvis/ui/typography does)."""
    global _FONTS_LOADED
    if QGuiApplication.instance() is None:
        _APP.append(QGuiApplication([]))
    if not _FONTS_LOADED:
        for font in sorted(FONT_DIR.glob("*.ttf")):
            QFontDatabase.addApplicationFont(str(font))
        _FONTS_LOADED = True


def _flush() -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _stem(name, size):
    """PNG name: <name> at the sample's own size, <name>_<w>x<h> at the other window size."""
    own = tuple(SURFACES.get(name, (None, 0, 0))[1:])
    return name if size is None or tuple(size) == own else f"{name}_{size[0]}x{size[1]}"


def _draw(name, values, out_dir, qml_dir, size):
    file, width, height = SURFACES[name]
    width, height = size or (width, height)
    face = ShotFace(values)  # held until teardown ends: the context property does not keep it alive
    engine = QQmlEngine()
    engine.rootContext().setContextProperty("face", face)
    host = (f"import QtQuick\nWindow {{ id: root; width: {width}; height: {height}; "
            f"color: face.tokens.color_base || \"black\"\n  {_FIRST}\n  {_HOSTS.get(name) or _HOSTS[file]}\n}}\n")
    comp = QQmlComponent(engine)
    comp.setData(host.encode(), QUrl.fromLocalFile(str(Path(qml_dir) / "ShotHost.qml")))
    window = comp.create()
    if window is None:
        errors = [e.toString() for e in comp.errors()] or ["surface did not load"]
        engine.deleteLater()
        _flush()
        return None, errors
    QGuiApplication.processEvents()
    image = window.grabWindow()  # the one forced polish + render; no timers
    path = Path(out_dir) / f"{_stem(name, size)}.png"
    saved = not image.isNull() and image.save(str(path), "PNG")
    window.deleteLater()
    _flush()
    engine.deleteLater()
    _flush()
    del face
    return (path, []) if saved else (None, ["image could not be rendered or saved"])


def shoot(name, values, out_dir, qml_dir=QML, size=None) -> Shot:
    """Draw one sample into out_dir/<name>.png, or <name>_<w>x<h>.png at a size not its own -> Shot; never raises."""
    try:
        if SURFACES.get(name, (None,))[0] is None:
            return Shot("no surface", (), None)
        if size is not None and size not in SIZES:
            return Shot("failed", ("size not offered",), None)
        _ready()
        _HEARD.clear()
        previous = qInstallMessageHandler(_hear)
        try:
            path, errors = _draw(name, values, out_dir, qml_dir, size)
        finally:
            qInstallMessageHandler(previous)
        problems = tuple(errors) + tuple(_HEARD)
        return Shot("drawn" if path else "failed", problems, path)
    except Exception as exc:  # noqa: BLE001 - public function never raises
        return Shot("failed", (f"draw failed: {type(exc).__name__}",), None)


def check(png, baseline):
    """-> ("no baseline", None) / ("compared", Result) / ("refused", Refusal); never raises."""
    try:
        if not baseline.is_file():
            return "no baseline", None
        if baseline.stat().st_size > MAX_BYTES or png.stat().st_size > MAX_BYTES:
            return "refused", Refusal("image over 20 MB")
        result = compare(baseline.read_bytes(), png.read_bytes())
        return ("refused" if isinstance(result, Refusal) else "compared"), result
    except Exception as exc:  # noqa: BLE001 - public function never raises
        return "refused", Refusal(f"baseline unreadable: {type(exc).__name__}")


def _say(text) -> None:
    print(str(text).encode("ascii", "backslashreplace").decode("ascii"))


def _dir_arg(raw):
    """--out / --qml-dir / --baseline-dir text -> Path, or None when unusable (UNC/device paths refused)."""
    if not isinstance(raw, str) or not raw.strip() or any(c < " " for c in raw):
        return None
    path = Path(raw)
    if path.drive.startswith(("\\", "/")):
        return None  # no network or device path
    path = path.resolve()
    return None if path.exists() and not path.is_dir() else path


def _main(args) -> int:
    out = _dir_arg(args.out)
    qml_dir = QML if args.qml_dir is None else _dir_arg(args.qml_dir)
    base = BASELINE if args.baseline_dir is None else _dir_arg(args.baseline_dir)
    if out is None or qml_dir is None or base is None:
        _say("refused: --out (and --qml-dir / --baseline-dir) must name a directory, not a file")
        return 1
    if out == base or out.is_relative_to(base):
        _say("refused: --out must not be the baseline folder (approving a baseline is a human step)")
        return 1
    table = samples()
    if args.only is not None and args.only not in table:
        _say(f"unknown sample: {args.only}")
        _say("names: " + ", ".join(table))
        return 1
    out.mkdir(parents=True, exist_ok=True)
    warned = differs = False
    rows, notes = [], []
    jobs = [(name, size) for name in ([args.only] if args.only is not None else list(table))
            for size in (SIZES if tuple(SURFACES.get(name, (None, 0, 0))[1:]) in SIZES else (None,))]
    for name, size in jobs:  # a window-sized (canvas) sample is drawn at both window sizes
        shot = shoot(name, table[name], out, qml_dir, size)
        label = _stem(name, size)
        warned = warned or bool(shot.problems) or shot.state == "failed"
        notes += [f"  {label}: {p}" for p in shot.problems]
        state, diff = shot.state, "-"
        if shot.path is not None:
            state, result = check(shot.path, base / f"{label}.png")
            if state == "compared":
                diff = f"{result.diff_ratio:.6f}"
                differs = differs or result.diff_ratio > 0.0
            elif state == "refused":
                warned = True  # an unreadable baseline is an error, not a diff
                notes.append(f"  {label}: baseline refused: {result.reason}")
        rows.append((label, str(len(shot.problems)), state, diff))
    width = max([22, *(len(r[0]) for r in rows)])  # a <name>_<w>x<h> label is longer than 22
    _say(f"{'name':<{width}} {'warnings':>8}  {'state':<12} diff")
    for name, count, state, diff in rows:
        _say(f"{name:<{width}} {count:>8}  {state:<12} {diff}")
    for note in notes:
        _say(note)
    return 1 if warned else 2 if differs else 0


def main(argv=None) -> int:
    """CLI entry -> exit 0 clean, 1 warning/load error/bad argument, 2 diff; never raises."""
    if argv is not None and not (isinstance(argv, (list, tuple)) and all(isinstance(x, str) for x in argv)):
        _say("refused: bad arguments")
        return 1
    parser = argparse.ArgumentParser(prog="python dev/face_qa/run_shots.py")
    parser.add_argument("--out", required=True)
    parser.add_argument("--only")
    parser.add_argument("--qml-dir", help=argparse.SUPPRESS)
    parser.add_argument("--baseline-dir", help=argparse.SUPPRESS)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 1
    try:
        return _main(args)
    except Exception as exc:  # noqa: BLE001 - CLI never raises
        _say(f"internal error: {type(exc).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
