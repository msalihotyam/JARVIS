"""FACESHELL1: the new PC window is a clickable empty shell (sample data, no backend).

* Three sizes in one window: ring only (always on top), small (420x560), large (content pane).
* The ring shows six states; a demo button cycles them; push-to-talk is press-and-hold.
* Every control is reachable by mouse; the bottom row fits at 420 wide; no size exceeds the screen.
* Nothing from the old window or the backend is imported; no file, network, microphone,
  clipboard or screen access; data/jarvis.db is never opened; it loads without a QML warning.
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import subprocess  # nosec B404 - runs this repo's own `python -m jarvis.face.shell --check`
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QObject, QPointF, Qt, QtMsgType, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtQuick import QQuickItem  # noqa: E402,F401 - items come back as QQuickItem
from PySide6.QtTest import QTest  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])

from jarvis import run_registry  # noqa: E402
from jarvis.face import shell  # noqa: E402
from jarvis.first_answer import FirstAnswer  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FACE = ROOT / "jarvis" / "face"
MOODS = ["idle", "listening", "understanding", "thinking", "speaking", "needs_you"]
BOTTOM = ["pttButton", "textInput", "attachButton", "replyVoice", "replyText"]

_SEEN: list[str] = []
_RECORD = [False]


def _audit(event: str, args: tuple) -> None:
    if not _RECORD[0]:
        return
    if event == "open" and ("jarvis.db" in str(args[0]) or re.search(r"[wax+]", str(args[1] or ""))):
        _SEEN.append(f"{event} {args[0]!r} {args[1]!r}")
    elif event.split(".")[0] in ("socket", "sqlite3", "subprocess", "urllib", "http", "winreg"):
        _SEEN.append(event)


sys.addaudithook(_audit)


def pump(ms: int = 30) -> None:
    QTest.qWait(ms)


SHELL_IMPORTS = {"__future__", "os", "sys", "pathlib", "PySide6.QtQml", "PySide6.QtGui"}
# Pure computation only (FACEGEO1 geometry, FACEMD1, FACETOKENS1, FACECOMP1): no file, network, process or thread.
PURE_IMPORTS = {"math", "fractions", "decimal", "typing", "dataclasses", "enum", "functools", "itertools",
                "operator", "collections", "collections.abc", "re", "string", "unicodedata", "types", "json",
                "urllib.parse"}  # string parser only; urllib / urllib.request / http / socket stay refused
# FACEDEV1 device registry: exactly what devices.py imports (one state file, hashes, codes); no network.
DEVICES_IMPORTS = {"__future__", "argparse", "base64", "contextlib", "dataclasses", "hashlib", "hmac", "json", "os",
                   "pathlib", "re", "secrets", "sys", "tempfile", "threading", "time", "unicodedata",
                   "msvcrt", "fcntl"}  # DEVREGFIX2: the OS lock on devices.writer.lock, nothing else (test below)
# FACEBIND1 local service: exactly what local_service.py imports (one log file, one lock file, one thread); no network.
LOCAL_SERVICE_IMPORTS = {"jarvis.face.voice_cmd", "jarvis.router_tr", "__future__", "json", "os", "queue", "secrets", "threading", "time", "pathlib", "msvcrt", "fcntl",
                         "jarvis.talk_packet",  # N5REFEED1
                         "jarvis.brain_port", "jarvis.brain_standby", "jarvis.face.port", "jarvis.talk_boundary", "jarvis.talk_core",
                         # FACEPANEHOOK1 pane feed: board file, topics and remaining doc through pane_feed.
                         "jarvis.face.board_src", "jarvis.face.pane_feed", "jarvis.talk_topics_src", "jarvis.talk_focus",
                         "jarvis.voice_job",  # VOICEWIRE1: pure rows for a spoken start or correction, no I/O
                         # SPEAKBLOB0 in-memory per-device outbox for the local window's in-process fetch.
                         "jarvis.face.outbox", "jarvis.face.jobs_view", "jarvis.job_registry", "jarvis.conv_request",
                         "jarvis.owned_process",  # AC2WIRE1: start_owned, the one child start
                         "jarvis.brain_warm",  # E1WIRE2: the pure rule of the warm session
                         "jarvis.correction_target",  # AC3WIRE1: decides only, from a closed list of phrases
                         "jarvis.brain_local",  # E1LOCALWIRE1: answers the time and the date, reads and starts nothing
        "jarvis.face.proposals",
        "jarvis.as_picture",  # ASIMAGE2: pure words check, does his message ask for the answer as a picture
        "jarvis.output_file"}  # CHATFILEWIRE1: reads the one file of a reply for output_get


def _imports(source: str):
    """(module, imported names) for every import statement in the source."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from ((a.name, {a.name}) for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield node.module, {a.name for a in node.names}


def _msvcrt_uses(source: str) -> set[str]:
    """The msvcrt names the source calls; any other mention of msvcrt (alias, getattr, text) comes back as its code."""
    tree = ast.parse(source)
    fine, uses = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            fine |= {id(a) for a in node.names if a.name == "msvcrt" and a.asname is None}
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and isinstance(node.func.value, ast.Name) and node.func.value.id == "msvcrt"):
            fine.add(id(node.func.value))
            uses.add(node.func.attr)
    for node in ast.walk(tree):
        texts = [value for _field, value in ast.iter_fields(node) if isinstance(value, (str, bytes))]
        if id(node) not in fine and any("msvcrt" in str(text).lower() for text in texts):
            uses.add(ast.unparse(node))
    return uses


# FACEKEY1 key store only: the stdlib it uses (DPAPI through plain "import ctypes"); no network, no process.
KEYSTORE_IMPORTS = {"__future__", "ipaddress", "json", "os", "sys", "tempfile", "dataclasses", "ctypes"}
APP_HOME_ROWS = {(name, "jarvis.app_home") for name in ("launch.py", "autostart.py", "shell.py")}  # E7HOME3 exact
BOARD_IMPORTS = {"dataclasses", "datetime", "json", "pathlib", "re", "stat", "jarvis.app_home"}  # E7HOME3: the home of a marked copy
# FACECONF1 service settings loader: exactly what service_config.py imports; no network, no process.
SERVICE_CONFIG_IMPORTS = {"__future__", "ipaddress", "json", "os", "unicodedata", "dataclasses"}
# FACELOCAL1 local pairing only: pure logic over the injected registry and key store; no network, no ctypes.
LOCAL_PAIR_IMPORTS = {"__future__", "dataclasses", "jarvis.face.devices", "jarvis.face.keystore"}
MIC_IMPORTS = {"collections", "dataclasses", "itertools", "math", "os", "stat", "struct", "tempfile",
               "threading", "wave"}
# FACEMICQT1: mic_qt.py imports exactly these QtMultimedia names, lazily inside its default factory.
MIC_QT_LAZY = ("PySide6.QtMultimedia", {"QAudioFormat", "QAudioSource", "QMediaDevices"})
# FACEMICQT1FIX: mic_qt.py queues an off-thread stop onto the device's Qt thread with exactly these names.
MIC_QT_CORE = ("PySide6.QtCore", {"QThread", "QTimer"})
# FACEPLAYQT1 speaker output, all lazy: the sink + format + device, the in-memory buffer, the deferred refusal.
SPEAK_OUT_QT_LAZY = ("PySide6.QtMultimedia", {"QAudio", "QAudioFormat", "QAudioSink", "QMediaDevices"})
SPEAK_OUT_QT_CORE = ("PySide6.QtCore", {"QBuffer", "QByteArray", "QIODevice"})
SPEAK_OUT_QT_TIMER = ("PySide6.QtCore", {"QTimer"})
# FACEWIRE1C pure wire codec: bytes <-> port records; no socket, no HTTP, no file, no process.
WIRE_IMPORTS = {"json", "re", "jarvis.face.port"}
# FACECONNECT1 service choice: decides only; the shell injects the factories (no net_client, no network here).
CONNECT_IMPORTS = {"jarvis.face.keystore", "jarvis.face.port"}
# FACENETC1C remote service: plain HTTP via urllib/http.client to one checked address; bytes only through wire.
NET_CLIENT_IMPORTS = {"http.client", "threading", "time", "urllib.request", "jarvis.face.keystore",
                      "jarvis.face.port", "jarvis.face.wire"}
TIMEFMT_DATETIME_NAMES = {"datetime", "timedelta"}
# FACEREMSRC1B "what is left" reader: port.clean and timefmt only, on top of SHELL | PURE.
REMAINING_FACE_NAMES = {"port", "timefmt"}
CARD_VIEW_NAMES = {"clock", "left"}  # FACECARDVIEW1FIX: no file may use this pair for card_view
TALK_FLOW_FACE_NAMES = {"mic", "port"}  # FACETALK1: the dictation flow's two face siblings, nothing else
# FACEDICT1 service-side dictation: the port, the offline transcription queue and two stdlib modules; nothing else.
DICTATION_IMPORTS = {"collections", "time", "jarvis.face.port", "jarvis.talk_stt", "jarvis.engine_proc",
                     "jarvis.engine_conf"}  # STTENGINE1FIX2: the engine from engines.json
# FILEBLOB1 in-memory file store: one lock, the token source and the default clock; no port, disk, net or env.
FILE_BLOBS_IMPORTS = {"secrets", "threading", "time"}
# CONVRECEIPT1 control receipt reader: pure bytes in, no port, file, net, clock or datetime.
CONV_RECEIPTS_IMPORTS = {"dataclasses": {"dataclass"}, "json": {"json"}, "re": {"re"}}
# SPEAKBLOB0 per-device outbox: regex, one lock, the default clock and the frozen Refused record; no port, disk, net or log.
OUTBOX_IMPORTS = {"re", "threading", "time"}


NET_SERVER_IMPORTS = {"hashlib", "ipaddress", "socket", "threading", "time"}  # FACENET1: what net_server.py uses
NET_SERVER_FACE_NAMES = {"devices", "port", "wire"}
# FACEVIEW1 the window's one QML adapter: QtCore plus four pure face siblings, nothing else.
VIEW_IMPORTS = {"csv", "io", "math", "PySide6.QtCore",  # FACEEXPORT1: csv + io build the table export
                "jarvis.table_xlsx",  # TABLEXLSX2: the table's Excel bytes, no disk
                "PySide6.QtQml",  # ASTRA1AR: qmlRegisterSingletonType for the Theme singleton only
                "jarvis.face.composer", "jarvis.face.md_blocks", "jarvis.face.port",
                "jarvis.face.tokens", "jarvis.face.status_word", "jarvis.face.board_view", "jarvis.face.remaining",
                "jarvis.face.topics_view", "jarvis.face.card_view", "jarvis.face.notice_view",
                "jarvis.face.pair_form", "jarvis.face.pair_show", "jarvis.face.dict_bind",
                "jarvis.face.talk_flow", "jarvis.face.draft_split"}
VIEW_FACE_NAMES = {"composer", "md_blocks", "port", "tokens", "status_word", "board_view", "remaining", "topics_view",
                   "card_view", "notice_view", "pair_form", "pair_show", "dict_bind", "talk_flow", "draft_split",
                   "speak_player", "speak_out_qt", "dictate3"}
# FACEHOST1 service host: exactly what service_host.py imports, module -> imported names.
SERVICE_HOST_IMPORTS = {"__future__": {"annotations"}, "argparse": {"argparse"}, "signal": {"signal"},
                        "sys": {"sys"}, "threading": {"threading"}, "time": {"time"},
                        "secrets": {"secrets"}, "weakref": {"weakref"},  # AC2WIRE1
                        "dataclasses": {"dataclass"}, "pathlib": {"Path"},
                        "datetime": {"datetime", "timezone"},  # E3SERVICE1: the aware now of board.read
                        "shutil": {"disk_usage"},  # E7HOME3: the free disk of the data root, nothing that writes
                        "jarvis": {"attn_events", "attn_focus", "attn_ledger", "attn_plan", "attn_run",  # E3SERVICE1
                                   "attn_service", "attn_tiers", "ui_input",  # E3SERVICE1: the attention ladder, its facts
                                   "app_home",  # E7HOME3: the marker of a stored copy
                                   "app_version", "brain_choice", "brain_menu", "brain_runtime", "brain_standby", "conv_job_source", "conv_request", "day_summary", "dora_screen", "job_sources", "run_registry", "talk_attach_index", "talk_boundary", "talk_tg_in",
                                   "talk_tg_out", "talk_tg_wire", "talk_topics", "talk_tts", "tts_engine", "voice_decode",
                                   "card_flow", "n6_sensors", "work_queue", "work_supervisor", "work_usage",  # AC2WIRE1
                                   "clarify", "contract_dialog",  # AC7WIRE1: the dialog of a row without a brief
                                   "talk_card", "talk_card_source", "talk_card_store",  # AC2WIRE1RL
                                   "model_catalog",  # BRAINPICK4: the path of the catalog
                                   "card_command", "cmd_run", "shell_card"},  # CARDSHELL1
                        "jarvis.face": {"devices", "dictation", "file_blobs", "holo_view", "keystore", "local_pair", "local_service",
                                        "md_blocks", "net_server", "service_config", "tg_render", "board"}}  # E3SERVICE1: board, the quota


QML_BANNED = r"Clipboard|clipboard|grabWindow|grabToImage|FileDialog|FolderDialog|XMLHttpRequest|" \
             r"openUrlExternally|QtMultimedia|MediaDevices|AudioInput|Camera|LocalStorage|Qt\.labs|" \
             r"QtWebSockets|WebSocket|https?://|jarvis\.db|import \"\.\./|bridge\."


DIALOGS = (("exportDialog", "SaveFile"), ("attachFileDialog", "OpenFile"))   # FILEATT1: the two pinned dialogs


def _strip_export_dialog(text):
    """FACEEXPORT1FIX CDX F6 / FILEATT1: exactly two FileDialog declarations, the SaveFile exportDialog and the
    OpenFile attachFileDialog, in that order; only they are removed."""
    blocks = re.findall(r"\bFileDialog\s*\{[^{}]*\}", text)
    if (len(blocks) != len(DIALOGS) or len(re.findall(r"\bFileDialog\s*\{", text)) != len(DIALOGS)
            or text.count("fileMode") != len(DIALOGS)     # no other assignment, inside or outside the blocks
            or len(re.findall(r"\boptions\b", text)) != len(DIALOGS)):   # PPQML1: the same for the link option
        return None
    for block, (name, mode) in zip(blocks, DIALOGS):
        line = r"^\s*fileMode:\s*FileDialog\." + mode + r"\s*$"
        links = r"^\s*options:\s*FileDialog\.DontResolveSymlinks\s*$"    # PPQML1: required in both dialogs
        if (f'objectName: "{name}"' not in block or not re.search(line, block, re.M)
                or not re.search(links, block, re.M)):
            return None
        # FACEEXPORT1FIX3 CDX F6: only the declaration token, the fileMode line and the options line go; the body
        # stays scanned
        body = re.sub(links, "", re.sub(line, "", block, count=1, flags=re.M), count=1, flags=re.M)
        text = text.replace(block, body.replace("FileDialog", "", 1), 1)
    return text.replace("attachFileDialog", "attachPicker")   # the pinned name only; any other FileDialog stays


# FACESHELL2 window shell: exactly what shell.py imports, module -> imported names (one FaceView, geometry,
# the local service; QtQuick only for --shots grabWindow). Every other face file stays on SHELL | PURE.
SHELL_PY_IMPORTS = {"__future__": {"annotations"}, "json": {"json"}, "sys": {"sys"}, "time": {"time"},
                    "pathlib": {"Path"}, "PySide6.QtWidgets": {"QApplication"},  # WINTRAY2: was QtGui QGuiApplication
                    # FACESHELL2FIX3 F5: the sample instance lock; CHATFILEWIRE1: the opener's local URL and the two folders
                    "PySide6.QtCore": {"QLockFile", "QStandardPaths", "QUrl"},
                    "PySide6.QtGui": {"QDesktopServices"},     # CHATFILEWIRE1: "Aç" opens the checked copy here
                    "jarvis.output_file": {"jarvis.output_file"},        # CHATFILEWIRE1 (lazy): save, then read back
                    "jarvis.open_output": {"jarvis.open_output"},        # CHATFILEWIRE1 (lazy): the open checks
                    "jarvis.job_sources": {"jarvis.job_sources"},        # CHATFILEWIRE1 (lazy): the output folder
                    "jarvis.face.svg_paint": {"jarvis.face.svg_paint"},  # CHATFILEWIRE1 (lazy): the picture store
                    "jarvis.face.tg_render": {"jarvis.face.tg_render"},  # CHATFILEWIRE1 (lazy): draws in a child
                    "PySide6.QtQml": {"QQmlApplicationEngine"}, "PySide6.QtQuick": {"QQuickWindow"},
                    "PySide6.QtQuickControls2": {"QQuickStyle"},
                    "jarvis.face": {"geometry", "view"},
                    # FACECONNECT1: the service choice and its remote factory, module level (the walk is whole-file)
                    "jarvis.face.connect": {"jarvis.face.connect"}, "jarvis.face.net_client": {"jarvis.face.net_client"},
                    "jarvis.face.mic": {"jarvis.face.mic"}, "jarvis.face.mic_qt": {"jarvis.face.mic_qt"},
                    "jarvis.face.hotkey_bind": {"jarvis.face.hotkey_bind"},
                    "PySide6.QtMultimedia": {"PySide6.QtMultimedia"},
                    "jarvis.face.shot_attach": {"jarvis.face.shot_attach"},  # SHOTWIRE1: the paired window's shooter
                    "jarvis.face.ui_gc": {"jarvis.face.ui_gc"},  # UIGC1: the collector on the UI thread only
                    "jarvis.face.launch": {"jarvis.face.launch"},
                    "jarvis.face.tray": {"jarvis.face.tray"},  # WINTRAY2: lazy, real-app gate only
                    "jarvis.app_home": {"jarvis.app_home"},  # E7HOME3: the home of a marked copy (lazy)
                    "jarvis.app_switch": {"jarvis.app_switch"},  # VXBACK1: which version is before this one (lazy)
                    "jarvis.first_answer": {"jarvis.first_answer"},  # FIRSTANSWIRE1: the first-answer clock (lazy)
                    "jarvis.face.appid": {"jarvis.face.appid"},  # APPID1: the taskbar identity (lazy)
                    "jarvis.dora_shot": {"jarvis.dora_shot"},  # DORASHOT2: ask before a screenshot with a Dora window
                    "jarvis.run_registry": {"jarvis.run_registry"},  # WINCLOSE2: the shell identity record (lazy)
                    "jarvis.face.checked_open": {"local_path", "read_checked"}}  # PPSHELL2: the checked read, not os/stat
# FACESHELL2FIX2: local_service only lazily in main() under try/ImportError (placement: test_face_shell2, face_pack)
SHELL_PY_LAZY = ("jarvis.face", {"local_service"})
# FACEHOTKEYBIND1 talk key binding: exactly what hotkey_bind.py imports (the native filter, two hotkey siblings, a log).
HOTKEY_BIND_IMPORTS = {"__future__": {"annotations"}, "logging": {"logging"}, "sys": {"sys"},
                       "dataclasses": {"dataclass"},
                       "PySide6.QtCore": {"QAbstractNativeEventFilter", "QByteArray"},
                       "jarvis.face": {"hotkey", "hotkey_msg"}}
# FACESHOTCAP1 window screenshot attach: in-memory Qt encode plus one single-shot settle; no port, no disk, no net.
SHOT_ATTACH_IMPORTS = {"__future__": {"annotations"}, "dataclasses": {"dataclass"},
                       "PySide6.QtCore": {"QBuffer", "QEventLoop", "QIODevice", "Qt", "QTimer"},
                       "PySide6.QtGui": {"QImage"}}
# WINTRAY2 (Salih 21 Dec 10:48 option A): QtWidgets only in tray.py.
# WINTRAY2B-PSFIX (Salih 22 Dec 03:27, K222): QIcon, only in tray.py, for JARVIS's own picture; no other QtGui name.
TRAY_IMPORTS = {"PySide6.QtGui": {"QIcon"}, "PySide6.QtWidgets": {"QMenu", "QSystemTrayIcon"}}
# UIGC1 collector: exactly what ui_gc.py imports (the collector itself, wraps and one UI-thread timer).
UI_GC_IMPORTS = {"__future__": {"annotations"}, "functools": {"functools"}, "gc": {"gc"},
                 "PySide6.QtCore": {"QCoreApplication", "QTimer"}}
# CHATPIC1 picture check and picture store: exactly what each imports (an XML parser without Qt; no QtSvg in either).
SVG_CHECK_IMPORTS = {"__future__": {"annotations"}, "re": {"re"}, "dataclasses": {"dataclass", "field"},
                     "html": {"escape"}, "xml.parsers": {"expat"}}
SVG_PAINT_IMPORTS = {"__future__": {"annotations"}, "re": {"re"}, "threading": {"Lock"},
                     "PySide6.QtGui": {"QImage"}, "PySide6.QtQuick": {"QQuickImageProvider"},
                     "jarvis.face.svg_check": {"MAX_SIDE", "Refused", "whole_png"}}
# SVCLAUNCH1 launcher: exactly what launch.py imports (loopback probe, own-module process start, the config loader).
LAUNCH_IMPORTS = {"__future__": {"annotations"}, "socket": {"socket"}, "subprocess": {"subprocess"},
                  "sys": {"sys"}, "time": {"time"}, "dataclasses": {"dataclass"}, "pathlib": {"Path"},
                  "jarvis.app_home": {"jarvis.app_home"},  # E7HOME3: the home of a marked copy
                  "jarvis.face.service_config": {"jarvis.face.service_config"}, "jarvis.run_registry": {"jarvis.run_registry"}}
# SVCWATCH1 watcher: exactly what watch.py imports (state file, console signals, the launcher's runner and parser).
WATCH_IMPORTS = {"__future__": {"annotations"}, "json": {"json"}, "os": {"os"}, "signal": {"signal"},
                 "sys": {"sys"}, "time": {"time"}, "uuid": {"uuid"}, "pathlib": {"Path"},
                 "jarvis.face.launch": {"jarvis.face.launch"},
                 "jarvis.run_registry": {"jarvis.run_registry"}}
# SVCAUTOSTART1 logon registration: exactly what autostart.py imports (the per-user Run value via a lazy winreg).
AUTOSTART_IMPORTS = {"__future__": {"annotations"}, "sys": {"sys"}, "dataclasses": {"dataclass"},
                     "pathlib": {"Path"}, "winreg": {"winreg"},
                     "jarvis.app_home": {"jarvis.app_home"}}  # E7HOME3: the home of a marked copy
# TGRENDER1 phone image: own-module child process in a temp dir, offscreen Qt draw (lazy), the md_blocks caps.
TG_RENDER_IMPORTS = {"__future__": {"annotations"}, "json": {"json"}, "os": {"os"}, "sys": {"sys"},
                     "dataclasses": {"dataclass"}, "pathlib": {"Path"},
                     "subprocess": {"subprocess"}, "tempfile": {"TemporaryDirectory"}, "decimal": {"Context", "Decimal"},
                     "jarvis.face": {"md_blocks", "svg_check"},   # CHATPIC1R: the gate first, then QtSvg in the child
                     "PySide6.QtSvg": {"QSvgRenderer", "QtSvg"},
                     "PySide6.QtCore": {"QBuffer", "QIODevice", "QPointF", "QRectF", "Qt"},
                     "PySide6.QtGui": {"QColor", "QFont", "QFontDatabase", "QGuiApplication", "QImage",
                                       "QImageWriter", "QPainter", "QPen"},
                     "jarvis.face.tokens": {"TOKENS"}}


TG_RENDER_PROCESS_ROW = ("tg_render.py", "subprocess")  # TGRENDER1RLFIX: this file, the plain import, nothing else
# APPID1 taskbar identity: exactly what appid.py imports (one shell32 call via a lazy ctypes).
APPID_IMPORTS = {"__future__": {"annotations"}, "sys": {"sys"}, "dataclasses": {"dataclass"}, "ctypes": {"ctypes"}}
# PPSHELL2FIX checked read: exactly the import lines of checked_open.py (stdlib only).
# PPSHELL2FIX2: ctypes and msvcrt are lazy, for the drive type and the path of the open handle.
CHECKED_OPEN_IMPORTS = (("__future__", {"annotations"}), ("ntpath", {"ntpath"}), ("os", {"os"}),
                        ("posixpath", {"posixpath"}), ("re", {"re"}), ("stat", {"stat"}),
                        ("dataclasses", {"dataclass"}), ("pathlib", {"Path", "PurePath"}),
                        ("ctypes", {"ctypes"}), ("ctypes", {"wintypes"}), ("msvcrt", {"msvcrt"}))


def _import_ok(file_name: str, module, names: set) -> bool:
    if file_name == "shell.py":  # FACESHELL2: the exact import lines, nothing else
        return SHELL_PY_IMPORTS.get(module) == names or (module, names) == SHELL_PY_LAZY
    if file_name == "tray.py":  # WINTRAY2: the exact import line, nothing else
        return TRAY_IMPORTS.get(module) == names
    if file_name == "ui_gc.py":  # UIGC1: the exact import lines, nothing else
        return UI_GC_IMPORTS.get(module) == names
    if file_name == "svg_check.py":  # CHATPIC1: the exact import lines, nothing else
        return SVG_CHECK_IMPORTS.get(module) == names
    if file_name == "svg_paint.py":  # CHATPIC1: the exact import lines, nothing else
        return SVG_PAINT_IMPORTS.get(module) == names
    if file_name == "checked_open.py":  # PPSHELL2FIX: the exact import lines, nothing else
        return (module, names) in CHECKED_OPEN_IMPORTS
    if file_name == "view.py":  # FACEVIEW1 gap-only
        return module in VIEW_IMPORTS or (module == "jarvis.face" and names <= VIEW_FACE_NAMES)
    if file_name == "service_host.py":  # FACEHOST1 gap-only: the exact import lines, nothing else
        return SERVICE_HOST_IMPORTS.get(module) == names
    if file_name == "net_server.py":  # FACENET1 gap-only: plain stdlib imports plus three face siblings
        return (module in NET_SERVER_IMPORTS and names == {module}) or (
            module == "jarvis.face" and names == NET_SERVER_FACE_NAMES)
    if file_name == "pair_form.py":
        return module in {"dataclasses", "ipaddress", "jarvis.face.port"}
    if file_name == "status_word.py":
        return False
    if file_name == "devices.py":
        return module in DEVICES_IMPORTS
    if file_name == "board.py":
        return module in BOARD_IMPORTS
    if file_name == "pane_values.py":
        return module in {"math", "re"} or (module == "collections.abc" and names == {"Mapping"})
    if file_name == "port.py" and module == "jarvis.face":  # FACEPORTGAP3 gap-only: the pane cleaners only
        return names == {"pane_values"}
    if file_name == "proposals.py":  # REMAININGADD1: the deferred proposal reader and row editor
        return (module in {"dataclasses", "hashlib", "json", "os", "stat", "threading", "time"} and names == {module}) or (
            module == "jarvis" and names == {"talk_inbox", "talk_remaining"})
    if file_name == "pane_feed.py":
        return (module in {"os", "dataclasses"} and names == {module}) or (
            module == "jarvis.face" and names == {"cached_source", "pane_values", "remaining"})
    if file_name == "board_view.py":
        return (module == "collections.abc" and names == {"Mapping"}) or (
            module == "jarvis.face" and names == {"conv_receipts", "port", "timefmt"})
    if file_name == "board_src.py":  # FACEBOARDSRC1: the board reader only
        return module == "jarvis.face" and names == {"board"}
    if file_name == "card_view.py":  # FACECARDVIEW1FIX: maps the port Row as is, imports nothing
        return False
    if file_name == "pair_show.py":
        return module == "math" and names == {"math"}
    if file_name == "topics_view.py":  # FACETOPICSVIEW1B: regex + the age phrase only
        return (module == "re" and names == {"re"}) or (module == "jarvis.face.timefmt" and names == {"ago"})
    if file_name == "jobs_view.py":  # JOBVIEW1 gap-only
        return {"collections.abc": {"Mapping"}, "dataclasses": {"dataclass"}, "unicodedata": {"unicodedata"},
                "jarvis.job_registry": {"DONE_LIMIT", "Job", "View"}}.get(module) == names
    if file_name == "draft_insert.py":
        return module == "dataclasses"
    if file_name == "dict_bind.py":  # FACEDICTBIND1 gap-only: the draft_insert sibling plus dataclasses
        return (module == "dataclasses" and names == {"dataclass"}) or (module == "jarvis.face" and names == {"draft_insert"})
    if file_name == "draft_split.py":  # FACEDRAFTSPLIT1B gap-only: the frozen Split record only
        return module == "dataclasses"
    if file_name == "dictate3.py":  # DICTATE3A gap-only: the frozen Refused record only, no Qt, no port
        return module == "dataclasses" and names == {"dataclass"}
    if file_name == "voice_cmd.py":  # VOICECMD2 pure dispatcher: the frozen action records only, no Qt, no port
        return module == "dataclasses" and names == {"dataclass"}
    if file_name == "speak_player.py":  # FACEPLAY1 gap-only: the frozen Refused record only, no Qt, no port
        return module == "dataclasses" and names == {"dataclass"}
    if file_name == "speak_out_qt.py" and (module, names) in (SPEAK_OUT_QT_LAZY, SPEAK_OUT_QT_CORE, SPEAK_OUT_QT_TIMER):
        return True  # FACEPLAYQT1 gap-only, lazy
    if file_name == "hotkey.py":
        return module in {"__future__", "dataclasses", "sys", "typing"} or (module == "ctypes" and names == {"ctypes"})
    if file_name == "hotkey_msg.py":
        return module in {"sys", "ctypes.wintypes"} and names == {module}
    if file_name == "hotkey_bind.py":  # FACEHOTKEYBIND1 gap-only: the exact import lines, nothing else
        return HOTKEY_BIND_IMPORTS.get(module) == names
    if file_name == "shot_attach.py":  # FACESHOTCAP1: the exact import lines, nothing else
        return SHOT_ATTACH_IMPORTS.get(module) == names
    if file_name == "launch.py":  # SVCLAUNCH1: the exact import lines, nothing else
        return LAUNCH_IMPORTS.get(module) == names
    if file_name == "watch.py":  # SVCWATCH1: the exact import lines, nothing else
        return WATCH_IMPORTS.get(module) == names
    if file_name == "autostart.py":  # SVCAUTOSTART1: the exact import lines, nothing else
        return AUTOSTART_IMPORTS.get(module) == names
    if file_name == "tg_render.py":  # TGRENDER1: the exact import lines, nothing else
        return TG_RENDER_IMPORTS.get(module) == names
    if file_name == "appid.py":  # APPID1: the exact import lines, nothing else
        return APPID_IMPORTS.get(module) == names
    if file_name == "service_config.py":
        return module in SERVICE_CONFIG_IMPORTS
    if file_name == "timefmt.py":  # FACETIME1B: naive epoch arithmetic only; board's timezone name stays refused
        return module == "math" or (module == "datetime" and names == TIMEFMT_DATETIME_NAMES)
    if file_name == "local_service.py":
        return module in LOCAL_SERVICE_IMPORTS
    if file_name == "capture.py" and module == "PySide6.QtCore":  # FACECAP1 grabber's PNG buffer only
        return names == {"QBuffer", "QIODevice"}
    if file_name == "keystore.py":
        return module in KEYSTORE_IMPORTS and (module != "ctypes" or names == {"ctypes"})
    if file_name == "local_pair.py":
        return module in LOCAL_PAIR_IMPORTS
    if file_name == "mic.py":
        return module in MIC_IMPORTS
    if file_name == "wire.py":
        return module in WIRE_IMPORTS
    if file_name == "net_client.py":
        return module in NET_CLIENT_IMPORTS
    if file_name == "connect.py":  # FACECONNECT1: exactly "import jarvis.face.<keystore|port> as ..."
        return module in CONNECT_IMPORTS and names == {module}
    if file_name == "talk_flow.py":  # FACETALK1 gap-only: mic + port from jarvis.face, plus pure stdlib
        return (module == "jarvis.face" and names == TALK_FLOW_FACE_NAMES) or module in PURE_IMPORTS
    if file_name == "dictation.py":  # FACEDICT1: exactly "import <module>" / "import <module> as ..." of four modules
        return module in DICTATION_IMPORTS and names == {module}
    if file_name == "file_blobs.py":  # FILEBLOB1: exactly "import <module>" of three stdlib modules
        return module in FILE_BLOBS_IMPORTS and names == {module}
    if file_name == "conv_receipts.py":  # CONVRECEIPT1: exactly three pure stdlib imports
        return CONV_RECEIPTS_IMPORTS.get(module) == names
    if file_name == "outbox.py":  # SPEAKBLOB0: three stdlib modules plus "from dataclasses import dataclass"
        return (module in OUTBOX_IMPORTS and names == {module}) or (module == "dataclasses" and names == {"dataclass"})
    if file_name == "remaining.py" and module == "jarvis.face" and names == REMAINING_FACE_NAMES:
        return True
    if file_name == "cached_source.py":  # FACECACHE1B slow-source cache: one lock, deep copies, frozen records
        return module in {"threading", "copy", "dataclasses"}
    if file_name == "mic_qt.py" and (module, names) in (MIC_QT_LAZY, MIC_QT_CORE):  # FACEMICQT1 gap-only, lazy
        return True
    if file_name == "md_blocks.py" and module == "csv":  # STUDIOCSV1 gap-only: stdlib csv reader, plain import
        return names == {"csv"}
    if module == "urllib.parse" and module in names:  # "import urllib.parse" binds urllib, whose .request may be loaded
        return False
    return module in SHELL_IMPORTS | PURE_IMPORTS \
        and not re.match(r"^jarvis\.(ui|app|core|memory|connectors)", module)


class StaticTests(unittest.TestCase):
    def test_tg_render_import_allowance_is_exact_and_scoped(self) -> None:
        imports = dict(_imports((FACE / "tg_render.py").read_text(encoding="utf-8")))
        self.assertEqual(imports, TG_RENDER_IMPORTS)
        for module, names in TG_RENDER_IMPORTS.items():
            self.assertTrue(_import_ok("tg_render.py", module, names))
        for path in FACE.glob("*.py"):  # launch.py has its own row (SVCLAUNCH1); every other face file stays refused
            with self.subTest(file=path.name):
                self.assertFalse(_import_ok(path.name, "subprocess", {"Popen", "PIPE", "TimeoutExpired"}))
                if path.name not in ("tg_render.py", "launch.py"):
                    self.assertFalse(_import_ok(path.name, "subprocess", TG_RENDER_IMPORTS["subprocess"]))
        for source in ("import jarvis.face.port", "from jarvis.face import port", "import socket",
                       "from subprocess import Popen", "from subprocess import run", "import tempfile",
                       "import shutil", "import threading",
                       "import urllib.request", "import http.client", "from PySide6.QtWidgets import QApplication",
                       "from PySide6.QtNetwork import QTcpSocket", "from jarvis.face import wire"):
            with self.subTest(source=source):
                self.assertFalse(any(_import_ok("tg_render.py", m, n) for m, n in _imports(source)))

    def test_neg_plain_subprocess_row_is_one_file_and_one_module(self) -> None:  # TGRENDER1RLFIX
        self.assertEqual(TG_RENDER_PROCESS_ROW, ("tg_render.py", "subprocess"))
        users = {p.name for p in FACE.glob("*.py") if _import_ok(p.name, "subprocess", {"subprocess"})}
        self.assertEqual(users, {"launch.py", "tg_render.py"})
        for name in ("tg_render2.py", "my_tg_render.py", "TG_RENDER.py", "tg_render", "tg_send.py"):
            with self.subTest(file=name):
                self.assertFalse(_import_ok(name, "subprocess", {"subprocess"}))
        for module in ("socket", "sqlite3", "jarvis.face.port", "multiprocessing", "asyncio.subprocess"):
            with self.subTest(module=module):
                self.assertFalse(_import_ok("tg_render.py", module, {module}))

    def test_shot_attach_import_allowance_is_exact_and_scoped(self) -> None:
        imports = dict(_imports((FACE / "shot_attach.py").read_text(encoding="utf-8")))
        self.assertEqual(imports, SHOT_ATTACH_IMPORTS)
        for module, names in SHOT_ATTACH_IMPORTS.items():
            self.assertTrue(_import_ok("shot_attach.py", module, names))
        for path in FACE.glob("*.py"):
            if path.name not in ("shot_attach.py", "view.py"):  # view.py already owns all of PySide6.QtCore
                with self.subTest(file=path.name):
                    self.assertFalse(_import_ok(path.name, "PySide6.QtCore", SHOT_ATTACH_IMPORTS["PySide6.QtCore"]))
        for source in ("import jarvis.face.port", "from jarvis.face import port", "import socket", "import os",
                       "import subprocess", "import threading", "import pathlib", "import tempfile",
                       "from PySide6.QtGui import QClipboard", "from PySide6.QtCore import QFile",
                       "from PySide6.QtCore import QBuffer"):
            with self.subTest(source=source):
                self.assertFalse(any(_import_ok("shot_attach.py", m, n) for m, n in _imports(source)))

    def test_pane_feed_import_allowance_is_exact_and_scoped(self) -> None:
        imports = dict(_imports((FACE / "pane_feed.py").read_text(encoding="utf-8")))
        siblings = {"cached_source", "pane_values", "remaining"}
        self.assertEqual(imports, {"os": {"os"}, "dataclasses": {"dataclasses"}, "jarvis.face": siblings})
        for path in FACE.glob("*.py"):
            if path.name == "pane_feed.py":
                continue
            with self.subTest(file=path.name):
                self.assertFalse(_import_ok(path.name, "jarvis.face", siblings))
        for names in ({"cached_source"}, siblings | {"board"}):
            self.assertFalse(_import_ok("pane_feed.py", "jarvis.face", names))
        for module in ("socket", "subprocess", "pathlib"):
            self.assertFalse(_import_ok("pane_feed.py", module, {module}))

    def test_pane_values_import_allowance_is_exact_and_scoped(self) -> None:
        imports = dict(_imports((FACE / "pane_values.py").read_text(encoding="utf-8")))
        self.assertEqual(imports, {"math": {"math"}, "re": {"re"}, "collections.abc": {"Mapping"}})
        # This branch needs no imports beyond the shared pure allowance.
        self.assertFalse(imports.keys() - PURE_IMPORTS)
        for file in FACE.glob("*.py"):
            if file.name in {"pair_form.py", "wire.py", "board_view.py", "local_service.py", "net_client.py", "view.py",
                             "connect.py", "talk_flow.py", "dictation.py"}:  # FACEBIND1 grant; FACETALK1; FACEDICT1
                continue
            with self.subTest(file=file.name):
                self.assertFalse(_import_ok(file.name, "jarvis.face.port", {"clean"}))
        for module in ("json", "os", "socket", "subprocess"):
            self.assertFalse(_import_ok("pane_values.py", module, {module}))
        # FACEPORTGAP3: port.py alone may import exactly {"pane_values"} from jarvis.face
        self.assertEqual(dict(_imports((FACE / "port.py").read_text(encoding="utf-8")))["jarvis.face"], {"pane_values"})
        self.assertTrue(_import_ok("port.py", "jarvis.face", {"pane_values"}))
        for names in ({"pane_values", "board"}, {"board"}, {"remaining"}, {"pane_feed"}):
            self.assertFalse(_import_ok("port.py", "jarvis.face", names))
        for file in FACE.glob("*.py"):
            if file.name != "port.py":
                with self.subTest(file=file.name):
                    self.assertFalse(_import_ok(file.name, "jarvis.face", {"pane_values"}))

    def test_view_import_allowance_is_exact_and_scoped(self) -> None:  # FACEVIEW1
        used = dict(_imports((FACE / "view.py").read_text(encoding="utf-8")))
        self.assertEqual(set(used), {"csv", "io", "math", "PySide6.QtCore", "PySide6.QtQml", "jarvis.face",
                                     "jarvis.table_xlsx"})
        self.assertEqual(used["jarvis.table_xlsx"], {"Refused", "table_bytes"})  # TABLEXLSX2
        self.assertEqual(used["PySide6.QtQml"], {"qmlRegisterSingletonType"})  # ASTRA1AR: the Theme singleton
        self.assertEqual(used["jarvis.face"], VIEW_FACE_NAMES)
        for module in ("socket", "subprocess", "os", "PySide6.QtWidgets", "PySide6.QtNetwork", "PySide6.QtGui",
                       "PySide6.QtMultimedia", "jarvis.face.net_server", "jarvis.face.wire"):
            self.assertFalse(_import_ok("view.py", module, {module}), module)
        self.assertFalse(_import_ok("view.py", "jarvis.face", {"port", "wire"}))
        extra = (VIEW_IMPORTS - SHELL_IMPORTS - PURE_IMPORTS) - {"jarvis.face.port"}  # port: own skip sets
        for file in FACE.glob("*.py"):  # the extra modules stay refused for every other face file
            if file.name == "view.py":
                continue
            for module in sorted(extra - ({"csv"} if file.name == "md_blocks.py" else set())):  # STUDIOCSV1 row
                if module == "PySide6.QtCore" and file.name == "capture.py":
                    names = {"QObject"}  # capture.py holds its own exact QtCore pair
                else:
                    names = {module}
                with self.subTest(file=file.name, module=module):
                    self.assertFalse(_import_ok(file.name, module, names))
            with self.subTest(file=file.name, names="face"):
                self.assertFalse(_import_ok(file.name, "jarvis.face", {"composer", "md_blocks", "tokens"}))

    def test_connect_import_allowance_is_exact_and_scoped(self) -> None:  # FACECONNECT1
        used = dict(_imports((FACE / "connect.py").read_text(encoding="utf-8")))
        self.assertEqual(used, {"jarvis.face.keystore": {"jarvis.face.keystore"},
                                "jarvis.face.port": {"jarvis.face.port"}})
        for module in ("socket", "http.client", "urllib.request", "subprocess", "threading", "os",
                       "jarvis.face.net_client", "jarvis.face.wire", "jarvis.face.local_service"):
            self.assertFalse(_import_ok("connect.py", module, {module}), module)
        self.assertFalse(_import_ok("connect.py", "jarvis.face", {"keystore", "port"}))
        self.assertFalse(_import_ok("connect.py", "jarvis.face.keystore", {"default"}))
        keystore_owners = {"connect.py", "local_pair.py", "net_client.py"}  # their own branches name keystore
        for file in FACE.glob("*.py"):  # connect's extra module stays refused for every other face file
            if file.name in keystore_owners:
                continue
            with self.subTest(file=file.name):
                self.assertFalse(_import_ok(file.name, "jarvis.face.keystore", {"jarvis.face.keystore"}))
        self.assertTrue(_import_ok("shell.py", "jarvis.face.connect", {"jarvis.face.connect"}))
        self.assertFalse(_import_ok("view.py", "jarvis.face.connect", {"jarvis.face.connect"}))

    def test_talk_flow_import_allowance_is_exact_and_scoped(self) -> None:  # FACETALK1
        used = dict(_imports((FACE / "talk_flow.py").read_text(encoding="utf-8")))
        self.assertEqual(used, {"jarvis.face": TALK_FLOW_FACE_NAMES})
        for file in FACE.glob("*.py"):  # the extra face siblings stay refused for every other face file
            if file.name == "talk_flow.py":
                continue
            with self.subTest(file=file.name):
                self.assertFalse(_import_ok(file.name, "jarvis.face", TALK_FLOW_FACE_NAMES))
        for names in ({"port", "wire"}, {"mic"}, {"mic", "port", "net_client"}, {"local_service"}):
            self.assertFalse(_import_ok("talk_flow.py", "jarvis.face", names), names)
        for module in ("socket", "subprocess", "os", "urllib.request", "http.client", "PySide6.QtMultimedia",
                       "jarvis.face.net_client", "jarvis.face.port"):
            self.assertFalse(_import_ok("talk_flow.py", module, {module}), module)

    def test_dictation_import_allowance_is_exact_and_scoped(self) -> None:  # FACEDICT1
        used = dict(_imports((FACE / "dictation.py").read_text(encoding="utf-8")))
        self.assertEqual(used, {m: {m} for m in DICTATION_IMPORTS})
        for file in FACE.glob("*.py"):  # the offline queue stays refused for every other face file
            if file.name == "dictation.py":
                continue
            with self.subTest(file=file.name):
                self.assertFalse(_import_ok(file.name, "jarvis.talk_stt", {"jarvis.talk_stt"}))
        for name in ("geometry.py", "view.py", "talk_flow.py", "pane_values.py", "wire.py"):  # no own time grant
            self.assertFalse(_import_ok(name, "time", {"time"}), name)
        for module in ("socket", "subprocess", "os", "threading", "urllib.request", "http.client",
                       "jarvis.face.local_service", "jarvis.face.net_server", "jarvis.face.mic", "jarvis.talk_tg_out"):
            self.assertFalse(_import_ok("dictation.py", module, {module}), module)
        self.assertFalse(_import_ok("dictation.py", "jarvis.face", {"port"}))
        self.assertFalse(_import_ok("dictation.py", "jarvis.talk_stt", {"Transcriber"}))

    def test_file_blobs_import_allowance_is_exact_and_scoped(self) -> None:  # FILEBLOB1
        used = dict(_imports((FACE / "file_blobs.py").read_text(encoding="utf-8")))
        self.assertEqual(used, {m: {m} for m in FILE_BLOBS_IMPORTS})
        for name in ("geometry.py", "view.py", "wire.py"):  # no own secrets / threading / time grant
            for module in sorted(FILE_BLOBS_IMPORTS):
                self.assertFalse(_import_ok(name, module, {module}), (name, module))
        for module in ("socket", "subprocess", "os", "logging", "tempfile", "pathlib", "jarvis.face.port",
                       "jarvis.face.net_server", "jarvis.face.dictation"):
            self.assertFalse(_import_ok("file_blobs.py", module, {module}), module)
        self.assertFalse(_import_ok("file_blobs.py", "secrets", {"token_hex"}))
        self.assertFalse(_import_ok("file_blobs.py", "jarvis.face", {"port"}))

    def test_conv_receipts_import_allowance_is_exact_and_scoped(self) -> None:  # CONVRECEIPT1
        used = dict(_imports((FACE / "conv_receipts.py").read_text(encoding="utf-8")))
        self.assertEqual(used, CONV_RECEIPTS_IMPORTS)
        for module in ("socket", "os", "pathlib", "time", "datetime", "urllib.parse", "jarvis.face.port",
                       "jarvis.conv_request", "jarvis.face.board"):
            self.assertFalse(_import_ok("conv_receipts.py", module, {module}), module)
        self.assertFalse(_import_ok("conv_receipts.py", "jarvis.face", {"port"}))
        self.assertFalse(_import_ok("conv_receipts.py", "datetime", {"datetime"}))
        self.assertFalse(_import_ok("conv_receipts.py", "dataclasses", {"dataclass", "field"}))

    def test_status_word_import_allowance_is_empty_and_scoped(self) -> None:
        for source in ("import math", "from math import sqrt", "from . import shell"):
            for module, names in _imports(source):
                with self.subTest(source=source):
                    self.assertFalse(_import_ok("status_word.py", module, names))
        self.assertTrue(_import_ok("geometry.py", "math", {"math"}))
        for file in FACE.glob("*.py"):
            if file.name == "view.py":  # FACEVIEWSTATUS1: view.py alone imports status_word (VIEW_IMPORTS)
                continue
            with self.subTest(file=file.name):
                self.assertFalse(_import_ok(file.name, "jarvis.face.status_word", {"word"}))

    def test_dict_bind_import_allowance_is_exact_and_scoped(self) -> None:  # FACEDICTBIND1
        self.assertEqual(list(_imports((FACE / "dict_bind.py").read_text(encoding="utf-8"))),
                         [("dataclasses", {"dataclass"}), ("jarvis.face", {"draft_insert"})])
        for module, names in (("jarvis.face.port", {"jarvis.face.port"}), ("jarvis.face", {"port"}),
                              ("jarvis.face.wire", {"jarvis.face.wire"}), ("jarvis.face", {"wire"}),
                              ("jarvis.face", {"draft_insert", "port"}), ("dataclasses", {"field"}),
                              ("socket", {"socket"}), ("subprocess", {"subprocess"}), ("sqlite3", {"sqlite3"}),
                              ("os", {"os"}), ("copy", {"copy"}), ("threading", {"threading"}),
                              ("PySide6.QtCore", {"QObject"}), ("PySide6.QtQml", {"QmlElement"})):
            with self.subTest(module=module, names=sorted(names)):
                self.assertFalse(_import_ok("dict_bind.py", module, names))
        for path in FACE.glob("*.py"):
            if path.name != "dict_bind.py":
                with self.subTest(file=path.name):
                    self.assertFalse(_import_ok(path.name, "jarvis.face", {"draft_insert"}))

    def test_draft_insert_import_guard_stays_file_specific(self) -> None:
        for module in ("dataclasses", "math"):
            with self.subTest(module=module):
                self.assertTrue(_import_ok("geometry.py", module, {module}))
        self.assertTrue(_import_ok("draft_insert.py", "dataclasses", {"dataclass"}))
        self.assertFalse(_import_ok("draft_insert.py", "math", {"math"}))
        self.assertFalse(_import_ok("draft_insert.py", "jarvis.face.port", {"jarvis.face.port"}))
        # Files whose own allowance already names jarvis.face.port (pair_form.py branch, WIRE_IMPORTS, LOCAL_SERVICE_IMPORTS, NET_CLIENT_IMPORTS, VIEW_IMPORTS,
        # CONNECT_IMPORTS).
        port_owners = {"pair_form.py", "wire.py", "local_service.py", "net_client.py", "view.py", "connect.py", "talk_flow.py",
                       "dictation.py"}  # FACEDICT1
        for path in FACE.glob("*.py"):
            for module in ("socket", "subprocess", "sqlite3", "jarvis.face.port"):
                if module == "jarvis.face.port" and path.name in port_owners:
                    continue
                if module == "socket" and path.name == "net_server.py":  # FACENET1 grant on main
                    continue
                if module in ("socket", "subprocess") and path.name == "launch.py":  # SVCLAUNCH1 exact grant
                    continue
                if (path.name, module) == TG_RENDER_PROCESS_ROW:  # TGRENDER1RLFIX exact grant
                    continue
                with self.subTest(file=path.name, module=module):
                    self.assertFalse(_import_ok(path.name, module, {module}))

    def test_draft_split_import_guard_stays_file_specific(self) -> None:  # FACEDRAFTSPLIT1B
        self.assertTrue(_import_ok("draft_split.py", "dataclasses", {"dataclass"}))
        for module in ("math", "re", "os", "socket", "subprocess", "jarvis.face.port", "jarvis.face.wire"):
            with self.subTest(module=module):
                self.assertFalse(_import_ok("draft_split.py", module, {module}))
        # The branch narrows only draft_split.py: a plain face file keeps the generic pure set, and the refused
        # modules stay refused for other plain files too.
        for name in ("geometry.py", "draft_splitter.py", "split.py"):
            with self.subTest(file=name):
                self.assertTrue(_import_ok(name, "math", {"math"}))
                for module in ("socket", "subprocess", "jarvis.face.port"):
                    self.assertFalse(_import_ok(name, module, {module}))

    def test_speak_player_import_guard_stays_file_specific(self) -> None:  # FACEPLAY1
        self.assertTrue(_import_ok("speak_player.py", "dataclasses", {"dataclass"}))
        self.assertFalse(_import_ok("speak_player.py", "dataclasses", {"field"}))
        for module in ("PySide6.QtCore", "PySide6.QtMultimedia", "PySide6.QtGui", "jarvis.face.port", "socket",
                       "threading", "time"):
            with self.subTest(module=module):
                self.assertFalse(_import_ok("speak_player.py", module, {module}))

    def test_speak_out_qt_allowance_is_exact_and_scoped(self) -> None:  # FACEPLAYQT1
        imports = sorted((m, sorted(n)) for m, n in _imports((FACE / "speak_out_qt.py").read_text(encoding="utf-8")))
        grants = (("dataclasses", {"dataclass"}), SPEAK_OUT_QT_LAZY, SPEAK_OUT_QT_CORE, SPEAK_OUT_QT_TIMER)
        self.assertEqual(imports, sorted((m, sorted(n)) for m, n in grants))
        for path in FACE.glob("*.py"):
            if path.name != "speak_out_qt.py":
                with self.subTest(file=path.name):
                    self.assertFalse(_import_ok(path.name, *SPEAK_OUT_QT_LAZY))
        for name in ("geometry.py", "speak_player.py", "capture.py"):
            with self.subTest(file=name):
                self.assertFalse(_import_ok(name, *SPEAK_OUT_QT_CORE))
                self.assertFalse(_import_ok(name, *SPEAK_OUT_QT_TIMER))
        for module, names in (("jarvis.face.port", {"jarvis.face.port"}), ("jarvis.face", {"port"}),
                              ("socket", {"socket"}), ("threading", {"threading"}), ("tempfile", {"tempfile"}),
                              ("wave", {"wave"}), ("struct", {"struct"}), ("subprocess", {"subprocess"}),
                              ("PySide6.QtMultimedia", {"QMediaPlayer"}), ("PySide6.QtCore", {"QFile"})):
            with self.subTest(module=module, names=names):
                self.assertFalse(_import_ok("speak_out_qt.py", module, names))

    def test_microphone_import_allowance_is_exact_and_scoped(self) -> None:
        used = {m for m, _ in _imports((FACE / "mic.py").read_text(encoding="utf-8"))}
        self.assertEqual(used, MIC_IMPORTS)
        # Files whose own exact allowance already names the module (DEVICES_IMPORTS, KEYSTORE_IMPORTS, BOARD_IMPORTS,
        # LOCAL_SERVICE_IMPORTS, FILE_BLOBS_IMPORTS, OUTBOX_IMPORTS, CHECKED_OPEN_IMPORTS).
        own = {"tempfile": {"mic.py", "devices.py", "keystore.py"},
               "threading": {"mic.py", "devices.py", "local_service.py", "cached_source.py", "net_client.py", "service_host.py",
                             "file_blobs.py", "outbox.py", "proposals.py"},
               "stat": {"mic.py", "board.py", "proposals.py", "checked_open.py"}}
        for path in FACE.glob("*.py"):
            if path.name == "net_server.py":  # net_server.py holds its own exact allowance
                continue
            for module in ("stat", "struct", "wave", "tempfile", "threading"):
                if path.name not in own.get(module, {"mic.py"}):
                    with self.subTest(file=path.name, module=module):
                        self.assertFalse(_import_ok(path.name, module, {module}))
        for module in ("socket", "http", "http.client", "urllib", "urllib.parse", "urllib.request", "ssl",
                       "subprocess", "PySide6.QtMultimedia"):
            for source in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=source):
                    self.assertFalse(all(_import_ok("mic.py", m, n) for m, n in _imports(source)))

    def test_mic_qt_allowance_is_exact_and_scoped(self) -> None:
        imports = dict(_imports((FACE / "mic_qt.py").read_text(encoding="utf-8")))
        self.assertEqual(imports, {"dataclasses": {"dataclass"}, MIC_QT_LAZY[0]: MIC_QT_LAZY[1],
                                   MIC_QT_CORE[0]: MIC_QT_CORE[1]})
        for path in FACE.glob("*.py"):
            if path.name != "mic_qt.py":
                with self.subTest(file=path.name):
                    self.assertFalse(_import_ok(path.name, *MIC_QT_LAZY))
        for module, names in (("PySide6.QtMultimedia", {"QMediaPlayer"}), ("PySide6.QtMultimedia", {"QAudioSink"}),
                              ("socket", {"socket"}), ("subprocess", {"subprocess"}), ("threading", {"threading"}),
                              ("urllib.request", {"urllib.request"}), ("http.client", {"http.client"}),
                              ("jarvis.face", {"port"}), ("jarvis.face.port", {"jarvis.face.port"})):
            with self.subTest(module=module, names=names):
                self.assertFalse(_import_ok("mic_qt.py", module, names))

    def test_pair_form_allowance_keeps_other_face_files_restricted(self) -> None:
        for file in FACE.glob("*.py"):
            if file.name == "pair_form.py":
                continue
            with self.subTest(file=file.name):
                # wire.py and local_service.py have their own port allowance (LOCAL_SERVICE_IMPORTS, test_face_port)
                if file.name not in {"wire.py", "local_service.py", "net_client.py", "view.py"}:
                    self.assertFalse(_import_ok(file.name, "jarvis.face.port", {"clean"}))
                if file.name not in {"keystore.py", "service_config.py"}:
                    self.assertFalse(_import_ok(file.name, "ipaddress", {"IPv4Address"}))

    def test_remaining_allowance_is_exact_and_scoped(self) -> None:
        source = (FACE / "remaining.py").read_text(encoding="utf-8")
        extra = [(m, n) for m, n in _imports(source) if m not in SHELL_IMPORTS | PURE_IMPORTS]
        self.assertEqual(extra, [("jarvis.face", REMAINING_FACE_NAMES)])
        for file in FACE.glob("*.py"):
            if file.name not in {"remaining.py", "board_view.py"}:  # board_view.py holds the same exact pair
                with self.subTest(file=file.name):
                    self.assertFalse(_import_ok(file.name, "jarvis.face", {"port", "timefmt"}))
        for module, names in (("jarvis.face", {"port"}), ("jarvis.face", {"port", "timefmt", "shell"}),
                              ("jarvis.face.port", {"clean"})):
            with self.subTest(module=module, names=names):
                self.assertFalse(_import_ok("remaining.py", module, names))
        for module in ("socket", "subprocess", "urllib.request", "http.client", "ctypes", "threading"):
            for text in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=text):
                    self.assertFalse(all(_import_ok("remaining.py", m, n) for m, n in _imports(text)))

    def test_card_view_allowance_is_exact_and_scoped(self) -> None:
        source = (FACE / "card_view.py").read_text(encoding="utf-8")
        self.assertEqual(list(_imports(source)), [])
        for file in FACE.glob("*.py"):
            if file.name in {"card_view.py", "pair_form.py", "wire.py", "board_view.py", "remaining.py",
                             "local_service.py"}:
                continue
            with self.subTest(file=file.name):
                self.assertFalse(_import_ok(file.name, "jarvis.face.timefmt", CARD_VIEW_NAMES))
        for module, names in (("jarvis.face.port", {"clean"}), ("jarvis.face", {"port"}),
                              ("jarvis.face.timefmt", {"clock", "left", "ago"}), ("math", {"math"}),
                              ("jarvis.face.timefmt", CARD_VIEW_NAMES),
                              ("time", {"time"}), ("datetime", {"datetime"}), ("socket", {"socket"})):
            with self.subTest(module=module, names=names):
                self.assertFalse(_import_ok("card_view.py", module, names))

    def test_python_imports_nothing_from_the_old_window_backend_or_io(self) -> None:
        for path in FACE.glob("*.py"):
            for module, names in _imports(path.read_text(encoding="utf-8")):
                with self.subTest(file=path.name, module=module):
                    self.assertTrue(_import_ok(path.name, module, names), (module, sorted(names)))
            self.assertNotIn("jarvis.db", path.read_text(encoding="utf-8"))

    def test_the_os_lock_modules_are_allowed_to_the_two_lock_files_only(self) -> None:
        for path in FACE.glob("*.py"):
            for module in ("msvcrt", "fcntl"):
                with self.subTest(file=path.name, module=module):
                    self.assertEqual(_import_ok(path.name, module, {module}),
                                     path.name in {"devices.py", "local_service.py"}
                                     or (path.name, module) == ("checked_open.py", "msvcrt"))
        source = (FACE / "devices.py").read_text(encoding="utf-8")  # a byte lock, never console or handle calls
        self.assertEqual(set(re.findall(r"\bmsvcrt\.(\w+)", source)), {"locking", "LK_NBLCK", "LK_UNLCK"})
        self.assertEqual(set(re.findall(r"\bfcntl\.(\w+)", source)), {"flock", "LOCK_EX", "LOCK_NB", "LOCK_UN"})
        # PPSHELL2RLFIX: checked_open.py asks for the handle of the file it has open, never a lock or the console
        source = (FACE / "checked_open.py").read_text(encoding="utf-8")
        self.assertEqual(_msvcrt_uses(source), {"get_osfhandle"})
        for more in ("msvcrt.locking(3, 1, 1)", "msvcrt.open_osfhandle(3, 0)", "ask = msvcrt.locking",
                     "ask = msvcrt.get_osfhandle", "msvcrt.get_osfhandle.__self__.locking(3, 1, 1)",
                     "msvcrt.get_osfhandle = print", "import msvcrt as m", "import ntpath as msvcrt",
                     "from msvcrt import locking", "from msvcrt import get_osfhandle", "from msvcrt import *",
                     "m = msvcrt", "getattr(msvcrt, 'locking')", "getattr(msvcrt, 'get_osfhandle')", "vars(msvcrt)",
                     "__import__('msvcrt')", "globals()['msvcrt']", "ctypes.cdll.msvcrt._locking(3, 1, 1)",
                     "ctypes.CDLL('MSVCRT.dll')", "def ask(msvcrt): pass"):
            with self.subTest(more=more):
                self.assertGreater(_msvcrt_uses(f"{source}\n{more}\n"), {"get_osfhandle"})

    def test_the_import_guard_rejects_io_and_the_old_window(self) -> None:
        banned = ["socket", "subprocess", "urllib", "urllib.request", "http.client", "sqlite3", "winreg", "shutil",
                  "tempfile", "ctypes", "threading", "asyncio", "io", "requests", "PySide6.QtCore", "PySide6.QtNetwork",
                  "jarvis.ui.bridge", "jarvis.core", "jarvis.memory", "jarvis.app", "jarvis.connectors.base"]
        for module in banned:
            for source in (f"import {module}", f"from {module} import x", f"import math\nimport {module} as m"):
                with self.subTest(source=source):
                    self.assertFalse(all(_import_ok("geometry.py", m, n) for m, n in _imports(source)))
        self.assertFalse(_import_ok("capture.py", "PySide6.QtCore", {"QBuffer", "QIODevice", "QFile"}))
        self.assertFalse(all(_import_ok("geometry.py", m, n) for m, n in _imports("from . import shell")))
        for module in sorted(PURE_IMPORTS):
            self.assertTrue(all(_import_ok("geometry.py", m, n) for m, n in _imports(f"from {module} import x")))

    def test_the_device_registry_allowance_is_for_devices_py_only(self) -> None:
        for module in sorted(DEVICES_IMPORTS - SHELL_IMPORTS - PURE_IMPORTS):
            for source in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=source):
                    self.assertTrue(all(_import_ok("devices.py", m, n) for m, n in _imports(source)))
                    self.assertFalse(all(_import_ok("geometry.py", m, n) for m, n in _imports(source)))
                    self.assertFalse(all(_import_ok("capture.py", m, n) for m, n in _imports(source)))
        for module in ("socket", "http", "http.client", "urllib", "urllib.parse", "urllib.request", "ssl",
                       "subprocess", "requests", "asyncio", "sqlite3", "PySide6.QtCore", "jarvis.face.port"):
            for source in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=source):
                    self.assertFalse(all(_import_ok("devices.py", m, n) for m, n in _imports(source)))

    def test_board_allowance_is_exact_and_keeps_other_files_restricted(self) -> None:
        imports = dict(_imports((FACE / "board.py").read_text(encoding="utf-8")))
        self.assertEqual(BOARD_IMPORTS, imports.keys())
        for file in FACE.glob("*.py"):
            if file.name == "board.py":
                continue
            for module in BOARD_IMPORTS - SHELL_IMPORTS - PURE_IMPORTS:
                if (file.name, module) == ("mic.py", "stat"):  # MIC_IMPORTS names stat itself
                    continue
                if (file.name, module) in APP_HOME_ROWS:  # E7HOME3: their own exact rows name it too
                    continue
                with self.subTest(file=file.name, module=module):
                    self.assertFalse(_import_ok(file.name, module, imports[module]))
        for module in ("socket", "http", "http.client", "urllib", "urllib.parse", "urllib.request", "ssl", "subprocess"):
            for source in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=source):
                    self.assertFalse(any(_import_ok("board.py", m, n) for m, n in _imports(source)))

    def test_board_view_import_allowance_is_exact_and_scoped(self) -> None:
        imports = dict(_imports((FACE / "board_view.py").read_text(encoding="utf-8")))
        self.assertEqual(imports, {"collections.abc": {"Mapping"}, "jarvis.face": {"conv_receipts", "port", "timefmt"}})
        for path in FACE.glob("*.py"):
            if path.name != "board_view.py":
                with self.subTest(file=path.name):
                    if path.name != "remaining.py":  # remaining.py holds the same exact pair
                        self.assertFalse(_import_ok(path.name, "jarvis.face", {"port", "timefmt"}))
                    for name in ("port", "timefmt") if path.name != "view.py" else ("timefmt",):  # view.py: VIEW_IMPORTS
                        self.assertFalse(_import_ok(path.name, "jarvis.face", {name}))
        self.assertFalse(_import_ok("board_view.py", "jarvis.face", {"port", "timefmt", "board"}))

    def test_board_src_import_allowance_is_exact_and_scoped(self) -> None:
        imports = dict(_imports((FACE / "board_src.py").read_text(encoding="utf-8")))
        self.assertEqual(imports, {"jarvis.face": {"board"}})
        for path in FACE.glob("*.py"):
            if path.name != "board_src.py":
                with self.subTest(file=path.name):
                    self.assertFalse(_import_ok(path.name, "jarvis.face", {"board"}))
        for module, names in (("jarvis.face", {"board", "port"}), ("jarvis.face", {"port"}),
                              ("jarvis.face", {"timefmt"}), ("jarvis.face.port", {"clean"}),
                              ("datetime", {"datetime"}), ("json", {"json"}), ("pathlib", {"Path"}),
                              ("socket", {"socket"}), ("subprocess", {"subprocess"}), ("os", {"os"})):
            with self.subTest(module=module, names=names):
                self.assertFalse(_import_ok("board_src.py", module, names))

    def test_the_local_service_allowance_is_for_local_service_py_only(self) -> None:
        for module in sorted(LOCAL_SERVICE_IMPORTS - SHELL_IMPORTS - PURE_IMPORTS):
            for source in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=source):
                    self.assertTrue(all(_import_ok("local_service.py", m, n) for m, n in _imports(source)))
                    for other in ("geometry.py", "capture.py", "devices.py", "port.py"):
                        if other == "devices.py" and module in DEVICES_IMPORTS:
                            continue
                        self.assertFalse(all(_import_ok(other, m, n) for m, n in _imports(source)), other)
        for module in ("socket", "http", "http.client", "urllib", "urllib.parse", "urllib.request", "ssl",
                       "subprocess", "requests", "asyncio", "sqlite3", "PySide6.QtCore", "jarvis.connectors.base"):
            for source in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=source):
                    self.assertFalse(all(_import_ok("local_service.py", m, n) for m, n in _imports(source)))

    def test_the_service_host_allowance_is_exact_and_for_service_host_py_only(self) -> None:
        used = {}
        for module, names in _imports((FACE / "service_host.py").read_text(encoding="utf-8")):
            used[module] = used.get(module, set()) | names
        self.assertEqual(used, SERVICE_HOST_IMPORTS)
        extra = [("signal", {"signal"})] + [("jarvis", {n}) for n in SERVICE_HOST_IMPORTS["jarvis"]] \
            + [("jarvis.face", {n}) for n in ("local_service", "local_pair", "net_server", "keystore")]
        for file in FACE.glob("*.py"):
            if file.name == "service_host.py":
                continue
            for module, names in extra:
                with self.subTest(file=file.name, module=module, names=names):
                    # FACESHELL2FIX2: shell.py's own lazy local_service line (SHELL_PY_LAZY) is the one exception
                    lazy = file.name == "shell.py" and (module, names) == SHELL_PY_LAZY
                    lazy = lazy or (file.name == "watch.py" and (module, names) == ("signal", {"signal"}))  # SVCWATCH1
                    self.assertEqual(lazy, _import_ok(file.name, module, names))
        for module in ("socket", "subprocess", "os", "jarvis.face.port", "http.client", "jarvis.talk_tg_out"):
            with self.subTest(module=module):
                self.assertFalse(_import_ok("service_host.py", module, {module}))
        self.assertFalse(_import_ok("service_host.py", "jarvis.face", {"port"}))

    def test_topics_view_import_allowance_is_exact_and_scoped(self) -> None:
        imports = dict(_imports((FACE / "topics_view.py").read_text(encoding="utf-8")))
        self.assertEqual(imports, {"re": {"re"}, "jarvis.face.timefmt": {"ago"}})
        for path in FACE.glob("*.py"):
            if path.name not in {"topics_view.py", "timefmt.py", "board_view.py"}:
                with self.subTest(file=path.name):
                    self.assertFalse(_import_ok(path.name, "jarvis.face.timefmt", {"ago"}))
        for module, names in (("jarvis.face.timefmt", {"ago", "x"}), ("jarvis.face", {"timefmt"}), ("math", {"math"}),
                              ("dataclasses", {"dataclass"}), ("socket", {"socket"})):
            self.assertFalse(_import_ok("topics_view.py", module, names), module)

    def test_only_urllib_parse_is_allowed_from_the_url_and_network_modules(self) -> None:
        refused = ["import urllib", "import urllib.request", "from urllib import request", "from urllib import parse",
                   "from urllib.request import urlopen", "import urllib.error", "from urllib.response import addinfourl",
                   "import http", "import http.client", "import socket", "import urllib.parse, urllib.request",
                   "import URLLIB.PARSE", "import urllib.parse.x", "from urllib.parser import x",
                   "import urllib.parse", "import urllib.parse as p", "import urllib . parse"]
        for source in refused:
            with self.subTest(source=source):
                self.assertFalse(all(_import_ok("md_blocks.py", m, n) for m, n in _imports(source)))
        for source in ("from urllib.parse import urlsplit", "from urllib.parse import urlsplit as split, quote"):
            with self.subTest(source=source):
                self.assertTrue(all(_import_ok("md_blocks.py", m, n) for m, n in _imports(source)))

    def test_the_keystore_branch_allows_exactly_its_own_stdlib_and_nothing_else(self) -> None:
        used = {m for m, _ in _imports((FACE / "keystore.py").read_text(encoding="utf-8"))}
        self.assertEqual(used, KEYSTORE_IMPORTS)  # "only what you use"
        for module in ("ipaddress", "tempfile", "ctypes"):  # the same modules stay refused for other files
            with self.subTest(module=module):
                self.assertFalse(_import_ok("geometry.py", module, {module}))
                self.assertFalse(_import_ok("capture.py", module, {module}))
        refused = ["import socket", "import ssl", "import http", "import http.client", "import urllib",
                   "import urllib.request", "from urllib.parse import urlsplit", "import subprocess",
                   "import ctypes.wintypes", "from ctypes import wintypes", "import shutil", "import threading",
                   "import jarvis.core", "from PySide6.QtCore import QObject", "import math"]
        for source in refused:
            with self.subTest(source=source):
                self.assertFalse(all(_import_ok("keystore.py", m, n) for m, n in _imports(source)))
        for source in ("import ctypes", "import os, sys, json, tempfile, ipaddress",
                       "from dataclasses import dataclass", "from __future__ import annotations"):
            with self.subTest(source=source):
                self.assertTrue(all(_import_ok("keystore.py", m, n) for m, n in _imports(source)))

    def test_the_hotkey_branch_limits_imports_to_its_stdlib(self) -> None:
        source = (FACE / "hotkey.py").read_text(encoding="utf-8")
        allowed = {m for m, _ in _imports(source)}
        self.assertEqual(allowed, {"__future__", "ctypes", "dataclasses", "sys", "typing"})
        for module in allowed:
            self.assertTrue(_import_ok("hotkey.py", module, {module}))
        tree = ast.parse(source)
        ctypes_imports = {node for node in ast.walk(tree) if isinstance(node, ast.Import)
                          and any(alias.name == "ctypes" for alias in node.names)}
        default_os = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "default_os")
        self.assertEqual(len(ctypes_imports), 1)
        self.assertTrue(ctypes_imports <= set(ast.walk(default_os)))
        for path in FACE.rglob("*.py"):
            # keystore keeps its existing DPAPI allowance; APPID1: appid.py makes the one shell32 call that gives the
            # window its own taskbar id (its imports stay exact, see APPID_IMPORTS); PPSHELL2FIX: checked_open.py asks the drive type
            if path.relative_to(FACE).as_posix() not in {"hotkey.py", "keystore.py", "appid.py", "checked_open.py"}:
                self.assertFalse(_import_ok(path.name, "ctypes", {"ctypes"}), path)
        for module in ("socket", "http", "http.client", "urllib", "urllib.request", "urllib.parse", "ssl",
                       "subprocess", "ctypes.wintypes", "os", "math", "pathlib", "jarvis.face.port"):
            for denied in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=denied):
                    self.assertFalse(any(_import_ok("hotkey.py", m, n) for m, n in _imports(denied)))
        self.assertFalse(_import_ok("hotkey.py", "ctypes", {"wintypes"}))

    def test_the_hotkey_msg_allowance_is_exact_and_scoped(self) -> None:
        imports = dict(_imports((FACE / "hotkey_msg.py").read_text(encoding="utf-8")))
        self.assertEqual(imports, {"sys": {"sys"}, "ctypes.wintypes": {"ctypes.wintypes"}})
        for path in FACE.rglob("*.py"):
            if path.name != "hotkey_msg.py":
                with self.subTest(file=path.name):
                    self.assertFalse(_import_ok(path.name, "ctypes.wintypes", {"ctypes.wintypes"}))
        for module, names in (("ctypes", {"ctypes"}), ("ctypes", {"wintypes"}),
                              ("ctypes.wintypes", {"MSG"}), ("socket", {"socket"})):
            with self.subTest(module=module, names=names):
                self.assertFalse(_import_ok("hotkey_msg.py", module, names))

    def test_the_hotkey_bind_allowance_is_exact_and_scoped(self) -> None:
        imports = dict(_imports((FACE / "hotkey_bind.py").read_text(encoding="utf-8")))
        self.assertEqual(imports, HOTKEY_BIND_IMPORTS)
        extras = (("logging", {"logging"}), ("jarvis.face", {"hotkey", "hotkey_msg"}),
                  ("PySide6.QtCore", {"QAbstractNativeEventFilter", "QByteArray"}))
        for path in FACE.rglob("*.py"):
            if path.name == "hotkey_bind.py":
                continue
            for module, names in extras:
                if path.name == "view.py" and module == "PySide6.QtCore":
                    continue  # FACEVIEW1's existing allowance takes any QtCore name
                with self.subTest(file=path.name, module=module):
                    self.assertFalse(_import_ok(path.name, module, names))
        for module, names in (("ctypes", {"ctypes"}), ("socket", {"socket"}), ("subprocess", {"subprocess"}),
                              ("os", {"os"}), ("PySide6.QtCore", {"PySide6.QtCore"}), ("jarvis.face", {"port"}),
                              ("jarvis.face", {"wire"}), ("jarvis.face.port", {"jarvis.face.port"}),
                              ("jarvis.face", {"hotkey"}), ("PySide6.QtCore", {"QAbstractNativeEventFilter"})):
            with self.subTest(module=module, names=names):
                self.assertFalse(_import_ok("hotkey_bind.py", module, names))

    def test_the_service_config_branch_allows_exactly_its_own_stdlib_and_nothing_else(self) -> None:
        used = {m for m, _ in _imports((FACE / "service_config.py").read_text(encoding="utf-8"))}
        self.assertEqual(used, SERVICE_CONFIG_IMPORTS)
        extra = SERVICE_CONFIG_IMPORTS - SHELL_IMPORTS - PURE_IMPORTS
        self.assertEqual(extra, {"ipaddress"})
        for module in sorted(extra):  # stays refused for every other face file without its own allowance
            for other in ("geometry.py", "capture.py", "devices.py", "md_blocks.py", "shell.py"):
                with self.subTest(module=module, file=other):
                    self.assertFalse(_import_ok(other, module, {module}))
        for module in ("socket", "http", "http.client", "urllib", "urllib.parse", "urllib.request", "ssl",
                       "subprocess", "ctypes", "tempfile", "threading", "asyncio", "sqlite3", "shutil", "sys",
                       "PySide6.QtCore", "jarvis.core"):
            for source in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=source):
                    self.assertFalse(all(_import_ok("service_config.py", m, n) for m, n in _imports(source)))

    def test_the_local_pair_branch_allows_exactly_its_own_imports_and_nothing_else(self) -> None:
        used = {m for m, _ in _imports((FACE / "local_pair.py").read_text(encoding="utf-8"))}
        self.assertEqual(used, LOCAL_PAIR_IMPORTS)  # "only what you use"
        others = sorted({p.name for p in FACE.glob("*.py")} - {"local_pair.py", "net_client.py"} | {"geometry.py"})
        for module in ("jarvis.face.devices", "jarvis.face.keystore"):  # refused for every other face file
            for file_name in others:
                with self.subTest(module=module, file=file_name):
                    self.assertFalse(_import_ok(file_name, module, {"Refusal"}))
        refused = ["import socket", "import ssl", "import http", "import http.client", "import urllib",
                   "import urllib.request", "from urllib.parse import urlsplit", "import subprocess",
                   "import ctypes", "import os", "import json", "import threading", "import jarvis.core",
                   "from jarvis.face import shell", "from jarvis.face.port import x", "import math"]
        for source in refused:
            with self.subTest(source=source):
                self.assertFalse(all(_import_ok("local_pair.py", m, n) for m, n in _imports(source)))
    def test_the_wire_branch_allows_exactly_its_imports(self) -> None:
        used = {m for m, _ in _imports((FACE / "wire.py").read_text(encoding="utf-8"))}
        self.assertEqual(used, WIRE_IMPORTS)
        self.assertFalse(_import_ok("geometry.py", "jarvis.face.port", {"jarvis.face.port"}))
        for module in ("socket", "http", "http.client", "urllib", "urllib.request", "urllib.parse", "ssl",
                       "subprocess", "os", "threading", "pathlib", "jarvis.core"):
            for denied in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=denied):
                    self.assertFalse(any(_import_ok("wire.py", m, n) for m, n in _imports(denied)))

    def test_the_net_server_branch_allows_exactly_its_imports(self) -> None:
        used = list(_imports((FACE / "net_server.py").read_text(encoding="utf-8")))
        self.assertTrue(all(_import_ok("net_server.py", m, n) for m, n in used))
        self.assertEqual({m for m, _ in used}, NET_SERVER_IMPORTS | {"jarvis.face"})
        for module in ("subprocess", "os", "sys", "pathlib", "http", "http.server", "http.client", "urllib",
                       "urllib.request", "ssl", "json", "socketserver", "hmac", "ctypes", "jarvis.core"):
            for denied in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=denied):
                    self.assertFalse(any(_import_ok("net_server.py", m, n) for m, n in _imports(denied)))
        for names in ({"local_pair"}, {"local_service"}, NET_SERVER_FACE_NAMES | {"keystore"}, {"port"}):
            self.assertFalse(_import_ok("net_server.py", "jarvis.face", names), names)
        for path in FACE.glob("*.py"):  # the extra modules stay refused for every other face file
            if path.name in {"net_server.py", "pair_form.py", "wire.py", "board_view.py", "view.py"}:
                continue
            for module, names in (("socket", {"socket"}), ("jarvis.face", NET_SERVER_FACE_NAMES)):
                if module == "socket" and path.name == "launch.py":  # SVCLAUNCH1 exact grant
                    continue
                with self.subTest(file=path.name, module=module):
                    self.assertFalse(_import_ok(path.name, module, names))

    def test_the_net_client_branch_allows_exactly_its_imports(self) -> None:
        used = {m for m, _ in _imports((FACE / "net_client.py").read_text(encoding="utf-8"))}
        self.assertEqual(used, NET_CLIENT_IMPORTS)
        for module in ("http", "urllib", "socket", "ssl", "http.server", "urllib.parse", "subprocess", "os", "json",
                       "logging", "jarvis.core", "jarvis.project_folders", "PySide6.QtNetwork"):
            for denied in (f"import {module}", f"from {module} import x"):
                for m, n in _imports(denied):
                    with self.subTest(source=denied):
                        self.assertFalse(_import_ok("net_client.py", m, n))
        for file in FACE.glob("*.py"):  # the HTTP client modules stay refused for every other face file
            if file.name == "net_client.py":
                continue
            for m, n in _imports("import urllib.request\nimport http.client"):
                with self.subTest(file=file.name, module=m):
                    self.assertFalse(_import_ok(file.name, m, n))

    def test_the_timefmt_branch_allows_exactly_math_and_two_datetime_names(self) -> None:
        used = dict(_imports((FACE / "timefmt.py").read_text(encoding="utf-8")))
        self.assertEqual(used, {"math": {"math"}, "datetime": TIMEFMT_DATETIME_NAMES})
        for file in FACE.glob("*.py"):  # datetime stays refused for every other face file except board.py
            if file.name not in {"timefmt.py", "board.py"}:
                with self.subTest(file=file.name):
                    self.assertFalse(_import_ok(file.name, "datetime", TIMEFMT_DATETIME_NAMES))
                    self.assertFalse(_import_ok(file.name, "datetime", {"datetime"}))
        for names in ({"datetime", "timedelta", "timezone"}, {"timezone"}, {"datetime"}, {"date"}, {"x"}):
            self.assertFalse(_import_ok("timefmt.py", "datetime", names), names)
        for module in ("socket", "http", "http.client", "urllib", "urllib.parse", "urllib.request", "ssl", "subprocess",
                       "os", "sys", "time", "locale", "ctypes", "json", "re", "typing", "__future__", "jarvis.face.port"):
            for source in (f"import {module}", f"from {module} import x"):
                with self.subTest(source=source):
                    self.assertFalse(all(_import_ok("timefmt.py", m, n) for m, n in _imports(source)))

    def test_pair_show_import_allowance_is_exact_and_keeps_other_files_restricted(self) -> None:
        used = list(_imports((FACE / "pair_show.py").read_text(encoding="utf-8")))
        self.assertEqual([("math", {"math"})], used)
        self.assertTrue(_import_ok("pair_show.py", "math", {"math"}))
        for module in ("dataclasses", "os", "sys", "pathlib", "jarvis.face.port"):
            with self.subTest(module=module):
                self.assertFalse(_import_ok("pair_show.py", module, {module}))
        # Math already has a general allowance, so this branch grants no extra imports.
        port_granted = {"pair_form.py", "wire.py", "local_service.py", "net_client.py", "view.py",
                        "connect.py", "dictation.py"}  # own branches grant jarvis.face.port (FACEDICT1: dictation.py)
        for name in port_granted & {p.name for p in FACE.glob("*.py")}:  # a stale skip must not hide a later change
            self.assertTrue(_import_ok(name, "jarvis.face.port", {"jarvis.face.port"}))
        for path in FACE.glob("*.py"):
            if path.name == "net_server.py":  # net_server.py holds its own exact allowance
                continue
            for module in ("socket", "subprocess", "jarvis.face.port"):
                if module == "jarvis.face.port" and path.name in port_granted:
                    continue
                if module in ("socket", "subprocess") and path.name == "launch.py":  # SVCLAUNCH1 exact grant
                    continue
                if (path.name, module) == TG_RENDER_PROCESS_ROW:  # TGRENDER1RLFIX exact grant
                    continue
                with self.subTest(file=path.name, module=module):
                    self.assertFalse(_import_ok(path.name, module, {module}))

    def test_the_launch_allowance_is_exact_and_for_launch_py_only(self) -> None:  # SVCLAUNCH1
        self.assertEqual(dict(_imports((FACE / "launch.py").read_text(encoding="utf-8"))), LAUNCH_IMPORTS)
        for module in ("os", "signal", "threading", "http.client", "urllib.request", "ctypes", "winreg",
                       "sqlite3", "jarvis.face.port", "jarvis.face.local_service", "jarvis.face.keystore"):
            for m, n in _imports(f"import {module}\nfrom {module} import x"):
                with self.subTest(source=module, names=sorted(n)):
                    self.assertFalse(_import_ok("launch.py", m, n))
        for name in ("geometry.py", "shell.py", "connect.py", "service_host.py", "view.py"):
            for module in ("socket", "subprocess"):
                with self.subTest(file=name, module=module):
                    self.assertFalse(_import_ok(name, module, {module}))

    def test_qml_has_no_file_network_microphone_clipboard_or_screen_access(self) -> None:
        for path in (FACE / "qml").glob("*.qml"):
            with self.subTest(file=path.name):
                text = path.read_text(encoding="utf-8")
                if path.name == "FaceWindow.qml":       # FACEEXPORT1 / FILEATT1: the save and open dialogs, nothing else
                    text = _strip_export_dialog(text)
                    self.assertIsNotNone(text)
                self.assertNotRegex(text, QML_BANNED)

    def test_export_dialog_strip_is_pinned_to_the_save_and_open_declarations(self) -> None:
        # FACEEXPORT1FIX CDX F6 / FILEATT1: a swapped mode or name, a third dialog or a stray FileDialog use is
        # never stripped
        text = (FACE / "qml" / "FaceWindow.qml").read_text(encoding="utf-8")
        block = re.search(r"\bFileDialog\s*\{[^{}]*\}", text).group(0)
        self.assertIsNone(_strip_export_dialog(text.replace("FileDialog.SaveFile", "FileDialog.OpenFile")))
        self.assertIsNone(_strip_export_dialog(text.replace("FileDialog.OpenFile", "FileDialog.SaveFile")))
        self.assertIsNone(_strip_export_dialog(text.replace("FileDialog.OpenFile", "FileDialog.OpenFiles")))
        self.assertIsNone(_strip_export_dialog(text.replace('"exportDialog"', '"otherDialog"')))
        self.assertIsNone(_strip_export_dialog(text.replace('"attachFileDialog"', '"otherDialog"')))
        self.assertIsNone(_strip_export_dialog(text + "\n" + block))
        self.assertIsNone(_strip_export_dialog(text.replace("exportDialog.open()", "exportDialog.fileMode = 0; exportDialog.open()")))
        self.assertIsNone(_strip_export_dialog(text.replace('defaultSuffix: "md"', 'defaultSuffix: "md"\n        Component.onCompleted: fileMode = FileDialog.OpenFile')))
        option = "        options: FileDialog.DontResolveSymlinks\n"
        first, second, third = text.split(option)    # PPQML1: the link option is required once in each dialog
        for bad in (first + second + option + third, first + option + second + third,
                    text.replace("FileDialog.DontResolveSymlinks", "FileDialog.ReadOnly"),
                    text.replace("exportDialog.open()", "exportDialog.options = 0; exportDialog.open()")):
            with self.subTest(option=bad.count("options")):
                self.assertNotEqual(bad, text)
                self.assertIsNone(_strip_export_dialog(bad))
        stray = _strip_export_dialog(text.replace("exportDialog.open()", "exportDialog.open(); FileDialog.OpenFile"))
        self.assertRegex(stray, QML_BANNED)
        self.assertRegex(_strip_export_dialog(text + "\nFolderDialog {}\n"), QML_BANNED)
        self.assertNotRegex(_strip_export_dialog(text), QML_BANNED)
        for call in ('onRejected: Qt.openUrlExternally("x")', "Component.onCompleted: grabToImage(f)"):
            with self.subTest(call=call):   # FACEEXPORT1FIX3 CDX F6: a banned use inside the dialog body still fails
                inside = text.replace('defaultSuffix: "md"', 'defaultSuffix: "md"\n        ' + call)
                self.assertNotEqual(text, inside)
                self.assertRegex(_strip_export_dialog(inside), QML_BANNED)

    def test_ui_gc_import_allowance_is_exact_and_only_for_ui_gc(self) -> None:
        for module, names in UI_GC_IMPORTS.items():
            self.assertTrue(_import_ok("ui_gc.py", module, set(names)), module)
        self.assertFalse(_import_ok("other.py", "gc", {"gc"}))
        for module, names in (("os", {"os"}), ("threading", {"threading"}), ("jarvis.face", {"view"}),
                              ("jarvis.face.port", {"Row"}), ("PySide6.QtCore", {"QTimer", "QThread"}),
                              ("PySide6.QtCore", {"QTimer"}), ("gc", {"collect"})):
            self.assertFalse(_import_ok("ui_gc.py", module, names), (module, names))

    def test_appid_py_import_allowance_is_exact_and_only_for_appid_py(self) -> None:
        for module, names in APPID_IMPORTS.items():
            self.assertTrue(_import_ok("appid.py", module, set(names)), module)
        self.assertFalse(_import_ok("other.py", "ctypes", {"ctypes"}))
        for module, names in (("ctypes", {"WinDLL"}), ("winreg", {"winreg"}), ("subprocess", {"subprocess"}),
                              ("os", {"os"}), ("jarvis.face.port", {"Row"}), ("PySide6.QtCore", {"QObject"})):
            self.assertFalse(_import_ok("appid.py", module, names), (module, names))
        self.assertFalse(_import_ok("shell.py", "jarvis.face", {"appid"}))

    def test_ctypes_stays_refused_in_every_face_file_but_the_three_named_ones(self) -> None:
        def allowed(face: Path) -> set[str]:   # by path, not by name: a nested file must not hide behind a named one
            return {path.relative_to(face).as_posix() for path in face.rglob("*.py")
                    if _import_ok(path.name, "ctypes", {"ctypes"})}
        self.assertEqual(allowed(FACE), {"appid.py", "checked_open.py", "hotkey.py", "keystore.py"})  # PPSHELL2FIX: the fourth
        with tempfile.TemporaryDirectory() as base:
            (Path(base) / "sub").mkdir()
            for name in ("appid.py", "sub/appid.py", "sub/shell.py"):
                (Path(base) / name).write_text("", encoding="utf-8")
            self.assertEqual(allowed(Path(base)), {"appid.py", "sub/appid.py"})
        for name in ("shell.py", "autostart.py", "launch.py", "appid2.py", "my_appid.py", "appid.pyw", "new_file.py"):
            self.assertFalse(_import_ok(name, "ctypes", {"ctypes"}), name)

    def test_svg_import_allowances_are_exact_and_only_for_their_file(self) -> None:
        for name, allowed in (("svg_check.py", SVG_CHECK_IMPORTS), ("svg_paint.py", SVG_PAINT_IMPORTS)):
            source = (FACE / name).read_text(encoding="utf-8")
            self.assertEqual({module: set(names) for module, names in _imports(source)}, allowed)
            for module, names in allowed.items():
                self.assertTrue(_import_ok(name, module, set(names)), (name, module))
            for module, names in (("os", {"os"}), ("pathlib", {"Path"}), ("logging", {"logging"}),
                                  ("threading", {"Thread"}), ("jarvis.face.port", {"Row"}),
                                  ("jarvis.face", {"view"}), ("PySide6.QtNetwork", {"QNetworkAccessManager"}),
                                  ("PySide6.QtCore", {"QFile", "QRectF"}), ("PySide6.QtCore", {"QRectF"}),
                                  ("PySide6.QtGui", {"QGuiApplication", "QImage", "QPainter"}), ("xml.etree", {"ElementTree"}),
                                  ("PySide6.QtSvg", {"QSvgRenderer"}), ("PySide6.QtSvg", {"QSvgGenerator"}),
                                  ("PySide6.QtSvg", {"QSvgRenderer", "QtSvg"})):
                self.assertFalse(_import_ok(name, module, names), (name, module, names))
        for path in sorted(FACE.glob("*.py")):
            if path.name != "tg_render.py":   # CHATPIC1R: the one row for QtSvg, used in the child alone
                self.assertFalse(_import_ok(path.name, "PySide6.QtSvg", {"QSvgRenderer", "QtSvg"}), path.name)
            if path.name != "svg_check.py":
                self.assertFalse(_import_ok(path.name, "xml.parsers", {"expat"}), path.name)

    def test_checked_open_imports_are_exact_and_only_for_that_file(self) -> None:
        source = (FACE / "checked_open.py").read_text(encoding="utf-8")
        found = [(module, frozenset(names)) for module, names in _imports(source)]
        self.assertCountEqual(found, [(module, frozenset(names)) for module, names in CHECKED_OPEN_IMPORTS])
        for module, names in CHECKED_OPEN_IMPORTS:
            self.assertTrue(_import_ok("checked_open.py", module, set(names)), (module, names))
        for module, names in (("ctypes", {"WinDLL"}), ("ctypes", {"ctypes", "wintypes"}), ("ctypes.wintypes", {"DWORD"}),
                              ("os", {"system"}), ("pathlib", {"Path"}), ("subprocess", {"subprocess"}),
                              ("socket", {"socket"}), ("shutil", {"shutil"}), ("jarvis.face.port", {"Refused"}),
                              ("jarvis.face", {"port"}), ("PySide6.QtCore", {"QObject"})):
            self.assertFalse(_import_ok("checked_open.py", module, names), (module, names))
        for module, names in (("ntpath", {"ntpath"}), ("stat", {"stat"}), ("ctypes", {"wintypes"}),
                              ("msvcrt", {"msvcrt"})):
            self.assertFalse(_import_ok("other.py", module, names), (module, names))

    def test_shell_py_has_no_os_stat_or_ctypes(self) -> None:
        tree = ast.parse((ROOT / "jarvis" / "face" / "shell.py").read_text(encoding="utf-8"))
        names = {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                 for alias in node.names}
        names |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        names |= {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        self.assertIn("read_checked", names)
        self.assertEqual(set(), {name.partition(".")[0] for name in names} & {"os", "stat", "ctypes", "nt"})

    def test_shell_py_import_allowance_is_exact_and_only_for_shell_py(self) -> None:
        for module, names in SHELL_PY_IMPORTS.items():
            self.assertTrue(_import_ok("shell.py", module, set(names)), module)
        self.assertTrue(_import_ok("shell.py", SHELL_PY_LAZY[0], set(SHELL_PY_LAZY[1])))
        for module, names in (("jarvis.face", {"local_service"}), ("jarvis.face", {"view"}),
                              ("jarvis.face", {"geometry", "local_service", "view"}),
                              ("PySide6.QtQuick", {"QQuickWindow"})):
            self.assertFalse(_import_ok("other.py", module, names), (module, names))
        for module, names in (("socket", {"socket"}), ("subprocess", {"subprocess"}), ("os", {"os"}),
                              ("jarvis.face.port", {"Row"}), ("jarvis.talk_core", {"x"}),
                              ("jarvis.brain_port", {"x"}), ("jarvis.face", {"view", "port"}),
                              ("jarvis.face", {"geometry", "local_service", "view"}),
                              ("jarvis.face", {"local_service", "view"}),
                              ("PySide6.QtCore", {"QLockFile", "QFile"}), ("PySide6.QtCore", {"QObject"}),
                              # WINCLOSE2: only the whole-module run_registry import, never a from-import
                              ("jarvis.run_registry", {"register"}), ("jarvis", {"run_registry"}),
                              ("jarvis.run_registry", {"jarvis.run_registry", "register"}),
                              # PPSHELL2: the two checked readers only; os, stat and ctypes stay in that module
                              ("stat", {"stat"}), ("ctypes", {"ctypes"}), ("jarvis.face.checked_open", {"read_checked"}),
                              ("jarvis.face.checked_open", {"jarvis.face.checked_open"}),
                              ("jarvis.face", {"checked_open"}), ("jarvis", {"checked_open"}),
                              # PPSHELL2FIX: the old place outside the face pack stays refused
                              ("jarvis.checked_open", {"local_path", "read_checked"}),
                              ("jarvis.face.checked_open", {"local_path", "read_checked", "os"}),
                              # WINTRAY2: QApplication only; no other widget, no QtGui app, no QtNetwork
                              ("PySide6.QtWidgets", {"QApplication", "QWidget"}),
                              ("PySide6.QtGui", {"QGuiApplication"}), ("PySide6.QtWidgets", {"QSystemTrayIcon"}),
                              ("PySide6.QtNetwork", {"QLocalServer"}), ("jarvis.face", {"tray"}),
                              ("jarvis.face", {"single_instance"}),
                              # WINTRAY2CFIX4: the module is gone, and with it the only QtNetwork permission
                              ("jarvis.face.single_instance", {"jarvis.face.single_instance"})):
            self.assertFalse(_import_ok("shell.py", module, names), (module, names))


class ShellWindowTests(unittest.TestCase):
    """FACESHELL2 replaces the FACESHELL1 small/large window; the full behaviour is in test_face_shell2."""

    def setUp(self) -> None:
        self.warnings: list[str] = []
        self.engine = QQmlApplicationEngine()
        self.engine.warnings.connect(lambda errors: self.warnings.extend(e.toString() for e in errors))
        previous = qInstallMessageHandler(self._message)
        self.addCleanup(qInstallMessageHandler, previous)
        _SEEN.clear()
        _RECORD[0] = True
        self.addCleanup(_RECORD.__setitem__, 0, False)
        self.win, self.face = shell.build(self.engine, shell.sample_service(), lambda: 0.0, shell.MemoryStore(),
                                          [(0, 0, 1920, 1040)], 1.0, sample=True)
        self.win.setProperty("reducedMotion", True)
        self.addCleanup(self._close)
        self.win.show()
        self.assertTrue(QTest.qWaitForWindowExposed(self.win))
        pump(50)

    def _message(self, kind, _context, text) -> None:
        if kind != QtMsgType.QtDebugMsg and re.search(r"\.qml|QML|Binding loop|Polish loop|Layout", text):
            self.warnings.append(text)

    def _close(self) -> None:
        self.win.setProperty("quitting", True)
        self.win.close()
        self.engine.deleteLater()
        pump(10)

    def tearDown(self) -> None:
        self.assertEqual([], self.warnings)
        self.assertEqual([], _SEEN)                       # no jarvis.db, no write, no socket / sqlite / process

    def item(self, name: str):
        found = self.win.findChild(QObject, name)
        self.assertIsNotNone(found, name)
        return found

    def click(self, name: str) -> None:
        item = self.item(name)
        self.assertTrue(item.isVisible(), name)
        point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
        QTest.mouseClick(self.win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
        pump()

    def test_the_shell_starts_in_the_reader_with_the_header_and_two_window_buttons(self) -> None:
        self.assertEqual("reader", self.win.property("shellState"))
        self.assertEqual("Tam ekran", self.item("fullButton").property("label"))
        self.assertEqual("Halkaya küçült", self.item("shrinkButton").property("label"))
        self.assertEqual("Proje · Konu", self.item("focusLabel").property("text"))
        self.assertTrue(self.item("sampleTag").isVisible())

    def test_the_header_buttons_and_the_ring_move_between_the_three_states(self) -> None:
        self.click("fullButton")
        self.assertEqual("full", self.win.property("shellState"))
        self.assertEqual("Pencereye dön", self.item("fullButton").property("label"))
        self.click("fullButton")
        self.assertEqual("reader", self.win.property("shellState"))
        self.click("shrinkButton")
        self.assertEqual("ring", self.win.property("shellState"))
        self.click("ringArea")
        self.assertEqual("reader", self.win.property("shellState"))


class StartTests(unittest.TestCase):
    def test_python_m_jarvis_face_shell_starts_on_its_own(self) -> None:
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        done = subprocess.run([sys.executable, "-m", "jarvis.face.shell", "--check"], cwd=ROOT, env=env,  # nosec B603
                              capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertNotRegex(done.stderr, r"\.qml:\d|QML|Binding loop")


class FirstLogTests(unittest.TestCase):
    """FIRSTANSWIRE1: numbers only, into the one file --first-log names; no flag, no file."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.path = self.dir / "first.json"
        self.t = 0

    def log(self):
        return shell.FirstLog(FirstAnswer(), lambda: self.t, self.path)

    def started(self, argv):
        """main(argv) up to build, on temp state only: (exit code or None, build's first=, stderr)."""
        class Stop(Exception):
            pass
        store = mock.Mock()
        store.load.return_value = shell.connect.keystore.Refusal("no key")
        store.load_address.return_value = None
        err, code = io.StringIO(), None
        with mock.patch.object(shell, "SAMPLE_LOCK", self.dir / "locks" / "s.lock"), \
                mock.patch.object(shell, "SERVICE_OFF_SCREEN", False), \
                mock.patch.object(shell.connect.keystore, "default", return_value=store), \
                mock.patch.object(run_registry, "register", return_value=run_registry.Ok("")), \
                mock.patch.object(shell, "_REAL_APP", type("NoApp", (), {})), \
                mock.patch.object(shell, "build", side_effect=Stop) as build, contextlib.redirect_stderr(err):
            try:
                code = shell.main(argv)
            except Stop:
                pass
        return code, build.call_args.kwargs["first"] if build.called else "not built", err.getvalue()

    def test_no_path_writes_nothing(self):
        with mock.patch.object(shell, "FirstLog", side_effect=AssertionError("recorder without a path")):
            self.assertEqual(self.started(["--sample"])[:2], (None, None))
        self.assertEqual([p for p in self.dir.rglob("*") if p.is_file() and p.suffix != ".lock"], [])
        code, first, _ = self.started(["--sample", "--first-log", str(self.path)])  # control: the flag does record
        self.assertIsNone(code)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "[]")  # claimed at start, no number yet
        first.sent("t", 0)
        first.text_shown("t", 7_000_000)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [{"text_ms": 7, "sound_ms": None}])

    def test_row_has_no_message_text(self):
        log = self.log()
        self.assertIsNone(log.sent("in:pc:gizli-soru", 0))
        self.assertIsNone(log.sent("in:pc:gizli-iki", 0))
        self.assertEqual(log.text_shown("in:pc:gizli-soru", 1_500_000_000), 1500)
        self.assertEqual(log.sound_started("in:pc:gizli-soru", 2_000_000_000), 2000)
        raw = self.path.read_text(encoding="utf-8")
        self.assertEqual(json.loads(raw), [{"text_ms": 1500, "sound_ms": 2000}, {"text_ms": None, "sound_ms": None}])
        self.assertRegex(raw, r'\A[\[\]{}:, 0-9]*(?:(?:"text_ms"|"sound_ms"|null)[\[\]{}:, 0-9]*)*\Z')
        self.assertEqual([p.name for p in self.dir.iterdir()], ["first.json"])  # no temp file stays

    def test_the_file_keeps_the_last_fifty_turns(self):
        log = self.log()
        for i in range(53):
            log.sent(f"t{i}", 0)
            log.text_shown(f"t{i}", i * 1_000_000)
        rows = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual([r["text_ms"] for r in rows], list(range(3, 53)))

    def test_a_refused_stamp_writes_nothing(self):
        log = self.log()
        log.sent("t", 0)
        self.assertEqual(log.text_shown("t", 5_000_000), 5)
        self.path.unlink()
        self.assertEqual(log.text_shown("t", 6_000_000).reason, "already_stamped")
        self.assertEqual(log.sound_started("x", 6_000_000).reason, "unknown_turn")
        self.assertFalse(self.path.exists())

    def test_a_cancelled_last_turn_leaves_no_row_in_the_file(self):
        log = self.log()
        log.sent("a", 0)
        log.sent("b", 0)
        log.text_shown("a", 5_000_000)
        self.assertEqual(len(json.loads(self.path.read_text(encoding="utf-8"))), 2)
        self.assertIsNone(log.cancel("b"))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [{"text_ms": 5, "sound_ms": None}])
        self.path.unlink()
        self.assertEqual(log.cancel("b").reason, "unknown_turn")
        self.assertFalse(self.path.exists())  # a refused cancel writes nothing

    def test_a_log_name_near_the_length_cap_is_still_saved(self):
        self.path = Path("\\\\?\\" + str(self.dir / ("a" * 250 + ".json")))  # 255: NTFS's cap; the prefix lifts MAX_PATH
        log = self.log()
        log.sent("t", 0)
        self.assertEqual(log.text_shown("t", 5_000_000), 5)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [{"text_ms": 5, "sound_ms": None}])
        self.assertEqual([p.name for p in self.dir.iterdir()], [self.path.name])

    def test_a_failed_write_never_raises_and_its_left_temp_file_is_replaced(self):
        log = self.log()
        log.sent("t", 0)
        with mock.patch.object(Path, "replace", side_effect=PermissionError("held")):
            self.assertEqual(log.text_shown("t", 5_000_000), 5)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "[]")
        self.assertEqual(log.sound_started("t", 6_000_000), 6)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [{"text_ms": 5, "sound_ms": 6}])
        self.assertEqual([p.name for p in self.dir.iterdir()], ["first.json"])

    def test_another_programs_temp_file_is_left_alone(self):
        log = self.log()
        log.sent("t", 0)
        other = self.path.with_name("first.json.tmp")
        other.write_text("theirs", encoding="utf-8")
        self.assertEqual(log.text_shown("t", 5_000_000), 5)
        self.assertEqual(other.read_text(encoding="utf-8"), "theirs")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [{"text_ms": 5, "sound_ms": None}])

    def test_two_recorders_never_share_a_temp_name(self):
        names = []
        with mock.patch.object(Path, "replace", lambda tmp, to: names.append(tmp.name)):
            for name in ("a", "b"):
                self.path = self.dir / name / "first.json"
                self.path.parent.mkdir()
                log = self.log()
                log.sent("t", 0)
                log.text_shown("t", 5_000_000)
        self.assertEqual(len(set(names)), 2)

    def test_a_file_that_appears_after_the_check_is_not_replaced(self):
        def taken(raw):
            self.path.write_text("theirs", encoding="utf-8")  # another program, between the check and the claim
            return self.path
        with mock.patch.object(shell, "first_log_path", side_effect=taken):
            code, first, err = self.started(["--sample", "--first-log", str(self.path)])
        self.assertEqual((code, first), (None, None))  # the window still opens
        self.assertIn("nothing is recorded", err)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "theirs")

    def test_a_second_window_on_the_same_path_records_nothing_and_says_so(self):
        argv = ["--sample", "--first-log", str(self.path)]
        _, first, err = self.started(argv)
        self.assertNotIn("nothing is recorded", err)
        first.sent("t", 0)
        first.text_shown("t", 0)
        before = self.path.read_text(encoding="utf-8")
        code, second, err = self.started(argv)
        self.assertEqual((code, second), (None, None))
        self.assertIn("nothing is recorded", err)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_a_lost_answer_is_explained_on_stderr_and_not_in_the_file(self):
        log, err = self.log(), io.StringIO()
        with contextlib.redirect_stderr(err):
            log.lost()
        self.assertIn("first sounds are no longer recorded", err.getvalue())
        self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "[]")

    def test_refused_paths(self):
        root, home = self.dir / "root", self.dir / "home"
        for d in (root / "data", home / ".jarvis"):
            d.mkdir(parents=True)
        def ask(raw):
            return shell.first_log_path(raw, root, home)
        self.assertEqual(ask(str(self.path)), self.path)
        for raw in ("", "--sample", "first.json", "C:first.json", None, 5, b"C:/x.json", str(root / "f.json"),
                    str(root / "data" / "f.json"), str(home / ".jarvis" / "f.json"), str(self.path) + ":ads",
                    "\\\\host\\share\\f.json", str(self.dir / "missing" / "f.json"), "C:/a\x00b.json"):
            with self.subTest(raw=raw):
                self.assertIsNone(ask(raw))
        self.path.write_text("mine", encoding="utf-8")
        self.assertEqual(ask(str(self.path)), self.path)  # occupied: the exclusive create at start refuses it
        for error in (OSError("disk"), ValueError("bad"), RuntimeError("no home")):
            with mock.patch.object(shell, "_pick", side_effect=error):
                self.assertIsNone(ask(str(self.dir / "g.json")))
        real = Path.open
        def denied(path, *args, **kwargs):
            if path == self.dir / "g.json":
                raise PermissionError("denied")
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, "open", denied):
            self.assertEqual(self.started(["--sample", "--first-log", str(self.dir / "g.json")])[:2], (None, None))

    def test_main_refuses_a_bad_path_before_any_window(self):
        for argv in (["--first-log"], ["--first-log", "first.json"], ["--first-log", "--sample"],
                     ["--first-log", str(shell.ROOT / "data" / "f.json")]):
            with self.subTest(argv=argv):
                code, first, err = self.started(argv)
                self.assertEqual((code, first), (2, "not built"))
                self.assertIn("--first-log", err)

    def test_a_pack_without_the_clock_starts_and_says_so(self):
        with mock.patch.dict(sys.modules, {"jarvis.first_answer": None}):
            code, first, err = self.started(["--sample", "--first-log", str(self.path)])
        self.assertEqual((code, first), (None, None))
        self.assertIn("nothing is recorded", err)
        self.assertFalse(self.path.exists())  # no recorder, no claimed file

    def test_build_hands_the_recorder_to_the_window(self):
        class Stop(Exception):
            pass
        first = object()
        with mock.patch.object(shell.view, "FaceView", side_effect=Stop) as made, self.assertRaises(Stop):
            shell.build(None, shell.sample_service(), lambda: 0.0, None, first=first)
        self.assertIs(made.call_args.kwargs["first"], first)


class HttpService:
    """A window's service over the real door: /command and /blob through the Harness (no socket)."""

    def __init__(self, run, device, key, peer):
        self.run, self.device, self.key, self.peer, self.sent = run, device, key, peer, []

    def view(self):
        return self.run.svc.view(self.device)

    def send(self, command):
        self.sent.append(command)
        if command["name"] != "output_get":  # E2WIRE1RL: any other command, through the same door
            from jarvis.face import wire
            body = wire.encode_command(shell.view.port.Command(**command))
            _status, answer = self.run.h.ask(self.run.net.req("POST", "/command", body, key=self.key), self.peer)
            return wire.decode_command_response(answer)[0] or shell.view.port.Command(**command)
        reason = self.run.post(command["entry_id"], command["index"], command["job"], self.key, self.peer)
        return shell.view.port.Refusal(reason) if reason else shell.view.port.Command(**command)

    def fetch_output(self, job):
        status, data = self.run.h.ask(self.run.net.req("GET", "/blob/out/output/%s/0" % job, key=self.key), self.peer)
        return data if status == 200 else shell.view.port.Refusal("not_available")


class OutputsTests(unittest.TestCase):
    """CHATFILEWIRE1: "Aç", "İndir" and the picture, from the click in the real view to the real service and disk.

    predator: in process. loopback: the Predator's window over the door. nitro: another machine over the same door.
    The receive folder and the opener are always the test's own."""

    SETUPS = ("predator", "loopback", "nitro")
    SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 20">'
           b'<rect x="0" y="0" width="40" height="20" fill="#ff0000"/></svg>')
    FILES = {"a.md": b"# bir", "b.csv": b"x,y", "c.svg": SVG}

    def host(self, files=None, **kw):
        from tests import test_face_service_host as hosts
        run = hosts.output_host(self, self.FILES if files is None else files, **kw)
        run.row = run.talk()
        return run

    def window(self, run, setup, **kw):
        from tests import test_face_view as faces
        if setup == "predator":
            service, mode = run.svc, ("local", "")
        elif setup == "loopback":
            service, mode = HttpService(run, *run.h.local, run.net.net_server.LOOPBACK), ("remote", "127.0.0.1")
        else:
            service, mode = HttpService(run, run.device, run.key, run.net.TAIL), ("remote", "10.0.0.2")
        downloads = Path(run.base, "downloads-" + setup)
        downloads.mkdir()
        opened, engine = [], mock.Mock()
        options = {"output_root": run.out, "receive": str(downloads / "JARVIS"),
                   "opener": lambda path: opened.append(path) or True, "root": Path(run.base, "repo"),
                   "home": Path(run.base, "user"), **kw}
        face = shell.view.FaceView(service, faces.Clock())
        face.setConnection(*mode)
        face.refresh()
        outputs = shell.Outputs(**options)
        return mock.Mock(spec_set=["face", "outputs", "opened", "folder", "service", "engine", "on"], face=face,
                         outputs=outputs, opened=opened, folder=downloads / "JARVIS", service=service, engine=engine,
                         on=outputs.attach(face, engine))

    def until(self, ready):
        for _ in range(6000):       # a hang guard only
            if ready():
                return
            pump(10)
        self.fail("no answer")

    def said(self, win):
        self.until(lambda: win.face.outputNotice)
        return win.face.outputNotice["text"]

    def drawn(self, win, row, index):
        key = "%s#%d" % (row, index)
        self.until(lambda: key in win.face.outputPictures)
        return win.face.outputPictures[key]

    def test_missing_folder_or_opener_switches_nothing_on(self):
        for bad in ({"receive": None}, {"receive": Path("C:/x")}, {"opener": None}, {"opener": "notepad"}):
            with self.subTest(bad=bad):
                face, engine = mock.Mock(), mock.Mock()
                given = {"output_root": None, "receive": "C:\\x", "opener": lambda _p: True, **bad}
                self.assertIs(shell.Outputs(**given).attach(face, engine), False)
                self.assertEqual((face.method_calls, engine.method_calls), ([], []))

    def test_a_pack_without_the_file_modules_switches_nothing_on(self):
        for name in ("jarvis.output_file", "jarvis.open_output", "jarvis.face.svg_paint", "jarvis.face.tg_render"):
            face, engine = mock.Mock(), mock.Mock()
            with self.subTest(name=name), mock.patch.dict(sys.modules, {name: None}):
                parent, _, leaf = name.rpartition(".")
                held = sys.modules[parent]
                kept = held.__dict__.pop(leaf, None)
                try:
                    self.assertIs(shell.Outputs(None, "C:\\x", lambda _p: True).attach(face, engine), False)
                finally:
                    if kept is not None:
                        setattr(held, leaf, kept)
                self.assertEqual((face.method_calls, engine.method_calls), ([], []))

    def test_loopback_window_opens_original(self):
        run = self.host({"a.docx": b"# bir"})  # E2HOST1: a .md opens as the card, see the next test
        for setup in ("predator", "loopback"):
            with self.subTest(setup=setup):
                win = self.window(run, setup)
                self.assertIsNone(win.face.outputOpen(run.row, 0))
                self.assertEqual(self.said(win), "Açıldı")
                self.assertEqual(win.opened, [str(Path(run.out, "a.docx"))])
                self.assertFalse(win.folder.exists())  # no copy

    def test_a_text_opens_as_the_card_in_the_own_window_and_not_in_windows(self):
        for setup in ("predator", "loopback"):
            with self.subTest(setup=setup):
                run = self.host()
                win = self.window(run, setup)
                self.assertIsNone(win.face.outputOpen(run.row, 0))
                self.until(lambda: win.face.refresh() or win.face._vm.holo is not None)
                self.assertEqual(win.face._vm.holo, {"kind": "text", "title": "a.md", "text": "# bir"})
                self.assertEqual((win.opened, win.face.outputNotice), ([], {}))
                self.assertFalse(win.folder.exists())  # no copy

    def test_nitro_window_opens_its_own_copy(self):
        run = self.host()
        win = self.window(run, "nitro", output_root=None)
        win.face.outputOpen(run.row, 0)
        self.assertEqual(self.said(win), "Açıldı")
        self.assertEqual(win.opened, [str(win.folder / "a.md")])
        self.assertEqual((win.folder / "a.md").read_bytes(), b"# bir")

    def test_nitro_open_never_reaches_the_service_opener(self):
        run = self.host()
        predator, nitro = self.window(run, "predator"), self.window(run, "nitro")
        nitro.face.outputOpen(run.row, 0)
        self.assertEqual(self.said(nitro), "Açıldı")
        self.assertEqual((predator.opened, len(nitro.opened)), ([], 1))
        self.assertNotEqual(nitro.opened, [str(Path(run.out, "a.md"))])  # not the Predator's file, even when known
        self.assertEqual([c["name"] for c in nitro.service.sent], ["output_get"])
        self.assertEqual(set(nitro.service.sent[0]), {"name", "entry_id", "index", "job"})  # no path, no name

    def test_every_step_asks_with_its_own_job_id(self):
        run = self.host()
        win = self.window(run, "nitro", output_root=None)
        for _ in range(5):
            win.face.outputOpen(run.row, 0)
            self.assertEqual(self.said(win), "Açıldı")
        jobs = [c["job"] for c in win.service.sent if c["name"] == "output_get"]
        self.assertEqual((len(jobs), len(set(jobs))), (5, 5))
        for job in jobs:
            self.assertRegex(job, r"\A[0-9a-f]{32}\Z")

    def test_open_without_an_output_folder_fails_in_words(self):
        run = self.host({"a.docx": b"# bir"})
        win = self.window(run, "predator", output_root=None)
        win.face.outputOpen(run.row, 0)
        self.assertEqual((self.said(win), win.opened), ("İşlem yapılamadı", []))
        self.assertEqual(win.outputs._work("open", run.row, 0, "a.docx", win.service, True), ("failed", None))

    def test_an_opener_that_fails_is_said(self):
        run = self.host({"a.docx": b"# bir"})
        win = self.window(run, "predator", opener=lambda _path: False)
        win.face.outputOpen(run.row, 0)
        self.assertEqual(self.said(win), "İşlem yapılamadı")

    def test_save_fills_the_receive_folder_and_overwrites_nothing(self):
        run = self.host()
        for setup in self.SETUPS:
            with self.subTest(setup=setup):
                win = self.window(run, setup)
                win.folder.mkdir()
                (win.folder / "b.csv").write_bytes(b"eski")
                win.face.outputSave(run.row, 1)
                self.assertEqual(self.said(win), "İndirilenler içindeki JARVIS klasörüne kaydedildi")
                self.assertEqual({p.name: p.read_bytes() for p in win.folder.iterdir()},
                                 {"b.csv": b"eski", "b (2).csv": b"x,y"})
                self.assertEqual(win.opened, [])

    def test_a_name_that_read_refuses_is_not_called_saved(self):
        run = self.host()
        files = shell.Outputs(None, str(Path(run.base, "JARVIS")), lambda _p: True, Path(run.base, "repo"),
                              Path(run.base, "user"))
        self.assertTrue(files.attach(mock.Mock(), mock.Mock()))
        real, asked = files._files, []

        def save(folder, name, data):
            asked.append(name)
            path = str(Path(folder, "n (2) (2).md"))
            Path(path).write_bytes(data)
            return path
        files._files = mock.Mock(save=save, read=real.read)
        self.assertIsNone(files._keep("n (2).md", b"x"))
        files._files = mock.Mock(save=lambda *_a: real.Refused("failed"), read=real.read)
        self.assertIsNone(files._keep("n (2).md", b"x"))
        files._files = mock.Mock(save=save, read=lambda *_a: b"another file")
        self.assertIsNone(files._keep("n (2).md", b"x"))
        self.assertEqual(asked, ["n (2).md"] * 2)  # a returned name never goes back to save()

    def test_protected_receive_folder_refused(self):
        run = self.host()
        for i, (receive, make) in enumerate(((Path(run.base, "repo", "JARVIS"), True),
                                             (Path(run.base, "user", ".jarvis", "JARVIS"), True),
                                             (Path(run.base, "yok", "JARVIS"), False))):
            with self.subTest(receive=receive.parent.name):
                if make:
                    receive.parent.mkdir(parents=True)
                outputs = shell.Outputs(None, str(receive), lambda _p: True, Path(run.base, "repo"),
                                        Path(run.base, "user"))
                self.assertTrue(outputs.attach(mock.Mock(), mock.Mock()))
                self.assertIsNone(outputs._keep("a.md", b"x"))
                self.assertFalse(receive.exists())
        win = self.window(run, "nitro", receive=str(Path(run.base, "repo", "JARVIS")))
        win.face.outputSave(run.row, 0)
        self.assertEqual(self.said(win), "İşlem yapılamadı")

    def test_gone_file_shows_text(self):
        run = self.host()
        for name in self.FILES:
            Path(run.out, name).unlink()
        for setup in self.SETUPS:
            with self.subTest(setup=setup):
                win = self.window(run, setup)
                win.face.outputOpen(run.row, 0)
                self.assertEqual(self.said(win), "Dosya artık yok")
                win.face.outputSave(run.row, 1)
                self.until(lambda win=win: win.face.outputNotice.get("index") == 1)
                self.assertEqual(self.said(win), "Dosya artık yok")
                win.face.outputPictureAsk(run.row, 2)
                self.assertEqual(self.drawn(win, run.row, 2), {"text": "Dosya artık yok"})
                self.assertEqual(win.opened, [])

    def test_refused_svg_shows_text(self):
        bad = self.SVG.replace(b"<rect", b"<script>x</script><rect")
        run = self.host({"c.svg": bad})
        for setup in self.SETUPS:
            with self.subTest(setup=setup):
                win = self.window(run, setup)
                win.face.outputPictureAsk(run.row, 0)
                self.assertEqual(self.drawn(win, run.row, 0), {"text": "Resim gösterilemiyor, indirebilirsin"})
        # what the drawer hands back is checked again before the window may show it
        win.outputs._render = lambda *_a: b"not a png"
        self.assertEqual(win.outputs._draw("0" * 32, bad), ("failed", None))

    def picture(self, setup):
        run = self.host()
        win = self.window(run, setup)
        win.face.outputPictureAsk(run.row, 2)
        source = self.drawn(win, run.row, 2)["source"]
        self.assertRegex(source, r"\Aimage://ciktilar/[0-9a-f]{32}\Z")
        (provider, pictures), = [c.args for c in win.engine.addImageProvider.call_args_list]
        self.assertEqual(provider, "ciktilar")
        image = pictures.requestImage(source.rpartition("/")[2], None, None)
        image = image[0] if isinstance(image, tuple) else image
        self.assertEqual((image.width(), image.height()), (shell.PICTURE_WIDTH, shell.PICTURE_WIDTH // 2))
        self.assertEqual(image.pixelColor(100, 100).name(), "#ff0000")
        self.assertFalse(win.folder.exists())   # looking saves nothing

    def test_picture_shown_local(self):
        self.picture("predator")
        self.picture("loopback")

    def test_picture_shown_nitro(self):
        self.picture("nitro")

    def queue(self, run, setup="predator"):
        """A window whose pool is the test's: work waits in `steps` until step() runs it."""
        win = self.window(run, setup)
        steps = []
        patch = mock.patch.object(win.face, "runAside", lambda work, done: steps.append((work, done)))
        patch.start()
        self.addCleanup(patch.stop)

        def step():
            work, done = steps.pop(0)
            done(work())
        return win, steps, step

    def test_second_click_in_flight_is_dropped(self):
        run = self.host({"a.docx": b"# bir", "b.csv": b"x,y"})
        win, steps, step = self.queue(run)
        win.face.outputOpen(run.row, 0)
        win.face.outputOpen(run.row, 0)
        win.face.outputSave(run.row, 1)
        self.assertEqual(len(steps), 1)
        step()
        self.assertEqual((len(win.opened), steps, win.folder.exists()), (1, [], False))
        win.face.outputSave(run.row, 1)     # the answer came: the next click counts again
        step()
        self.assertTrue((win.folder / "b.csv").exists())

    def test_one_step_at_a_time_and_a_click_goes_before_pictures(self):
        run = self.host({"1.svg": self.SVG, "2.svg": self.SVG, "a.md": b"x"})
        win, steps, step = self.queue(run)
        order = []
        win.outputs._work = lambda kind, _row, index, *_a: order.append((kind, index)) or ("failed", None)
        win.face.outputPictureAsk(run.row, 0)
        win.face.outputPictureAsk(run.row, 1)
        win.face.outputSave(run.row, 2)
        win.face.outputSave(run.row, 1)     # a second click never takes the place of the waiting one
        for _ in range(3):
            self.assertEqual(len(steps), 1)     # two asks of one device would drop each other in the outbox
            step()
        self.assertEqual((order, steps), ([("picture", 0), ("keep", 2), ("picture", 1)], []))

    def test_a_row_that_left_or_a_broken_step_frees_the_queue(self):
        run = self.host()
        win, steps, step = self.queue(run)
        with mock.patch.object(win.face, "runAside", side_effect=RuntimeError):
            win.face.outputSave(run.row, 1)
        self.assertEqual(self.said(win), "İşlem yapılamadı")
        win.face.outputSave(run.row, 1)
        steps.pop()[1](None)        # the work raised
        self.assertEqual((self.said(win), win.outputs._click, win.outputs._busy), ("İşlem yapılamadı", None, False))
        win.outputs._clicked("keep", "reply:yok", 0)
        self.assertEqual((steps, win.outputs._click), ([], None))
        win.face.outputSave(run.row, 1)
        self.assertEqual(len(steps), 1)

    def test_every_answer_of_the_service_is_a_code_and_never_raises(self):
        port = shell.view.port
        ok = port.Command(name="output_get", entry_id="reply:1", index=0, job="0" * 32)

        def fake(sent, got=None):
            def send(_command):
                if isinstance(sent, Exception):
                    raise sent
                return sent
            return mock.Mock(spec_set=["send", "fetch"], send=send, fetch=lambda *_a: got)
        lost = shell.net_client.ServiceUnavailable("x")
        for service, code in ((fake(lost), "no_link"), (fake(RuntimeError("x")), "failed"), (fake(None), "failed"),
                              (fake(port.Refusal("too_large")), "too_large"), (fake(port.Refusal("gone")), "gone"),
                              (fake(port.Refusal("too_big")), "too_large"),
                              (fake(port.Refusal("unreachable")), "no_link"),
                              (fake(port.Refusal("unpaired")), "no_link"),
                              (fake(port.Refusal("unknown_output")), "failed"),
                              (fake(ok, (404, b"")), "failed"), (fake(ok, (200, "text")), "failed"),
                              (fake(ok, None), "failed"), (fake(ok, (200, b"x")), b"x"), (object(), "failed")):
            self.assertEqual(shell.Outputs._fetch(service, "reply:1", 0, "0" * 32), code)
        for data, code in ((b"x", b"x"), (port.Refusal("unreachable"), "no_link"), (None, "failed"), ("x", "failed")):
            remote = mock.Mock(spec_set=["send", "fetch_output"], send=lambda _c: ok, fetch_output=lambda _j, d=data: d)
            self.assertEqual(shell.Outputs._fetch(remote, "reply:1", 0, "0" * 32), code)

    def test_the_real_window_gets_them_and_the_sample_does_not(self):
        given = []
        fake = mock.Mock(attach=lambda face, engine: given.append((face, engine)))
        for sample, count in ((True, 0), (False, 1)):
            engine = QQmlApplicationEngine()
            win, face = shell.build(engine, shell.sample_service(), lambda: 0.0, shell.MemoryStore(),
                                    [(0, 0, 1920, 1040)], 1.0, sample=sample, outputs=fake)
            self.assertEqual(len(given), count)
            if given:
                self.assertEqual(given, [(face, engine)])
            win.close()
            engine.deleteLater()
            pump(20)

    def test_user_outputs_names_the_folder_and_makes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            for place, receive, root in ((tmp, str(Path(tmp, "JARVIS")), str(Path(tmp, "out"))), ("", None, None)):
                with mock.patch("jarvis.job_sources.out_root", return_value=root), mock.patch.object(shell.QStandardPaths, "writableLocation", return_value=place), \
                        mock.patch.object(shell.QDesktopServices, "openUrl", return_value=True) as opened:
                    made = shell.user_outputs(Path(tmp, "repo"))
                    self.assertEqual((made._receive, made._output_root), (receive, root))
                    opened.assert_not_called()
                    self.assertIs(made._opener(str(Path(tmp, "a.md"))), True)
                    self.assertTrue(opened.call_args.args[0].isLocalFile())
            self.assertEqual(os.listdir(tmp), [])

    def test_main_gives_them_to_a_connected_window_only(self):
        seen = []

        class Stop(Exception):
            pass

        def build(*_args, **kwargs):
            seen.append(kwargs["outputs"])
            raise Stop
        store = mock.Mock()
        store.load.return_value = shell.connect.keystore.Refusal("no key")
        store.load_address.return_value = None
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(shell, "SAMPLE_LOCK", Path(tmp) / "s.lock"), \
                mock.patch.object(shell, "SERVICE_OFF_SCREEN", False), \
                mock.patch.object(shell.connect.keystore, "default", return_value=store), \
                mock.patch.object(run_registry, "register", return_value=run_registry.Ok("")), \
                mock.patch.object(shell, "_REAL_APP", type("NoApp", (), {})), \
                mock.patch.object(shell, "user_outputs", return_value="the user's folders") as made, \
                mock.patch.object(shell, "build", side_effect=build), contextlib.redirect_stderr(io.StringIO()):
            for argv in (["--sample"], []):
                with self.assertRaises(Stop):
                    shell.main(argv)
            made.assert_called_once_with()
        self.assertEqual(seen, [None, "the user's folders"])


if __name__ == "__main__":
    unittest.main()
