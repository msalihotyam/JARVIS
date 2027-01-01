"""FACEVIEW1: FaceView, the window's one QML adapter, over port.FakeService with an injected clock."""

import itertools
import logging
import os
import re
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"  # forced: an inherited xcb on a headless runner would abort

import shiboken6  # noqa: E402
from PySide6.QtCore import Property, QCoreApplication, QEvent, QObject, QPersistentModelIndex, Qt, QThreadPool, QUrl  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQuickControls2 import QQuickStyle  # noqa: E402

from jarvis.face import net_client, pair_form, port, speak_player, status_word, tokens, view, wire  # noqa: E402
from jarvis.face import local_service as local_service_module  # noqa: E402
from jarvis.first_answer import FirstAnswer  # noqa: E402
from tests import test_face_speak_bind as bind  # noqa: E402 - module alias: no TestCase rerun
from tests.adversarial import HOSTILE_TEXT, each  # noqa: E402
from tests.test_face_ui_gc import own_views  # noqa: E402

APP = QGuiApplication.instance() or QGuiApplication([])
QQuickStyle.setStyle("Basic")  # as shell.run does; the first window of the process fixes the style
SOURCE = Path(view.__file__).read_text(encoding="utf-8")


def row(i, who="JARVIS", text="merhaba", **kw):
    return port.Row(entry_id=str(i), kind="turn", who=who, label="Masaüstü", text=text, time=f"t{i}", **kw)


def vm(*rows, link="ok", mode="yazili", window="normal"):
    return port.ViewModel(rows=tuple(rows), ring="idle", focus_label="", mode=mode, window=window, link=link)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class Script:
    """A service whose view() answers come from a list of callables."""

    def __init__(self, *answers, clock=None):
        self.answers, self.clock, self.sent = list(answers), clock, []

    def view(self):
        return self.answers.pop(0)() if len(self.answers) > 1 else self.answers[0]()

    def send(self, d):
        self.sent.append(d)
        return port.validate(d, port.ViewModel((), "idle", "", "yazili", "normal", link="ok"))


def signals(face):
    """(name, first, last): the inserted/removed range, or dataChanged's top-left and bottom-right rows."""
    seen = []
    m = face.rows
    m.modelReset.connect(lambda: seen.append(("modelReset", None, None)))
    for name in ("rowsInserted", "rowsRemoved"):
        getattr(m, name).connect(lambda parent, first, last, n=name: seen.append((n, first, last)))
    m.dataChanged.connect(lambda top, bottom, *roles: seen.append(("dataChanged", top.row(), bottom.row())))
    return seen


class FaceViewTest(unittest.TestCase):
    def test_service_shape_only_and_static_imports(self):  # acceptance 1, negative 6
        for banned in ("QtWidgets", "QtNetwork", "QtMultimedia", "QtGui", "socket", "subprocess", " open(",
                       "local_" + "service", "talk_" + "card", "def heartbeat", "project_folders", "environ"):
            self.assertNotIn(banned, SOURCE, banned)
        imports = [ln for ln in SOURCE.splitlines() if ln.startswith(("import ", "from "))]
        self.assertEqual(len(imports), 4)
        self.assertEqual(imports[2], "from PySide6.QtQml import qmlRegisterSingletonType")  # ASTRA1AR: registers the Theme singleton
        self.assertFalse([ln for ln in imports if "talk_" in ln or "brain_" in ln])

    def test_roles_blocks_and_salih_plain(self):  # acceptance 2, contract 7-8
        face = view.FaceView(port.FakeService(views=(vm(row(1, "Salih", "**a**"), row(2, text="# B\n\n- x")),)), Clock())
        m = face.rows
        self.assertEqual([bytes(v).decode() for v in m.roleNames().values()], list(view.ROLES))
        salih, jarvis = m.rows
        self.assertEqual(salih["who"], "salih")
        self.assertEqual([b["t"] for b in salih["blocks"]], ["p"])
        self.assertEqual(salih["blocks"][0]["spans"][0]["s"], "**a**")
        self.assertEqual([b["t"] for b in jarvis["blocks"]], ["h", "ul"])
        self.assertEqual(set(jarvis["blocks"][0]), {"t", "level", "spans", "items", "head", "rows", "align", "lang", "text"})
        self.assertEqual(m.data(m.index(1, 0), view.Qt.ItemDataRole.UserRole + 1), "2")
        self.assertIsNone(m.data(m.index(9, 0), view.Qt.ItemDataRole.UserRole + 1))

    def test_diff_keeps_identity_and_growth_is_one_data_changed(self):  # acceptance 3, negative 5
        views = [vm(row(1), row(2, text="a")), vm(row(1), row(2, text="a")), vm(row(1), row(2, text="a b"))]
        face = view.FaceView(port.FakeService(views=views), Clock())
        first, seen = face.rows.rows[0], signals(face)
        face.refresh()
        self.assertEqual(seen, [])
        face.refresh()
        self.assertEqual(seen, [("dataChanged", 1, 1)])
        self.assertIs(face.rows.rows[0], first)

    def test_insert_and_remove_without_reset(self):
        face = view.FaceView(port.FakeService(views=[vm(row(1), row(2)), vm(row(1), row(3), row(2)), vm(row(2))]), Clock())
        seen = signals(face)
        face.refresh()
        face.refresh()
        self.assertEqual(seen, [("rowsInserted", 1, 1), ("rowsRemoved", 0, 1)])
        self.assertEqual([r["entryId"] for r in face.rows.rows], ["2"])

    def test_cap_rollover_keeps_persistent_indexes(self):  # acceptance 3 past ROW_CAP (CDX F2)
        rows = [row(i) for i in range(view.ROW_CAP + 2)]
        face = view.FaceView(Script(*(lambda n=n: vm(*rows[:n]) for n in (500, 501, 502))), Clock())
        m, role = face.rows, view.Qt.ItemDataRole.UserRole + 1
        keep = {i: (QPersistentModelIndex(m.index(i, 0)), m.rows[i]) for i in (5, 250, 499)}
        seen = signals(face)
        for _ in range(2):
            face.refresh()
            for i, (idx, d) in keep.items():
                self.assertTrue(idx.isValid(), i)
                self.assertEqual(m.data(m.index(idx.row(), 0), role), str(i))
                self.assertIs(m.rows[idx.row()], d)
        last = view.ROW_CAP - 1
        self.assertEqual(seen, [("rowsRemoved", 0, 1), ("rowsInserted", 0, 0), ("rowsInserted", last, last),
                                ("rowsRemoved", 1, 1), ("dataChanged", 0, 0), ("rowsInserted", last, last)])
        self.assertEqual((m.rows[0]["entryId"], m.rows[1]["entryId"], len(m.rows)), (view.EARLIER_ID, "3", view.ROW_CAP))

    def test_apply_reaches_any_order(self):  # every old -> new pair over ordered subsets of abcd
        m = view.Rows()
        orders = [p for k in range(5) for p in itertools.permutations("abcd", k)]
        for old, new in itertools.product(orders, orders):
            m.apply([{"entryId": x} for x in old])
            m.apply([{"entryId": x, "v": 1} for x in new])
            self.assertEqual([r["entryId"] for r in m.rows], list(new), (old, new))

    def test_composer_send_goes_through_step_and_service(self):  # acceptance 4
        s = port.FakeService(views=(vm(),))
        face = view.FaceView(s, Clock())
        face.send()
        self.assertEqual(face.lastRefusal, "nothing_to_send")
        face.textEdited("selam")
        self.assertTrue(face.composer["canSend"])
        face.send()
        self.assertEqual([c.name for c in s.commands], ["send_text"])
        self.assertEqual(face.composer["text"], "")
        face.modeSet("sesli")
        face.modeSet("bogus")
        self.assertEqual(face.lastRefusal, "bad_mode")
        self.assertEqual(face.composer["mode"], "sesli")

    def test_service_refusal_or_raise_on_send_lands_in_last_refusal(self):  # acceptance 4, service clause
        class Failing(Script):
            def __init__(self, answer):
                super().__init__(lambda: vm())
                self.answer = answer

            def send(self, d):
                self.sent.append(d)
                if isinstance(self.answer, BaseException):
                    raise self.answer
                return self.answer

        class Custom(Exception):
            pass

        answers = ((port.Refusal("x"), "x"), (port.Refusal("kötü\u202e<b>"), "kötü\u202e<b>"),
                   (RuntimeError("x"), "service"), (ValueError(), "service"), (TypeError(), "service"),
                   (Custom(), "service"), (None, "service"), (vm(), "service"), ("x", "service"),
                   (port.Chip("a", "1", "file"), "service"), (port.Refusal(""), "service"),
                   (port.Refusal("  "), "service"), (port.Refusal(None), "service"), (port.Refusal(7), "service"))
        actions = (("send", lambda f: f.send(), "send_text"), ("talk", lambda f: f.talkToggle("button"), "talk_start"),
                   ("mode", lambda f: f.modeSet("sesli"), "set_mode"))
        for answer, reason in answers:
            refused = reason != "service"  # the service said no; anything else is a service not answering
            for label, act, command in actions:
                with self.subTest(answer=repr(answer), action=label):
                    s = Failing(answer)
                    face = view.FaceView(s, Clock())
                    face.textEdited("selam")
                    before, seen = face.composer, []
                    face.lastRefusalChanged.connect(lambda: seen.append(face.lastRefusal))
                    act(face)  # nothing escapes
                    self.assertEqual([d["name"] for d in s.sent], [command])
                    self.assertEqual((face.lastRefusal, seen), (reason, [reason]))
                    if refused:
                        self.assertEqual(face.composer, before)  # state not committed
                    self.assertEqual((face.composer["text"], face.composer["state"], face.composer["mode"]),
                                     ("selam", "typing", "yazili"))
                    self.assertEqual((face.link, face.composer["canSend"]),
                                     ("ok", True) if refused else ("unreachable", False))
                    self.assertIsNone(face._t0)
                    face.refresh()  # the next good view brings Send back
                    self.assertEqual((face.link, face.composer["canSend"]), ("ok", True))

    def test_late_or_unclocked_send_is_a_service_not_answering(self):  # CDX-FACEVIEW1FIX2 F1
        clock = Clock()

        def advance(dt):
            return lambda: setattr(clock, "t", clock.t + dt)

        def lose():
            clock.t = None

        def restore():
            clock.t = 0.0

        command = lambda d: port.validate(d, vm())  # noqa: E731
        cases = (("late command", None, advance(view.TIMEOUT_SECONDS + 1), command, "service"),
                 ("late refusal", None, advance(view.TIMEOUT_SECONDS + 0.5), lambda d: port.Refusal("x"), "service"),
                 ("clock lost during send", None, lose, command, "service"),
                 ("clock lost before send", lose, restore, command, "service"),
                 ("exactly the timeout", None, advance(view.TIMEOUT_SECONDS), command, ""))

        class Slow(Script):
            def __init__(self, during, answer):
                super().__init__(lambda: vm())
                self.during, self.answer = during, answer

            def send(self, d):
                self.sent.append(d)
                self.during()
                return self.answer(d)

        for label, before, during, answer, reason in cases:
            for action in ("send", "talk"):
                with self.subTest(case=label, action=action):
                    clock.t = 0.0
                    face = view.FaceView(Slow(during, answer), clock)
                    face.textEdited("selam")
                    if before:
                        before()
                    face.send() if action == "send" else face.talkToggle("button")
                    late = reason == "service"
                    self.assertEqual((face.lastRefusal, face.link), (reason, "unreachable" if late else "ok"))
                    if late:
                        self.assertEqual((face.composer["text"], face.composer["state"], face._t0), ("selam", "typing", None))
                    elif action == "send":
                        self.assertEqual(face.composer["text"], "")
                    else:
                        self.assertEqual(face._t0, view.TIMEOUT_SECONDS)
                    clock.t = 0.0
                    face.refresh()  # a later good answer restores ok
                    self.assertEqual((face.link, face.composer["canSend"]), ("ok", True) if late else ("ok", False))

    def test_row_signals_see_the_new_text(self):  # CDX-FACEVIEW1FIX2 F2
        face = view.FaceView(Script(lambda: vm(row(1, text="a")), lambda: vm(row(1, text="b"), row(2, text="c"))), Clock())
        m, got = face.rows, []
        m.dataChanged.connect(lambda top, bottom, *roles: got.append(face.copy_text(m.rows[top.row()]["entryId"])))
        m.rowsInserted.connect(lambda parent, first, last: got.append(face.copy_text(m.rows[first]["entryId"])))
        face.refresh()
        self.assertEqual(got, ["b", "c"])

    def test_malformed_records_are_not_counted(self):  # CDX-FACEVIEW1FIX2 F4
        bad = (None, "x", port.Row(7, "turn", "JARVIS", "x", "yedi", "t"), port.Row("e", "turn", "JARVIS", "x", None, "t"))
        rows = [row(i) for i in range(view.ROW_CAP + 2)]
        under = view.FaceView(Script(lambda: vm(*rows[:250], bad[0], bad[3], *rows[250:view.ROW_CAP - 1])), Clock())
        self.assertEqual([r["entryId"] for r in under.rows.rows], [str(i) for i in range(view.ROW_CAP - 1)])
        over = view.FaceView(Script(lambda: vm(*bad, *rows[:2], *bad, *rows[2:])), Clock())
        got = over.rows.rows
        self.assertEqual((len(got), got[0]["readMinutes"], got[0]["time"], got[1]["entryId"]),
                         (view.ROW_CAP, 3, "t0 – t2", "3"))

    def test_commands_follow_the_current_link(self):  # CDX F4: a stale ok view never lets a command out
        for views in ((lambda: vm(), lambda: None), (lambda: vm(link="unknown"),)):
            with self.subTest(n=len(views)):
                s = Script(*views)
                face = view.FaceView(s, Clock())
                face.refresh()
                face.modeSet("sesli")
                self.assertEqual((face.lastRefusal, s.sent, face.composer["mode"]), ("link_unreachable", [], "yazili"))

    def test_link_change_commits_composer_first(self):  # CDX F8
        face = view.FaceView(Script(lambda: vm(), lambda: None, lambda: vm()), Clock())
        face.textEdited("selam")
        got = []
        for name in ("composerChanged", "linkChanged"):
            getattr(face, name).connect(lambda name=name: got.append((name, face.link, face.composer["canSend"])))
        face.refresh()  # drop
        face.refresh()  # restore
        self.assertEqual(got, [("composerChanged", "unreachable", False), ("linkChanged", "unreachable", False),
                               ("composerChanged", "ok", True), ("linkChanged", "ok", True)])

    def test_odd_and_duplicate_ids(self):  # CDX F5-F7: ids are str-only, first of a repeat wins
        odd = (port.Row(["x"], "turn", "JARVIS", "x", "liste", "t"), port.Row(7, "turn", "JARVIS", "x", "yedi", "t"))
        face = view.FaceView(Script(lambda: vm(row(1, text="a"), *odd, row(2), row(1, text="b"))), Clock())
        self.assertEqual(([r["entryId"] for r in face.rows.rows], face.link), (["1", "2"], "ok"))
        self.assertEqual(face.copy_text("1"), "a")
        self.assertEqual(face.copy_text("7"), port.Refusal("unknown_entry"))

    def test_failing_service_keeps_rows_and_disables_send(self):  # acceptance 5, negative 1
        clock = Clock()

        def late():
            clock.t += view.TIMEOUT_SECONDS + 1
            return vm(row(9))

        def boom():
            raise RuntimeError("x")
        good = lambda: vm(row(1))  # noqa: E731
        for bad in (boom, late, lambda: None, lambda: port.Refusal("no"), lambda: port.Command("talk_start"),
                    lambda: vm(row(1)).rows):
            with self.subTest(bad=bad):
                face = view.FaceView(Script(good, bad, good), clock)
                face.textEdited("selam")
                face.refresh()
                self.assertEqual((face.link, [r["entryId"] for r in face.rows.rows]), ("unreachable", ["1"]))
                self.assertFalse(face.composer["canSend"])
                face.send()
                self.assertEqual(face.lastRefusal, "link_unreachable")
                face.refresh()
                self.assertEqual(face.link, "ok")
                self.assertTrue(face.composer["canSend"])

    def test_wrong_record_inside_rows_is_dropped(self):  # negative 1
        face = view.FaceView(Script(lambda: vm(row(1), "x", None, port.Chip("a", "1", "file"))), Clock())
        self.assertEqual([r["entryId"] for r in face.rows.rows], ["1"])

    def test_read_minutes(self):  # acceptance 6
        words = lambda n: " ".join(["k"] * n)  # noqa: E731
        face = view.FaceView(Script(lambda: vm(row(1, text=words(120)), row(2, text=words(121)),
                                              row(3, text=words(401)), row(4, "Salih", words(500)))), Clock())
        self.assertEqual([r["readMinutes"] for r in face.rows.rows], [0, 1, 3, 0])

    def test_copy_text_and_opaque_ids(self):  # acceptance 7, negative 4
        each(self, HOSTILE_TEXT, lambda i: self._copy(i))
        face = view.FaceView(Script(lambda: vm(row(1, text="# a"))), Clock())
        self.assertEqual(face.copyText("missing"), "")
        self.assertEqual(face.copy_text("missing"), port.Refusal("unknown_entry"))
        self.assertEqual(face.copy_text(None), port.Refusal("bad_entry"))

    def _copy(self, entry_id):
        face = view.FaceView(Script(lambda: vm(port.Row(entry_id, "turn", "JARVIS", "x", "metin", "t"))), Clock())
        if entry_id == view.EARLIER_ID:
            return
        self.assertEqual(face.copy_text(entry_id), "metin")

    def test_fold_and_size_bound(self):  # acceptance 8, negative 3
        rows = [row(i) for i in range(10_000)] + [row("big", text="ş " * 500_000)]
        start = time.perf_counter()  # cost measurement only; FaceView itself runs on the injected clock
        face = view.FaceView(Script(lambda: vm(*rows)), Clock())
        self.assertLess(time.perf_counter() - start, 30)
        got = face.rows.rows
        self.assertEqual(len(got), view.ROW_CAP)
        self.assertEqual((got[0]["kind"], got[0]["readMinutes"], got[0]["time"]), ("earlier", 9_502, "t0 – t9501"))
        self.assertEqual(face.copy_text(view.EARLIER_ID), port.Refusal("not_text"))

    def test_tokens_fixed(self):  # acceptance 9
        face = view.FaceView(Script(lambda: vm()), Clock())
        self.assertEqual(face.tokens, tokens.as_qml_dict())
        face.tokens.clear()  # a caller's copy only
        self.assertEqual(face.tokens, tokens.as_qml_dict())
        self.assertEqual((face.talkAvailable, face.attachAvailable, face.levels), (False, False, []))

    def test_hostile_text_is_data_and_links_are_http_only(self):  # negative 2
        text = "<b>x</b> [j](javascript:alert(1)) [h](https://ok.example) \u202eabc​"
        face = view.FaceView(Script(lambda: vm(row(1, text=text), row(2, "Salih", text))), Clock())
        rows = face.rows.rows
        self.assertEqual([r["who"] for r in rows], ["jarvis", "salih"])  # two rows, in order, before the zip
        for r, hrefs in zip(rows, ({"", "https://ok.example"}, {""})):  # per speaker, never pooled
            spans = [s for b in r["blocks"] for s in b["spans"]]
            self.assertEqual({s["href"] for s in spans}, hrefs, r["who"])
            joined = "".join(s["s"] for s in spans)
            self.assertIn("<b>x</b>", joined, r["who"])
            self.assertIn("\u202eabc​", joined, r["who"])  # RLO and zero-width stay plain text
        got = []
        face.linkRequested.connect(got.append)
        face.linkActivated("javascript:alert(1)")
        self.assertEqual(face.lastRefusal, "bad_link")
        face.linkActivated("https://ok.example")
        self.assertEqual(got, ["https://ok.example"])

    def test_slots_never_raise_on_hostile_input(self):  # negative 1
        face = view.FaceView(Script(lambda: vm()), Clock())
        each(self, HOSTILE_TEXT, lambda t: (face.textEdited(t), face.modeSet(t), face.talkToggle(t),
                                            face.linkActivated(t), face.copyText(t)))
        face.talkCancel()
        face.undoCorrections()


def ringed(ring, link="ok"):
    return port.ViewModel(rows=(), ring=ring, focus_label="", mode="yazili", window="normal", link=link)


def boom(reason):
    def raise_():
        raise RuntimeError(reason)  # like net_client.ServiceUnavailable: the reason is args[0]
    return raise_


class StatusService:
    """view() answers from a settable callable; send() answers a fixed value."""

    def __init__(self, answer, sent=None):
        self.answer, self.sent = answer, sent

    def view(self):
        return self.answer()

    def send(self, _d):
        return self.sent


class Junk(str):
    def __str__(self):
        raise RuntimeError("junk")

    def __eq__(self, other):
        raise RuntimeError("junk")

    __hash__ = str.__hash__


class FaceStatusTest(unittest.TestCase):  # FACEVIEWSTATUS1
    ROWS = (  # (mode, address, view answer, word): every status_word row through FaceView
        ("sample", "", lambda: ringed("idle"), "Örnek veri"),
        ("unpaired", "", lambda: ringed("idle"), "Eşleştirilmedi"),
        ("remote", "10.0.0.2", boom("wire_version"), "Sürüm uyuşmuyor"),
        ("local", "127.0.0.1", boom("unreachable"), "Servis çalışmıyor"),
        ("remote", "10.0.0.2", boom("unreachable"), "Predator'a ulaşılamıyor"),
        ("remote", "10.0.0.2", lambda: ringed("idle", link="bogus"), "Bağlanıyor"),
        ("remote", "10.0.0.2", lambda: ringed("needs_you"), "Senden bekliyor"),
        ("remote", "10.0.0.2", lambda: ringed("thinking"), "Düşünüyor"),
        ("remote", "10.0.0.2", lambda: ringed("understanding"), "Düşünüyor"),
        ("remote", "10.0.0.2", lambda: ringed("listening"), "Dinliyor"),
        ("remote", "10.0.0.2", lambda: ringed("speaking"), "Konuşuyor"),
        ("local", "127.0.0.1", lambda: ringed("idle"), "Hazır"),
        ("remote", "10.0.0.2", lambda: ringed("weird"), "Bilinmiyor"),
    )

    def test_table_walk_every_row_reachable(self):  # acceptance 1, negative 1
        shown = set()
        for mode, address, answer, word in self.ROWS:
            with self.subTest(word=word, mode=mode):
                face = view.FaceView(StatusService(answer), Clock())
                face.setConnection(mode, address)
                ring = face._vm.ring if face._vm is not None else ""
                reason = "wire_version" if word == "Sürüm uyuşmuyor" else ""
                self.assertEqual(face.status, status_word.word(mode, face.link, ring, address, reason))
                self.assertEqual(face.status["word"], word)
                self.assertEqual(set(face.status), {"word", "tone"})
                shown.add(word)
        self.assertEqual(shown, set(status_word.WORDS))

    def test_wire_version_from_a_send_refusal_and_cleared_by_another_failure(self):  # acceptance 1
        s = StatusService(lambda: ringed("idle"), sent=port.Refusal("wire_version"))
        face = view.FaceView(s, Clock())
        face.setConnection("remote", "10.0.0.2")
        self.assertEqual(face.status["word"], "Hazır")
        face.textEdited("selam")
        face.send()
        self.assertEqual(face.status, {"word": "Sürüm uyuşmuyor", "tone": "down"})
        s.answer = boom("unreachable")
        face.refresh()
        self.assertEqual(face.status["word"], "Predator'a ulaşılamıyor")

    def test_junk_connection_falls_through_and_raises_nothing(self):  # negative 2
        face = view.FaceView(StatusService(lambda: ringed("weird")), Clock())

        def check(junk):
            face.setConnection(junk, junk)
            self.assertEqual(face.status, {"word": "Bilinmiyor", "tone": "busy"})
        each(self, (None, "x" * 1_000_000, 42, 1.5, Junk("sample")), check)

    def test_unchanged_refreshes_emit_nothing_and_changes_emit_once(self):  # acceptance 3, negative 3
        s = StatusService(lambda: ringed("idle"))
        face = view.FaceView(s, Clock())
        face.setConnection("remote", "10.0.0.2")
        seen = []
        face.statusChanged.connect(lambda: seen.append("status"))
        face.linkChanged.connect(lambda: seen.append("link"))
        for _ in range(100):
            face.refresh()
        face.setConnection("remote", "10.0.0.3")  # same word and tone: still no signal
        self.assertEqual(seen, [])
        s.answer = lambda: ringed("thinking")
        face.refresh()
        face.refresh()
        self.assertEqual(seen, ["status"])


class FallbackFace(QObject):
    """A face without status: Header must show its old computed word."""

    def __init__(self):
        super().__init__()
        self._tokens = dict(view.FaceView(port.FakeService(views=(vm(),)), Clock()).tokens)

    tokens = Property("QVariantMap", lambda self: self._tokens, constant=True)
    link = Property(str, lambda self: "unreachable", constant=True)


class HeaderStatusTest(unittest.TestCase):  # negative 4
    def shown(self, face):
        from PySide6.QtQuick import QQuickView
        v, warnings = QQuickView(), []
        v.engine().warnings.connect(lambda found: warnings.extend(w.toString() for w in found))
        v.rootContext().setContextProperty("face", face)
        v.setSource(QUrl.fromLocalFile(str(Path(view.__file__).parent / "qml" / "Header.qml")))
        APP.processEvents()
        self.assertEqual(v.status(), QQuickView.Status.Ready, warnings)
        word = v.rootObject().findChild(QObject, "statusWord").property("text")
        self.assertEqual(warnings, [])
        v.close()
        v.deleteLater()
        return word

    def test_header_shows_face_status_word(self):
        face = view.FaceView(port.FakeService(views=(vm(),)), Clock())
        face.setConnection("sample", "")
        self.assertEqual(self.shown(face), face.status["word"])
        self.assertEqual(self.shown(face), "Örnek veri")

    def test_header_falls_back_to_old_word_without_status(self):
        self.assertEqual(self.shown(FallbackFace()), "Predator'a ulaşılamıyor")


class QmlSmokeTest(unittest.TestCase):  # negative 7
    def test_reading_view_and_composer_load_without_warnings(self):
        from PySide6.QtQuick import QQuickView
        face = view.FaceView(port.FakeService(views=(vm(row(1, "Salih", "selam"), row(2, text="# B\n\n| a |\n|---|\n| 1 |")),)),
                             Clock())
        for name in ("ReadingView.qml", "Composer.qml"):
            with self.subTest(name=name):
                qml = next(Path(view.__file__).parent.rglob(name))
                v, warnings = QQuickView(), []
                v.engine().warnings.connect(lambda found, n=name: warnings.extend(f"{n}: {w.toString()}" for w in found))
                v.rootContext().setContextProperty("face", face)
                v.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
                v.resize(900, 700)
                v.setSource(QUrl.fromLocalFile(str(qml)))
                APP.processEvents()
                self.assertEqual(v.status(), QQuickView.Status.Ready, warnings)
                self.assertEqual(warnings, [], "\n" + "\n".join(warnings))  # FACEWARN1: uncut, one per line, with the view it came from
                v.close()
                v.deleteLater()

    def shown(self, name, face, warnings, **props):
        from PySide6.QtQuick import QQuickView
        v = QQuickView()
        v.engine().warnings.connect(lambda found: warnings.extend(f"{name}: {w.toString()}" for w in found))
        v.rootContext().setContextProperty("face", face)
        v.face = face   # QML does not own it: without this a collection can take it while the window is open
        v.setInitialProperties(props)
        v.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        v.resize(900, 700)
        v.setSource(QUrl.fromLocalFile(str(Path(view.__file__).parent / "qml" / name)))
        APP.processEvents()
        self.assertEqual(v.status(), QQuickView.Status.Ready, warnings)
        return v

    def test_neg_composer_loads_quietly_after_another_view_was_closed(self):  # FACEWARN1
        warnings = []
        old_face = view.FaceView(port.FakeService(views=(vm(row(1, "Salih", "selam")),)), Clock())
        old = self.shown("ReadingView.qml", old_face, warnings)
        old.close()
        old.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertFalse(shiboken6.isValid(old))
        shiboken6.delete(old_face)
        v = self.shown("Composer.qml", view.FaceView(port.FakeService(views=(vm(),)), Clock()), warnings)
        self.assertEqual(warnings, [], "\n" + "\n".join(warnings))
        v.close()
        v.deleteLater()

    def test_neg_another_windows_frame_inside_a_level_read_is_no_height_loop(self):  # E2WIRE1RLFIXRBFIX F1
        for at in (1, 2):   # Composer.qml reads face.levels twice: TalkButton once, Waveform once for all its bars
            with self.subTest(read=at):
                warnings, reads = [], []

                class Levels(list):
                    def __iter__(self):   # the getter copies the list; a collection there can run a window's queued frame
                        reads.append(1)
                        if len(reads) == at:
                            APP.processEvents()
                        return super().__iter__()
                other = self.shown("Composer.qml", view.FaceView(port.FakeService(views=(vm(),)), Clock()), warnings)
                other.show()   # its first frame stays queued until events run
                face = view.FaceView(port.FakeService(views=(vm(),)), Clock())
                face._levels = Levels()
                v = self.shown("Composer.qml", face, warnings)
                self.assertGreaterEqual(len(reads), at)   # the frame did run inside a read
                self.assertEqual(warnings, [], "\n" + "\n".join(warnings))
                for shown in (v, other):
                    shown.close()
                    shown.deleteLater()

    def test_neg_a_still_waveform_reads_no_levels(self):  # E2WIRE1RLFIXRBFIX F1: its bars have one fixed height
        reads, warnings = [], []

        class Levels(list):
            def __iter__(self):
                reads.append(1)
                return super().__iter__()
        for medium, expected in ((0, 1), (180, 2)):   # TalkButton reads once in both; Waveform only when it moves
            with self.subTest(motion_medium=medium):
                face = view.FaceView(port.FakeService(views=(vm(),)), Clock())
                face._tokens["motion_medium"], face._levels = medium, Levels()
                reads.clear()
                v = self.shown("Composer.qml", face, warnings)
                self.assertEqual((len(reads), warnings), (expected, []))
                v.close()
                v.deleteLater()   # really gone before its face is: else its bindings read null in the next round
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_neg_composer_outlives_its_face(self):  # FACEWARN1: no binding of Composer.qml reads a missing face
        for variant in ("full", "mini"):
            for gone in ("null", "deleted"):
                with self.subTest(variant=variant, gone=gone):
                    warnings = []
                    face = view.FaceView(port.FakeService(views=(vm(),)), Clock())
                    v = self.shown("Composer.qml", face, warnings, variant=variant)
                    root = v.rootObject()
                    face.textEdited("taslak")
                    APP.processEvents()
                    self.assertTrue(root.property("canSend"))
                    hit = root.property("hit")
                    if gone == "null":
                        v.rootContext().setContextProperty("face", None)
                    else:
                        shiboken6.delete(face)
                    APP.processEvents()
                    own = [w for w in warnings if "/Composer.qml:" in w]  # its child files read face themselves
                    self.assertEqual(own, [], "\n" + "\n".join(own))
                    self.assertFalse(root.property("canSend"))
                    self.assertEqual((root.property("given"), root.property("hit")), ("taslak", hit))
                    v.close()
                    v.deleteLater()


T0 = 1_800_000_000.0
BOARD = {"lanes_running": 1, "lanes_max": 3, "updated": T0, "lanes": [{"id": "lane", "doing": "İş", "since": T0}]}
DOC = {"v": 1, "title": "Kalanlar", "updated": T0,
       "rows": [{"part": "Yüz", "work": "Bölme", "status": "açık", "tone": "normal"}]}
TOPICS = {"group": "Konular", "topics": [{"id": "t1", "title": "Başlık", "last_at": T0, "summary": "Özet",
                                          "current": True, "needs_you": False}]}
PANE_SIGNALS = ("paneChanged", "boardChanged", "remainingChanged", "topicsChanged")


def pane_vm(board=BOARD, remaining=DOC, topics=TOPICS):
    return port.ViewModel(rows=(row(1),), ring="idle", focus_label="", mode="yazili", window="normal", link="ok",
                          board=board, remaining=remaining, topics=topics)


def raw_vm(**panes):
    """A ViewModel whose pane slots hold values port never normalized."""
    v = pane_vm()
    for name, value in panes.items():
        object.__setattr__(v, name, value)
    return v


def counts(face):
    seen = dict.fromkeys(PANE_SIGNALS, 0)
    for name in PANE_SIGNALS:
        getattr(face, name).connect(lambda n=name: seen.__setitem__(n, seen[n] + 1))
    return seen


class Calls:
    """A service that counts view() calls; raise_after turns it unreachable."""

    def __init__(self, answer, raise_after=None):
        self.answer, self.raise_after, self.calls = answer, raise_after, 0

    def view(self):
        self.calls += 1
        if self.raise_after is not None and self.calls > self.raise_after:
            raise OSError("down")
        return self.answer


class FacePaneTest(unittest.TestCase):  # FACEVIEWPANE1: contract 11-14
    def setUp(self):
        self.clock = Clock()
        self.clock.t = T0 + 120

    def test_values_come_from_the_helpers(self):  # acceptance 1
        face = view.FaceView(port.FakeService(views=(pane_vm(),)), self.clock)
        now = self.clock.t
        self.assertEqual(face.pane, {"tab": "kalanlar"})
        self.assertEqual(face.board, view.board_view.to_face(BOARD, now))
        self.assertEqual(face.remaining, view.remaining.to_view(DOC, now))
        self.assertEqual(face.topics, view.topics_view.to_face(TOPICS, now))
        self.assertTrue(face.board and face.remaining and face.topics)
        self.assertFalse(face.recapAvailable)
        self.assertFalse(face.topicSwitchAvailable)
        self.assertEqual(face._timer.interval(), 30_000)
        self.assertIs(face._timer.parent(), face)

    def test_pane_tab_is_local_and_flag_off_slots_count_only(self):  # acceptance 2, negative 4
        service = Calls(pane_vm())
        face = view.FaceView(service, self.clock)
        seen, calls = counts(face), service.calls
        face.paneTab("konveyor")
        face.paneTab("konveyor")
        self.assertEqual(face.pane, {"tab": "konveyor"})
        self.assertEqual(seen["paneChanged"], 1)
        each(self, HOSTILE_TEXT + (None, 1, 1.5, "Kalanlar", " kalanlar", ""), face.paneTab)
        self.assertEqual(face.pane, {"tab": "konveyor"})
        face.paneTab("kalanlar")
        self.assertEqual((face.pane, seen["paneChanged"]), ({"tab": "kalanlar"}, 2))
        face.topicOpen("t1")
        face.recap()
        face.recap()
        self.assertEqual(face.unavailable, {"topicOpen": 1, "recap": 2})
        self.assertIsNone(face.last_refusal)
        self.assertEqual(service.calls, calls)  # nothing reached the service

    def test_same_vm_fixed_clock_emits_nothing(self):  # acceptance 3, negative 2
        face = view.FaceView(port.FakeService(views=(pane_vm(),)), self.clock)
        seen = counts(face)
        for _ in range(100):
            face.refresh()
            face._update_panes()
        self.assertEqual(seen, dict.fromkeys(PANE_SIGNALS, 0))

    def test_clock_tick_ages_labels_once_without_the_service(self):  # acceptance 3, negative 3
        service = Calls(pane_vm())
        face = view.FaceView(service, self.clock)
        seen, board, topics, calls = counts(face), face.board, face.topics, service.calls
        self.clock.t += 61
        face._timer.timeout.emit()
        self.assertNotEqual(face.board, board)
        self.assertNotEqual(face.topics, topics)
        self.assertEqual((seen["boardChanged"], seen["topicsChanged"]), (1, 1))
        self.assertEqual(service.calls, calls)
        face._timer.timeout.emit()
        self.assertEqual((seen["boardChanged"], seen["topicsChanged"]), (1, 1))

    def test_unreachable_keeps_last_good_values_ageing(self):  # acceptance 4
        face = view.FaceView(Calls(pane_vm(), raise_after=1), self.clock)
        face.refresh()
        self.assertEqual(face.link, "unreachable")
        self.assertEqual(face.board, view.board_view.to_face(BOARD, self.clock.t))
        self.clock.t += 3600
        face._timer.timeout.emit()
        now = self.clock.t
        self.assertEqual(face.board, view.board_view.to_face(BOARD, now))
        self.assertEqual(face.remaining, view.remaining.to_view(DOC, now))
        self.assertEqual(face.topics, view.topics_view.to_face(TOPICS, now))

    def test_no_vm_content_raises_into_qt(self):  # negative 1
        bad = (None, {}, [[]], [], "x" * 4096, -1, 1.5, float("nan"), object(), {"lanes": [None]},
               {"rows": "x", "v": 1}, {"topics": [{}], "group": 3}) + HOSTILE_TEXT
        hollow = object.__new__(port.ViewModel)  # every slot missing

        def check(value):
            face = view.FaceView(port.FakeService(views=(pane_vm(),), board=value, remaining=value, topics=value),
                                 self.clock)
            face.refresh()
            for v in (raw_vm(board=value, remaining=value, topics=value), hollow, value):
                face2 = view.FaceView(Script(lambda v=v: v), self.clock)
                face2._timer.timeout.emit()
                for f in (face, face2):
                    for name in ("board", "remaining", "topics", "pane"):
                        self.assertIs(type(getattr(f, name)), dict)

        each(self, bad, check)
        broken = view.FaceView(port.FakeService(views=(pane_vm(),)), lambda: 1 / 0)
        broken._timer.timeout.emit()
        self.assertEqual(broken.pane, {"tab": "kalanlar"})

    def test_delete_stops_the_timer(self):  # negative 5
        from PySide6.QtTest import QTest
        import shiboken6
        ticks = []
        face = view.FaceView(port.FakeService(views=(pane_vm(),)), lambda: ticks.append(1) or T0)
        timer = face._timer
        timer.setInterval(1)
        start = len(ticks)
        QTest.qWait(30)
        self.assertGreater(len(ticks), start)  # control: the timer does fire
        shiboken6.delete(face)
        self.assertFalse(shiboken6.isValid(timer))
        before = len(ticks)
        QTest.qWait(30)
        self.assertEqual(len(ticks), before)

    def test_static_no_file_read(self):  # acceptance 5, negative 6
        for banned in ("remaining.read", "load_doc", "open(", "socket", "subprocess", "QTimer.singleShot"):
            self.assertNotIn(banned, SOURCE, banned)
        froms = [ln.split()[1] for ln in SOURCE.splitlines() if ln.startswith("from ")]
        self.assertEqual(froms, ["PySide6.QtCore", "PySide6.QtQml", "jarvis.face"])


def card(cid, text="metin", pending=True):
    return port.Row(entry_id="c" + cid, kind="approval_card", who="JARVIS", label="Masaüstü", text=text, time="t",
                    card_id=cid, buttons=port.BUTTONS if pending else ())


def cvm(*rows):
    return port.ViewModel(rows=tuple(rows), ring="idle", focus_label="", mode="yazili", window="normal",
                          open_cards=frozenset(r.card_id for r in rows if r.buttons), link="ok")


PLAN, SECURITY = card("plan-1", "plan: iki lane"), card("sec-1", "güvenlik: izin listesi")
MODES = ("local", "remote", "unpaired", "sample")


class FaceCardTest(unittest.TestCase):
    """FACEVIEWCARD1: face.cards (contract item 21), cardTap and cardBasis."""

    def make(self, *rows, mode="local", service=None, clock=None):
        s = service if service is not None else port.FakeService(views=(cvm(*rows),))
        face = view.FaceView(s, clock or Clock())
        face.setConnection(mode, "")
        return face, s

    def test_cards_are_to_face_per_card_local_only(self):  # acceptance 1
        for mode in MODES + (None, 5):
            face, _ = self.make(row(1), PLAN, SECURITY, card("done", pending=False), mode=mode)
            want = {c.card_id: view.card_view.to_face(c, mode == "local", 0.0)
                    for c in (PLAN, SECURITY, card("done", pending=False))}
            self.assertEqual(face.cards, want, mode)
            self.assertEqual(face.cards["plan-1"]["canDecide"], mode == "local")
            self.assertFalse(face.cards["done"]["canDecide"])

    def test_cap_keeps_the_newest_fifty(self):  # acceptance 1
        face, _ = self.make(*(card(str(i), f"t{i}") for i in range(60)), card("5", "newest copy"))
        self.assertEqual(set(face.cards), {str(i) for i in range(11, 60)} | {"5"})
        self.assertEqual(len(face.cards), view.CARD_CAP)
        self.assertEqual(face.cards["5"]["body"], "newest copy")  # a repeated id keeps its newest record

    def test_recomputed_on_view_mode_and_timer_signal_only_on_change(self):  # acceptance 2, negative 4
        clock = Clock()
        face, _ = self.make(mode="remote", clock=clock,
                            service=port.FakeService(views=[cvm(PLAN), cvm(PLAN), cvm(PLAN, SECURITY)]))
        fired = []
        face.cardsChanged.connect(lambda: fired.append(1))
        face.setConnection("local", "")
        self.assertEqual((len(fired), face.cards["plan-1"]["canDecide"]), (1, True))
        face.refresh()
        self.assertEqual(len(fired), 1)  # same cards
        face.refresh()
        self.assertEqual((len(fired), set(face.cards)), (2, {"plan-1", "sec-1"}))
        for i in range(100):
            clock.t = float(i)
            face.refresh()
            face._update_panes()  # the 30 s timer's slot
            face.setConnection("local", "")
        self.assertEqual(len(fired), 2)

    def test_local_taps_submit_once_other_modes_never(self):  # negative 1, acceptance 3 and 5
        for mode in MODES:
            face, s = self.make(row(1), PLAN, SECURITY, mode=mode)
            face.cardTap("plan-1", "approve")
            face.cardTap("sec-1", "reject")
            got = [(c.name, c.card_id, c.choice) for c in s.commands]
            want = [("card_tap", "plan-1", "approve"), ("card_tap", "sec-1", "reject")] if mode == "local" else []
            self.assertEqual(got, want, mode)
            self.assertEqual(face.lastRefusal, "" if mode == "local" else "not_local")

    def test_neg_a_window_of_another_address_never_decides(self):  # AC2WIRE2 point 5
        class Text(str):
            pass
        for mode, address in (("remote", "nitro"), ("remote", "100.64.0.1"), ("remote", "127.0.0.2"), ("remote", "::1"),
                              ("remote", "localhost"), ("remote", "127.0.0.1 "), ("remote", ""), ("remote", None),
                              ("remote", Text("127.0.0.1")), ("unpaired", "127.0.0.1"), ("sample", "127.0.0.1"),
                              (Text("remote"), "127.0.0.1")):
            with self.subTest(mode=mode, address=address):
                face, s = self.make(PLAN)
                face._mode, face._address = mode, address  # past setConnection's own cleaning
                self.assertFalse(face._own_window())
                face.cardTap("plan-1", "approve")
                self.assertEqual((s.commands, face.lastRefusal), ([], "not_local"))

    def test_the_window_linked_to_this_pcs_own_service_decides(self):  # AC2WIRE2 point 5: the shipped window
        face, s = self.make(PLAN, mode="unpaired")
        self.assertFalse(face.cards["plan-1"]["canDecide"])
        face.setConnection("remote", "127.0.0.1")
        self.assertTrue(face.cards["plan-1"]["canDecide"])
        face.cardTap("plan-1", "approve")
        self.assertEqual([(c.name, c.card_id, c.choice) for c in s.commands], [("card_tap", "plan-1", "approve")])

    def test_mode_is_read_again_at_tap_time(self):  # acceptance 5
        face, s = self.make(PLAN)
        self.assertTrue(face.cards["plan-1"]["canDecide"])
        face._mode = "remote"  # face.cards not recomputed: it still says canDecide
        face.cardTap("plan-1", "approve")
        self.assertEqual((s.commands, face.lastRefusal), ([], "not_local"))

    def test_hostile_taps_submit_nothing(self):  # negative 2
        face, s = self.make(PLAN)
        big = "x" * 1_000_000
        bad_ids = ("unknown", None, 5, b"plan-1", big, "") + HOSTILE_TEXT
        each(self, bad_ids, lambda cid: self.assertEqual(face.cardTap(cid, "approve").reason, "unknown_card"))
        each(self, ("Approve", "", None, big, "approve ", 1) + HOSTILE_TEXT,
             lambda ch: self.assertEqual(face.cardTap("plan-1", ch).reason, "bad_choice"))
        self.assertEqual((s.commands, s.refused), ([], []))
        self.assertLess(len(face.lastRefusal), 20)  # never echoes the input

    def test_card_expiring_between_ticks_is_refused_locally(self):  # negative 3
        clock, real, seen = Clock(), view.card_view.to_face, []

        def expiring(c, local, now=None, tz=180):  # card_view has no expiry on main (K3): a stand-in that has one
            seen.append(now)
            rec = real(c, local, now, tz)
            if rec is not None and now >= 100.0:
                rec["canDecide"] = False
            return rec

        with patch.object(view.card_view, "to_face", expiring):
            face, s = self.make(PLAN, clock=clock)
            self.assertTrue(face.cards["plan-1"]["canDecide"])
            clock.t = 130.0
            face._update_panes()
            self.assertEqual(seen[-1], 130.0)
            self.assertFalse(face.cards["plan-1"]["canDecide"])
            face.cardTap("plan-1", "approve")
        self.assertEqual((s.commands, s.refused, face.lastRefusal), ([], [], "card_locked"))

    def test_service_raising_or_refusing(self):  # negative 5
        class Raising(port.FakeService):
            def send(self, d):
                raise RuntimeError("down")

        class Refusing(port.FakeService):
            def send(self, d):
                return port.Refusal("card already decided")

        for cls, reason in ((Refusing, "card already decided"), (Raising, "service")):
            face, _ = self.make(PLAN, service=cls(views=(cvm(PLAN),)))
            before = face.cards
            self.assertEqual(face.cardTap("plan-1", "approve").reason, reason)
            self.assertEqual((face.lastRefusal, face.cards), (reason, before))
        self.assertEqual(face.cardTap("plan-1", "approve").reason, "link_unreachable")  # after the raise

    def test_same_card_is_not_submitted_twice_in_flight(self):  # acceptance 3
        inner = []

        class Reentrant(port.FakeService):
            def send(self, d):
                inner.append(face.cardTap(d.get("card_id"), "approve").reason)
                return super().send(d)

        face, s = self.make(PLAN, service=Reentrant(views=(cvm(PLAN),)))
        face.cardTap("plan-1", "approve")
        self.assertEqual((len(s.commands), inner), (1, ["card_busy"]))
        face.cardTap("plan-1", "reject")  # the guard clears once the first submit returns
        self.assertEqual(len(s.commands), 2)

    def test_card_basis_is_counted_only(self):  # acceptance 4
        face, s = self.make(PLAN)
        face.cardBasis("plan-1")
        face.cardBasis("nope")
        self.assertEqual((face.card_basis_calls, s.commands, face.lastRefusal), (2, [], ""))

    def test_static_only_face_imports(self):  # negative 6
        froms = [ln for ln in SOURCE.splitlines() if ln.startswith("from jarvis")]
        self.assertEqual(froms, ["from jarvis.face import (board_view, card_view, composer, md_blocks, notice_view,"
                                 " port, pair_form, pair_show,"])  # FACEVIEWPAIR1B: names pinned by test_face_shell
        self.assertNotIn("talk_" + "card", SOURCE)


class FaceTopicTest(unittest.TestCase):
    """FACEVIEWTOPIC1: topicSwitchAvailable / recapAvailable from the view model, topicOpen and recap."""

    def setUp(self):
        self.clock = Clock()
        self.clock.t = T0 + 120
        self.on = raw_vm(topic_switch=True, recap=True)

    def make(self, *views, service=None):
        s = service if service is not None else port.FakeService(views=views or (self.on,))
        return view.FaceView(s, self.clock), s

    def flags(self, face):
        return face.topicSwitchAvailable, face.recapAvailable

    def test_flags_follow_the_view_model_signal_on_change_only(self):  # acceptance 1, negative 4
        face, _ = self.make(raw_vm(), raw_vm(topic_switch=True), self.on, raw_vm(topic_switch=1, recap=True))
        fired = []
        face.flagsChanged.connect(lambda: fired.append(1))
        self.assertEqual(self.flags(face), (False, False))
        face.refresh()
        self.assertEqual((self.flags(face), len(fired)), ((True, False), 1))
        face.refresh()
        self.assertEqual((self.flags(face), len(fired)), ((True, True), 2))
        face.refresh()  # an int 1 is not True
        self.assertEqual((self.flags(face), len(fired)), ((False, True), 3))
        for _ in range(100):
            face.refresh()
            face._update_panes()
        self.assertEqual(len(fired), 3)

    def test_known_topic_and_recap_submit(self):  # acceptance 2
        face, s = self.make()
        self.assertIsNone(face.topicOpen("t1"))
        self.assertIsNone(face.recap())
        self.assertEqual([(c.name, c.topic_id) for c in s.commands[:1]], [("topic_open", "t1")])
        self.assertEqual([c.name for c in s.commands], ["topic_open", "recap"])
        self.assertEqual((face.lastRefusal, face.unavailable), ("", {"topicOpen": 0, "recap": 0}))

    def test_flags_off_submit_nothing(self):  # acceptance 2, negative 1
        inputs = ("t1", None, "", "x" * 1_000_000) + HOSTILE_TEXT
        for vm in (raw_vm(), raw_vm(topic_switch=1, recap="yes")):
            face, s = self.make(vm)
            for x in inputs:
                face.topicOpen(x)
                face.recap()
            self.assertEqual((s.commands, s.refused, face.lastRefusal), ([], [], ""))
            self.assertEqual(face.unavailable, {"topicOpen": len(inputs), "recap": len(inputs)})

    def test_unknown_ids_submit_nothing(self):  # acceptance 2, negative 2
        face, s = self.make()
        bad = ("t2", None, "x" * 1_000_000, "", 5, b"t1", " t1") + HOSTILE_TEXT
        each(self, bad, lambda t: self.assertEqual(face.topicOpen(t).reason, "unknown_topic"))
        self.assertEqual((s.commands, s.refused), ([], []))
        self.assertLess(len(face.lastRefusal), 20)  # never echoes the input

    def test_double_click_submits_once(self):  # acceptance 2, negative 3
        inner = []

        class Reentrant(port.FakeService):
            def send(self, d):
                inner.append((face.topicOpen("t1") if d["name"] == "topic_open" else face.recap()).reason)
                return super().send(d)

        face, s = self.make(service=Reentrant(views=(self.on,)))
        face.topicOpen("t1")
        face.recap()
        self.assertEqual(([c.name for c in s.commands], inner), (["topic_open", "recap"], ["topic_busy", "recap_busy"]))
        face.topicOpen("t1")  # the guard clears once the first submit returns
        self.assertEqual(len(s.commands), 3)

    def test_flag_turning_off_in_flight(self):  # acceptance 3
        sent, inner = [], []

        class Flip(port.FakeService):
            def send(self, d):
                sent.append(d["name"])
                face.refresh()  # the next view model turns both flags off
                inner.extend((face.topicOpen("t1"), face.recap()))
                return port.Refusal("topic gone")

        face, _ = self.make(service=Flip(views=[self.on, raw_vm()]))
        self.assertEqual(face.topicOpen("t1").reason, "topic gone")  # the answer is still handled
        self.assertEqual((sent, inner, face.lastRefusal), (["topic_open"], [None, None], "topic gone"))
        self.assertEqual((self.flags(face), face.unavailable), ((False, False), {"topicOpen": 1, "recap": 1}))

    def test_topics_copy_cannot_widen_the_allow_list(self):  # FACEVIEWTOPIC1FIX F3
        face, s = self.make()
        before = face.topics
        t = face.topics
        t["items"].append({"topicId": "forged"})
        t["items"][0]["topicId"] = "forged2"  # t1 is items[0]
        t["items"][0].clear()
        self.assertEqual(face.topics, before)
        for forged in ("forged", "forged2"):
            self.assertEqual(face.topicOpen(forged).reason, "unknown_topic")
        self.assertIsNone(face.topicOpen("t1"))
        self.assertEqual([(c.name, c.topic_id) for c in s.commands], [("topic_open", "t1")])

    def test_flags_changed_handler_sees_the_new_view_model(self):  # FACEVIEWTOPIC1FIX F4
        face, s = self.make(raw_vm(link="unreachable", topics=None), self.on)
        seen = []
        face.flagsChanged.connect(lambda: seen.append((face.link, face.topicOpen("t1"), face.recap())))
        face.refresh()
        self.assertEqual(seen, [("ok", None, None)])
        self.assertEqual([c.name for c in s.commands], ["topic_open", "recap"])

    def test_flags_changed_survives_a_raise_after_the_flip(self):  # FACEVIEWTOPIC1FIX F2 probe P10
        face, s = self.make(raw_vm(), self.on)
        real = face._set_link
        def flaky(link):
            if link != "unreachable":
                raise RuntimeError("late raise")
            real(link)
        face._set_link = flaky
        n = []
        face.flagsChanged.connect(lambda: n.append(face.topicSwitchAvailable))
        face.refresh()
        self.assertEqual((n, face.link), ([True], "unreachable"))  # flags committed, so the signal must still go

    def test_service_refusing_or_raising(self):  # negative 5
        class Raising(port.FakeService):
            def send(self, d):
                raise RuntimeError("down")

        class Refusing(port.FakeService):
            def send(self, d):
                return port.Refusal("topic unknown")

        face, _ = self.make(service=Refusing(views=(self.on,)))
        self.assertEqual((face.topicOpen("t1").reason, face.recap().reason), ("topic unknown", "topic unknown"))
        self.assertEqual(face.lastRefusal, "topic unknown")
        face, _ = self.make(service=Raising(views=(self.on,)))
        self.assertEqual(face.topicOpen("t1").reason, "service")
        self.assertEqual((face.recap().reason, face.lastRefusal), ("link_unreachable", "link_unreachable"))


def presented(*entries):  # real port.Rows, built the way tests/test_face_row_failed.py builds them
    return port.present(list(entries), {"ring": "idle"}, None, port.MODES[0], "large")


def entry(ident, **extra):
    return {"id": ident, "kind": "text", "who": "jarvis", "text": "t" + str(ident), **extra}


class FaceNoticeTest(unittest.TestCase):
    """FACEVIEWNOTICE1B: face.notices (contract item 22) from port.Row.failed only; noticeAction counted only."""

    def test_notice_kinds_from_real_rows(self):  # acceptance 1, negative 1 (K23: never "secret")
        got = presented(entry("1", failed=True), entry("2", phone_redacted=True),
                        entry("3", failed=True, phone_redacted=True), entry("4")).rows
        self.assertEqual([r.failed for r in got], [True, False, True, False])
        face = view.FaceView(port.FakeService(views=(vm(*got),)), Clock())
        notices = face.notices
        self.assertEqual(set(notices), {"1", "3"})
        for eid in ("1", "3"):
            self.assertEqual(notices[eid], view.notice_view.for_row({"entry_id": eid, "failed": True}, False))
            self.assertEqual((notices[eid]["kind"], notices[eid]["actionId"]), ("error", ""))
        self.assertNotIn("secret", [n["kind"] for n in notices.values()])
        self.assertNotIn("phone_redacted", SOURCE)

    def test_recomputed_when_rows_change_signal_only_on_change(self):  # acceptance 1, negative 3
        a, b = row(1, failed=True), row(2)
        face = view.FaceView(Script(*([lambda: vm(a, b)] * 101), lambda: vm(a, row(2, failed=True)), lambda: vm(b)),
                             Clock())
        fired = []
        face.noticesChanged.connect(lambda: fired.append(1))
        for _ in range(100):
            face.refresh()
        self.assertEqual((fired, set(face.notices)), ([], {"1"}))
        face.refresh()
        self.assertEqual((len(fired), set(face.notices)), (1, {"1", "2"}))
        face.refresh()
        self.assertEqual((len(fired), face.notices), (2, {}))

    def test_failed_type_change_not_hidden_by_cache(self):  # FACEVIEWNOTICE1BFIX: Row == equates 1/1.0 and True
        class One(int):
            pass
        err = view.notice_view.for_row({"entry_id": "1", "failed": True}, False)
        for old, new in ((1, True), (1.0, True), (One(1), True), (True, 1), (True, 1.0), (True, One(1)),
                         (True, False), (False, 0), (0, False)):
            with self.subTest(old=old, new=new):
                face = view.FaceView(Script(lambda: vm(row(1, failed=old)), lambda: vm(row(1, failed=new)),
                                            lambda: vm(row(1, failed=new))), Clock())
                self.assertEqual(face.notices, {"1": err} if old is True else {})
                fired = []
                face.noticesChanged.connect(lambda: fired.append(1))
                face.refresh()
                want = {"1": err} if new is True else {}
                self.assertEqual((face.notices, len(fired)), (want, int((old is True) != (new is True))))
                face.refresh()  # same record again: no signal, same notices
                self.assertEqual((face.notices, len(fired)), (want, int((old is True) != (new is True))))

    def test_folded_rows_carry_no_notice(self):  # acceptance 3, negative 4
        rows = [row(0, failed=True), *(row(i) for i in range(1, view.ROW_CAP + 1)), row(view.ROW_CAP + 1, failed=True)]
        face = view.FaceView(Script(lambda: vm(*rows)), Clock())
        self.assertEqual(face.rows.rows[0]["entryId"], view.EARLIER_ID)
        self.assertEqual(set(face.notices), {str(view.ROW_CAP + 1)})

    def test_notice_action_never_submits(self):  # acceptance 2 and 4, negative 2
        face = view.FaceView(port.FakeService(views=(vm(row(1, failed=True)),)), Clock())
        s = face._service
        face.setConnection("local", "")
        hostile = ("retry:1", "retry:nope", "retry:", "Retry:1", "../../etc/passwd", "C:\\x\\y", None, 7, 1.5)
        each(self, hostile, face.noticeAction)
        self.assertEqual((face.notice_action_calls, s.commands, face.lastRefusal), (len(hostile), [], ""))
        self.assertNotIn("retry", port.COMMANDS)

    def test_static_only_notice_view_added(self):  # negative 5
        imports = [ln for ln in SOURCE.splitlines() if ln.startswith(("import ", "from "))]
        self.assertEqual(imports[0], "import math")
        self.assertEqual(len(imports), 4)
        self.assertEqual(imports[2], "from PySide6.QtQml import qmlRegisterSingletonType")
        self.assertIn(" md_blocks, notice_view, port, ", imports[3])


TYPED, ISSUED = "1234 5678", "87654321"  # the code typed into the form and the code pair_code issues
FIELDS = (("address", "100.64.0.5"), ("port", "48117"), ("code", TYPED), ("name", "Dizüstü"))


def drain():
    QThreadPool.globalInstance().waitForDone(5000)
    APP.processEvents()


class PairService(Script):
    """pair answers `answer` (raised when an exception), after `gate` when given; send answers `code_answer`."""

    def __init__(self, answer="dev-1", gate=None, code_answer=None):
        super().__init__(lambda: vm())
        self.answer, self.gate, self.code_answer, self.calls = answer, gate, code_answer, []

    def pair(self, address, port_, code, name):
        self.calls.append((address, port_, code, name))
        if self.gate is not None:
            self.gate.wait(10)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def send(self, d):
        self.sent.append(d)
        if isinstance(self.code_answer, Exception):
            raise self.code_answer
        return self.code_answer


class FacePairTest(unittest.TestCase):  # FACEVIEWPAIR1B acceptance 1-3, negative 1-2
    setUp = own_views  # UIGC1

    def make(self, service):
        clock = Clock()
        clock.t = 1000.0
        face = view.FaceView(service, clock)
        self.addCleanup(drain)
        self.paired = []
        face.paired.connect(lambda: self.paired.append(1))
        return face

    def fill(self, face):
        for key, text in FIELDS:
            face.pairEdit(key, text)

    def test_form_fields_start_edit_and_reset(self) -> None:
        face = self.make(PairService())
        start = {"address": "", "port": "48117", "code": "", "name": "", "status": "idle", "message": "",
                 "errors": {}, "canSubmit": False}
        self.assertEqual(face.pair, start)
        self.fill(face)
        self.assertEqual((face.pair["canSubmit"], face.pair["errors"], face.pair["code"]), (True, {}, TYPED))
        face.pairEdit("port", "80")
        self.assertEqual((face.pair["canSubmit"], list(face.pair["errors"])), (False, ["port"]))
        for text in HOSTILE_TEXT:
            for key in ("address", "port", "code", "name", "bogus"):
                face.pairEdit(key, text)
        face.pairReset()
        self.assertEqual((face.pair, face.lastRefusal), (start, ""))

    def test_each_answer_maps_to_status_and_message(self) -> None:
        cases = [("dev-1", "ok")] + [(port.Refusal(r), o) for r, o in view.PAIR_OUTCOMES.items()] + [
            (port.Refusal(r), "error") for r in ("bad_server", "malformed", "save_failed", "")] + [
            (None, "error"), (object(), "error"), (RuntimeError(ISSUED), "error")]
        for answer, outcome in cases:
            with self.subTest(answer=answer):
                service = PairService(answer)
                face = self.make(service)
                self.fill(face)
                face.pairSubmit()
                drain()
                done = outcome == "ok"
                message = pair_form._RESULT_MESSAGES.get(outcome, "Eşleştirilemedi.")
                self.assertEqual((face.pair["status"], face.pair["message"], face.pair["code"]),
                                 ("done" if done else "failed", message, ""))
                self.assertEqual((service.calls, self.paired, face._pair_busy, face.lastRefusal),
                                 ([("100.64.0.5", 48117, "12345678", "Dizüstü")], [1] if done else [], False, ""))

    def test_one_call_in_flight_timeout_and_late_answer(self) -> None:
        gate = threading.Event()
        service = PairService("dev-1", gate)
        face = self.make(service)
        self.addCleanup(gate.set)
        self.fill(face)
        face.pairSubmit()
        face.pairSubmit()  # double submit: one call
        self.assertEqual((face.pair["status"], face.lastRefusal), ("sending", "pair_busy"))
        t = face._pair_timer
        self.assertEqual((t.isActive(), t.isSingleShot(), t.interval()), (True, True, 30_000))
        t.timeout.emit()  # 30 s without an answer: through the timer's own connection
        self.assertEqual((face.pair["status"], face.pair["message"]),
                         ("failed", pair_form._RESULT_MESSAGES["unreachable"]))
        face.pairEdit("code", TYPED)
        face.pairSubmit()  # the first call still blocks: refused, the form does not claim "sending"
        self.assertEqual((face.pair["status"], face.lastRefusal), ("failed", "pair_busy"))
        gate.set()
        drain()  # the late "ok" is ignored
        self.assertEqual((face.pair["status"], self.paired, face._pair_busy, len(service.calls)), ("failed", [], False, 1))
        face.pairSubmit()
        drain()
        self.assertEqual((face.pair["status"], self.paired, len(service.calls)), ("done", [1], 2))

    def test_reset_mid_flight_ignores_the_answer(self) -> None:
        gate = threading.Event()
        face = self.make(PairService("dev-1", gate))
        self.addCleanup(gate.set)
        self.fill(face)
        face.pairSubmit()
        face.pairReset()
        gate.set()
        drain()
        self.assertEqual((face.pair["status"], self.paired, face._pair_busy), ("idle", [], False))

    def test_service_without_pair_is_counted_only(self) -> None:
        face = self.make(Script(lambda: vm()))
        self.fill(face)
        face.pairSubmit()
        face.pairSubmit()
        self.assertEqual((face.pair_unavailable, face.pair["status"], face.lastRefusal), (2, "idle", ""))


class FacePairCodeTest(unittest.TestCase):  # FACEVIEWPAIR1B acceptance 4-5, negative 3-6
    setUp = own_views  # UIGC1

    def make(self, code_answer, mode="local", answer="dev-1", address="100.64.0.5"):
        self.clock = Clock()
        self.clock.t = 1000.0
        self.service = PairService(answer, code_answer=code_answer)
        face = view.FaceView(self.service, self.clock)
        face.setConnection(mode, address)
        face.settingsShown(True)  # the open page asks; a closed one is refused (SETTINGS1FIX)
        self.addCleanup(drain)
        self.addCleanup(face.pairCodeHide)
        return face

    def asked(self):
        return [d for d in self.service.sent if type(d) is dict and d.get("name") == "pair_code"]

    def test_local_card_counts_down_then_hides(self) -> None:
        face = self.make({"code": ISSUED, "expires_in": 120})
        self.assertIsNone(face.pairCodeRequest())
        self.assertEqual(self.asked(), [{"name": "pair_code"}])
        card = face.pairCode
        self.assertEqual((card["visible"], card["codeText"], card["leftLabel"]), (True, "8765 4321", "2:00"))
        self.assertEqual((face._code_timer.isActive(), face._code_timer.interval()), (True, 1000))
        self.clock.t += 61
        face._code_timer.timeout.emit()
        self.assertEqual((face.pairCode["leftLabel"], face._code_timer.isActive()), ("0:59", True))
        self.clock.t += 59
        face._code_timer.timeout.emit()
        self.assertEqual((face.pairCode["visible"], face._code_timer.isActive(), face._shown), (False, False, None))

    def test_loopback_remote_shows_the_card(self) -> None:  # the Predator window: remote at exactly 127.0.0.1
        for mode in ("remote", "local"):
            with self.subTest(mode=mode):
                face = self.make({"code": ISSUED, "expires_in": 120}, mode, address="127.0.0.1")
                self.assertIsNone(face.pairCodeRequest())
                self.assertEqual((self.asked(), face.pairCode["codeText"], face._code_timer.isActive(), face.lastRefusal),
                                 ([{"name": "pair_code"}], "8765 4321", True, ""))

    def test_other_connections_submit_nothing(self) -> None:
        class S(str):
            pass

        loopback = "127.0.0.1"
        cases = [(m, loopback) for m in ("unpaired", "sample", "", None, "Remote", "LOCAL", " remote", S("remote"))] + [
            ("remote", a) for a in ("100.64.0.5", "127.0.0.2", "localhost", "::1", "127.000.0.1", "2130706433",
                                    " 127.0.0.1", "127.0.0.1 ", "127.0.0.1\n", "127.0.0.1:48117", "１２７.0.0.1",
                                    b"127.0.0.1", S(loopback), "", None, ("127.0.0.1", 48117))]
        for mode, address in cases:
            with self.subTest(mode=mode, address=address):
                face = self.make({"code": ISSUED, "expires_in": 120}, mode, address=address)
                self.assertIsNone(face.pairCodeRequest())
                self.assertEqual((self.asked(), face.pairCode["visible"], face.lastRefusal, face._code_timer.isActive()),
                                 ([], False, "", False))

    def test_send_failure_is_a_link_failure(self) -> None:
        from jarvis.face.net_client import ServiceUnavailable

        for exc, reason in ((ServiceUnavailable("unreachable"), "unreachable"), (ServiceUnavailable("wire_version"), "wire_version"),
                            (RuntimeError(ISSUED), "unreachable")):
            with self.subTest(exc=exc):
                face = self.make(exc, "remote", address="127.0.0.1")
                self.assertEqual(face.pairCodeRequest().reason, "service")
                self.assertEqual((face.link, face.lastRefusal, face.pairCode["visible"], face._code_timer.isActive()),
                                 ("unreachable", "service", False, False))
                self.assertEqual(face.status, status_word.word("remote", "unreachable", face._vm.ring if type(face._vm) is port.ViewModel else "",
                                                               "127.0.0.1", reason if reason == "wire_version" else ""))

    def test_failed_re_request_hides_the_old_card(self) -> None:
        for later in (RuntimeError("x"), port.Refusal("not_available"), None):
            with self.subTest(later=later):
                face = self.make({"code": ISSUED, "expires_in": 120})
                face.pairCodeRequest()
                self.assertTrue(face.pairCode["visible"])
                self.service.code_answer = later  # the service issued a new code and the answer was lost
                face.pairCodeRequest()
                self.assertEqual((face.pairCode["visible"], face._code_timer.isActive()), (False, False))

    def test_refused_or_malformed_answers_show_nothing(self) -> None:
        cases = [(port.Refusal("not_available"), "not_available"),
                 (None, "malformed"), ({"code": ISSUED}, "malformed"), ({"code": "1234", "expires_in": 120}, "malformed"),
                 ({"code": ISSUED, "expires_in": 0}, "malformed"), ({"code": ISSUED, "expires_in": "120"}, "malformed"),
                 ([ISSUED, 120], "malformed")]
        for answer, reason in cases:
            with self.subTest(answer=answer):
                face = self.make(answer)
                self.assertEqual(face.pairCodeRequest().reason, reason)
                self.assertEqual((face.lastRefusal, face.pairCode["visible"], face._code_timer.isActive()),
                                 (reason, False, False))

    def test_hide_drops_the_card_and_stops_the_timer(self) -> None:
        face = self.make({"code": ISSUED, "expires_in": 300})
        face.pairCodeRequest()
        face.pairCodeHide()
        face.pairCodeHide()
        self.assertEqual((face.pairCode["visible"], face._code_timer.isActive(), face._shown), (False, False, None))

    def test_codes_never_leak(self) -> None:  # negative 5
        face = self.make({"code": ISSUED, "expires_in": 120}, answer=RuntimeError(ISSUED + " 12345678"))
        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger("probe").debug("probe")
            face.pairCodeRequest()
            for key, text in FIELDS:
                face.pairEdit(key, text)
            face.pairSubmit()
            drain()
            face.pairEdit("code", TYPED)
            face.pairSubmit()
            face.pairSubmit()
            drain()
        texts = [*logs.output, face.lastRefusal, repr(face.last_refusal), repr(face), str(face), repr(face._form),
                 repr(face._shown), str(face.pair_unavailable), repr(face.unavailable), repr(face.pair["errors"])]
        for code in (ISSUED, "12345678", TYPED):
            for text in texts:
                self.assertNotIn(code, text)

    def test_view_opens_no_socket_process_or_file(self) -> None:  # negative 6
        self.assertIsNone(re.search(r"\b(socket|subprocess)\b|\bopen\(", SOURCE))


def drafts(n):
    return tuple(port.Chip(f"{i}.png", "1 KB", "image", attachment_id="att_" + str(i) * 16, origin="pc")
                 for i in range(n))


class FaceAttachAvailableTest(unittest.TestCase):  # FACEATTCHIP1 decision 1: the K36 cap stays in Python
    def test_open_below_cap_closed_at_cap_signal_on_change_only(self) -> None:
        from tests import test_face_view_attach as att
        self.assertEqual(view.DRAFT_CAP, 4)
        for origin in ("local", "remote"):
            face, service = att.make(att.vm(draft_chips=drafts(3)), shooter=att.Shooter(), origin=origin)
            self.assertIs(face.attachAvailable, True, origin)
            seen = []
            face.attachAvailableChanged.connect(lambda f=face: seen.append(f.attachAvailable))
            for n, want in ((4, [False]), (4, [False]), (5, [False]), (0, [False, True]), (3, [False, True])):
                service.vm = att.vm(draft_chips=drafts(n))
                face.refresh()
                self.assertEqual(seen, want, (origin, n))
            service.vm = att.vm(draft_chips=drafts(1), link="unreachable")
            face.refresh()
            self.assertEqual(seen, [False, True, False], origin)

    def test_closed_without_shooter_service_mode_or_good_view(self) -> None:
        from tests import test_face_view_attach as att
        faces = [att.make(att.vm(), shooter=None)[0]]
        for mode in ("sample", "unpaired", "", None, "LOCAL"):
            face = att.make(att.vm(), shooter=att.Shooter())[0]
            face.setConnection(mode, "")
            faces.append(face)
        late = att.make(att.vm(), shooter=att.Shooter())
        late[1].view = lambda: (_ for _ in ()).throw(RuntimeError("down"))
        late[0].refresh()
        faces.append(late[0])
        for i, face in enumerate(faces):
            self.assertIs(face.attachAvailable, False, i)


class FaceViewDeviceCallTest(unittest.TestCase):
    """ATTINTAKE1SFIX F4: the local window's view call is picked by signature once, never by catching TypeError."""

    class Dev:
        def __init__(self, answer):
            self.answer, self.calls = answer, []

        def view(self, device=None):
            self.calls.append(device)
            return self.answer()

    class Old:
        def __init__(self):
            self.calls = 0

        def view(self):
            self.calls += 1
            return vm(row(1))

    def test_signature_picks_the_call(self):
        self.assertTrue(view._takes_device(self.Dev(lambda: vm())))
        self.assertTrue(view._takes_device(port.FakeService(views=(vm(),))))
        self.assertFalse(view._takes_device(self.Old()))
        for odd in (object(), None, type("NoCall", (), {"view": 5})()):
            self.assertFalse(view._takes_device(odd), odd)  # never raises
        star = type("Star", (), {"view": lambda self, *args: vm()})()
        kwonly = type("KwOnly", (), {"view": lambda self, *, device=None: vm()})()
        plain = type("Plain", (), {})()
        plain.view = lambda device=None: vm()  # instance attribute: no __self__ to subtract
        self.assertTrue(view._takes_device(star))
        self.assertFalse(view._takes_device(kwonly))
        self.assertTrue(view._takes_device(plain))

    def test_local_asks_its_device_remote_asks_common(self):
        s = self.Dev(lambda: vm(row(1)))
        face = view.FaceView(s, Clock())
        face.setConnection("local", "")
        face.refresh()
        face.setConnection("remote", "")
        face.refresh()
        self.assertEqual(s.calls[-2:], [port.LOCAL_DEVICE, None])

    def test_old_fake_local_still_works(self):
        s = self.Old()
        face = view.FaceView(s, Clock())
        face.setConnection("local", "")
        face.refresh()
        self.assertEqual((face.link, [r["entryId"] for r in face.rows.rows]), ("ok", ["1"]))

    def test_type_error_inside_local_view_is_unreachable_not_common(self):
        def boom():
            raise TypeError("bug inside view")
        s = self.Dev(lambda: vm(row(1)))
        face = view.FaceView(s, Clock())
        face.setConnection("local", "")
        face.refresh()
        self.assertEqual(face.link, "ok")
        s.answer, s.calls = boom, []
        face.refresh()
        self.assertEqual((face.link, s.calls), ("unreachable", [port.LOCAL_DEVICE]))  # no fallback to view()
        self.assertEqual([r["entryId"] for r in face.rows.rows], ["1"])  # rows kept


class TalkBargeTest(unittest.TestCase):  # TTSBARGE1FIX F1: a Konuş press that starts dictation stops reading aloud
    def window(self, mode="remote", available=True):
        from tests import test_face_speak_bind as sb, test_face_view_dict as vd  # module aliases: no TestCase rerun

        class Talking(sb.Device):
            upload = vd.FakeService.upload

        self.shared = sb.Shared([sb.row("e1", "Salih"), sb.row("e2")], available=available)
        svc = Talking(self.shared)
        svc.uploads = []
        face, factory, posted = sb.window(svc)
        self.mics = []
        face.setDictation(lambda: self.mics.append(vd.FakeMic()) or self.mics[-1], True)
        face._mode = mode  # the same slot runs on Predator (local) and Nitro (remote)
        self.shared.speech["nitro"] = sb.speech(ready=1)
        face.refresh()
        sb.drain(posted)
        return face, factory

    def stops(self):
        APP.processEvents()  # KEYHUSH1FIX: a press owes the stop; it leaves from a worker after the press
        drain()
        return [d for _, d in self.shared.sent if d.get("name") == "speak_stop"]

    def test_start_press_while_speaking_sends_one_speak_stop(self):
        for mode in ("local", "remote"):
            with self.subTest(mode=mode):
                face, factory = self.window(mode)
                self.assertTrue(face.speaking)
                face.talkToggle("button")
                self.assertEqual(face.composer["state"], "listening")
                self.assertEqual(self.stops(), [{"name": "speak_stop"}])
                self.assertGreaterEqual(factory.sinks[-1].stops, 1)
                self.assertFalse(face.speaking)

    def test_negative_start_press_while_silent_sends_no_speak_stop(self):
        face, _ = self.window()
        self.shared.speech["nitro"] = None
        face._play("stop")
        self.assertFalse(face.speaking)
        face.talkToggle("button")
        self.assertEqual(face.composer["state"], "listening")
        self.assertEqual(self.stops(), [])

    def test_negative_stop_press_sends_no_speak_stop(self):
        face, _ = self.window()
        face.talkToggle("button")
        self.assertEqual(len(self.stops()), 1)
        face._speaking = True  # even a window that thinks it speaks: a stop press stops no reading
        face.talkToggle("button")
        self.assertEqual(face.composer["state"], "transcribing")
        self.assertEqual(len(self.stops()), 1)

    def test_negative_ignored_presses_send_no_speak_stop(self):
        face, _ = self.window()
        for source in ("nope", None, 7):
            face.talkToggle(source)  # an unknown source starts nothing
        self.assertTrue(face.speaking)
        self.assertEqual(self.stops(), [])
        face._dict._flow = None  # dictation unavailable: the press starts nothing, yet it silences (KEYHUSH1)
        face.talkToggle("button")
        self.assertFalse(face.speaking)
        self.assertEqual(self.stops(), [{"name": "speak_stop"}])
        self.assertEqual(self.mics, [])

    def test_negative_speech_unavailable_sends_no_command(self):
        face, _ = self.window(available=False)
        face._speaking = True
        face.talkToggle("button")
        self.assertEqual(face.composer["state"], "listening")
        self.assertEqual(self.stops(), [])  # stopSpeaking's own gate: no speak_stop when the flag is off

    def test_start_press_while_buffering_sends_one_speak_stop(self):  # TTSBARGE1FIX2 F2
        for mode in ("local", "remote"):
            with self.subTest(mode=mode):
                face, _ = self.window(mode)
                face._play("chunk_done", face._player.job_id, 0)  # chunk 0 played, chunk 1 not ready yet
                self.assertEqual(face._player.state, speak_player.BUFFERING)
                self.assertFalse(face.speaking)
                face.talkToggle("button")
                self.assertEqual(face.composer["state"], "listening")
                self.assertEqual(self.stops(), [{"name": "speak_stop"}])
                self.assertEqual(face._player.state, speak_player.STOPPED)

    def test_negative_start_press_while_idle_or_stopped_sends_no_speak_stop(self):  # TTSBARGE1FIX2 F2
        for state in (speak_player.IDLE, speak_player.STOPPED):
            with self.subTest(state=state):
                face, _ = self.window()
                face._player.state = state  # nothing queued to play
                face._speaking = True  # even a stale speaking flag: the gate reads the player
                face.talkToggle("button")
                self.assertEqual(face.composer["state"], "listening")
                self.assertEqual(self.stops(), [])


JOBS = {"skipped": 0, "done": [], "running": [
    {"id": f"job-{n}", "kind": "kod", "title": f"İş {n}", "state": "sürüyor", "stoppable": True,
     "parent": None}
    for n in range(port.JOB_DETAIL_CAP)]}


def job_detail(n=0, **more):
    return {"id": f"job-{n}", "step": "Kaynakları okuyor", "next": "Taslağı yazacak", "blocked": "", "done": 2,
            "total": 5, "preview": "İlk paragraf", "at": "2026-12-22T09:30:00+00:00", "openable": False, **more}


class JobDetailPaneTest(unittest.TestCase):
    """AC3UI1: face.jobDetail, the map the job rows read."""

    setUp = own_views  # UIGC1: its workers collected dropped FaceViews off the UI thread (0xC0000005 in a later test)

    def shown(self, *views):
        """A FaceView that has read the first view, and the names of its later signals."""
        answers = [lambda v=v: v for v in views]
        face, seen = view.FaceView(Script(*answers), lambda: T0), []
        face.jobDetailChanged.connect(lambda: seen.append("detail"))
        face.jobsChanged.connect(lambda: seen.append("jobs"))
        return face, seen

    def made(self, *rows, jobs=JOBS):
        return port.present([], {"ring": "idle"}, "Proje", "yazili", "small", "ok", jobs=jobs, job_detail=rows)

    def test_a_detail_the_port_would_not_send_shows_nothing_and_stops_no_pane(self):
        good = self.made(job_detail())
        for bad in (None, "x", 5, [job_detail()], (job_detail(), None), (job_detail(preview=None),),
                    (job_detail(9),), (job_detail(), job_detail()), (job_detail(step="a\nb"),)):
            with self.subTest(bad=bad):
                broken = self.made(job_detail())
                object.__setattr__(broken, "job_detail", bad)
                object.__setattr__(broken, "jobs", {**good.jobs, "skipped": 3})
                face, seen = self.shown(good, broken)
                self.assertEqual(list(face.jobDetail), ["job-0"])
                seen.clear()
                face.refresh()
                self.assertEqual(face.jobDetail, {})
                self.assertEqual(face.jobs["skipped"], 3)            # the jobs of the same view still arrive
                self.assertEqual(sorted(seen), ["detail", "jobs"])

    def test_only_the_four_shown_texts_reach_the_row(self):
        face, _ = self.shown(self.made(job_detail(openable=True)))
        self.assertEqual(face.jobDetail, {"job-0": {"step": "Kaynakları okuyor", "next": "Taslağı yazacak",
                                                    "blocked": "", "preview": "İlk paragraf"}})
        face.jobDetail["job-0"]["step"] = "başka"                    # a reader cannot change what the face holds
        self.assertEqual(face.jobDetail["job-0"]["step"], "Kaynakları okuyor")

    def test_the_signal_comes_only_when_a_shown_text_changed(self):
        face, seen = self.shown(self.made(job_detail()), self.made(job_detail()),
                                self.made(job_detail(at="2026-12-22T09:31:00+00:00", done=3)),
                                self.made(job_detail(preview="İkinci paragraf")), self.made())
        seen.clear()
        face.refresh()
        face.refresh()
        self.assertEqual(seen, [])
        face.refresh()
        self.assertEqual((seen, face.jobDetail["job-0"]["preview"]), (["detail"], "İkinci paragraf"))
        face.refresh()
        self.assertEqual((seen, face.jobDetail), (["detail"] * 2, {}))

    def test_both_machines_show_the_same_full_size_detail_at_once(self):
        full = self.made(*(job_detail(n, preview="ş" * 600, step="a" * 120) for n in range(port.JOB_DETAIL_CAP)))
        barrier = threading.Barrier(2)

        def window(setup):
            face = view.FaceView(port.FakeService(views=(full,)) if setup == "predator-local" else
                                 Script(lambda: wire.decode_view(wire.encode_view("b", 1, full))[2]), lambda: T0)
            barrier.wait(10)
            for _ in range(20):
                face.refresh()
            return face.jobDetail

        with ThreadPoolExecutor(2) as pool:
            local, remote = pool.map(window, ("predator-local", "nitro-remote"))
        self.assertEqual(local, remote)
        self.assertEqual(len(local), port.JOB_DETAIL_CAP)
        self.assertEqual({len(d["preview"]) for d in local.values()}, {600})


def out_chip(name, **kw):
    return port.Chip(name=name, size=None, kind="file", **kw)


OUTPUTS = ("a.md", "B.DOCX", "c.xlsx", "d.csv", "e.html", "f.svg")


class OutputChipViewTests(unittest.TestCase):
    """CHATFILEUI1: a click on a reply's file chip becomes one signal with the row's id and the chip's index."""

    setUp = own_views  # UIGC1

    def face(self, *rows, ready=True, link="ok"):
        rows = rows or (row("reply:1", chips=tuple(map(out_chip, OUTPUTS))),)
        face = view.FaceView(Script(lambda: vm(*rows, link=link)), Clock())
        face.setOutputReady(ready)
        self.asked, self.notices = [], []
        face.outputOpenRequested.connect(lambda *a: self.asked.append(("open", *a)))
        face.outputSaveRequested.connect(lambda *a: self.asked.append(("save", *a)))
        face.outputNoticeChanged.connect(lambda: self.notices.append(face.outputNotice))
        return face

    def refused(self, face, reason, *args):
        for slot in (face.outputOpen, face.outputSave, lambda e, i: face.outputResult(e, i, "saved")):
            got = slot(*args)
            self.assertIsInstance(got, port.Refusal, args)
            self.assertEqual(got.reason, reason, args)
        self.assertEqual((self.asked, self.notices, face.outputNotice), ([], [], {}))

    def test_unknown_row_does_nothing(self):
        face = self.face()
        for entry_id in ("reply:2", "", "1", view.EARLIER_ID):
            self.refused(face, "unknown_entry", entry_id, 0)

    def test_bad_index_does_nothing(self):
        face = self.face()
        for index in (-1, len(OUTPUTS), 10 ** 30):
            self.refused(face, "unknown_entry", "reply:1", index)
        for index in (True, False, 0.0, "0", None, []):
            self.refused(face, "bad_entry", "reply:1", index)

    def test_bad_entry_types_do_nothing(self):
        class Sub(str):
            pass

        face = self.face()
        for entry_id in (None, 1, b"reply:1", [], {}, Sub("reply:1")):
            self.refused(face, "bad_entry", entry_id, 0)

    def test_attachment_is_not_an_output(self):
        for rows in (row("in:1", who="Salih", chips=(out_chip("a.md"),)),
                     row("reply:1", chips=(port.Chip(name="a.md", size=1, kind="image"),)),
                     row("reply:1", chips=(out_chip("a.md", origin="pc"),)),
                     row("reply:1", chips=(out_chip("a.md", attachment_id="att_0123456789abcdef"),))):
            face = self.face(rows)
            self.refused(face, "not_output", rows.entry_id, 0)

    def test_md_chip_has_no_state_label(self):
        """XLSXLABEL1: only a workbook JARVIS made has a state; every other chip is the same dict as before."""
        for made in [out_chip(n, state="verified") for n in OUTPUTS if n != "c.xlsx"] + [
                out_chip("c.xlsx", state="verified", origin="pc"), out_chip("c.xlsx", state="verified", origin="x"),
                out_chip("c.xlsx", state="verified", attachment_id="att_0123456789abcdef"),
                out_chip("c.xlsx", state="verified", attachment_id="bad"),
                port.Chip(name="c.xlsx", size=9, kind="xlsx", state="verified")]:
            with self.subTest(chip=made):
                self.assertEqual(set(view.chip_dict(made)), {"name", "size", "kind", "attachmentId", "origin", "phone"})

    def test_missing_state_shows_bilinmiyor(self):
        self.assertEqual(view.chip_dict(out_chip("c.xlsx"))["stateLabel"], "bilinmiyor")
        for state in ("unknown", "Verified", None, 1, [], {}, type("Sub", (str,), {})("verified")):
            with self.subTest(state=state):
                self.assertEqual(view.chip_dict(out_chip("c.xlsx", state=state))["stateLabel"], "bilinmiyor")

    def test_each_state_has_its_words(self):
        got = {s: view.chip_dict(out_chip("C.XLSX", state=s))["stateLabel"] for s in port.CHIP_STATES}
        self.assertEqual(got, {"verified": "doğrulandı", "unverified": "üretildi, doğrulanmadı", "": "bilinmiyor"})

    def test_odd_chip_fields_get_no_label_and_never_raise(self):
        class Same(str):
            __hash__ = str.__hash__

            def __eq__(self, other):
                raise RuntimeError("compared")

        for field in ("kind", "attachment_id", "origin", "name"):
            for value in (None, 7, [], {}, Same("file"), Same("")):
                fields = {"name": "c.xlsx", "size": None, "kind": "file", "state": "verified", field: value}
                with self.subTest(field=field, value=type(value).__name__):
                    self.assertNotIn("stateLabel", view.chip_dict(port.Chip(**fields)))

    def test_off_until_the_shell_says_ready(self):
        face = self.face(ready=False)
        seen = []
        face.outputAvailableChanged.connect(lambda: seen.append(face.outputAvailable))
        self.assertIs(view.FaceView(Script(vm), Clock()).outputAvailable, False)
        for ready in (1, "yes", None, object()):
            face.setOutputReady(ready)
            self.assertIs(face.outputAvailable, False)
        for slot in (face.outputOpen, face.outputSave):
            self.assertEqual(slot("reply:1", 0).reason, "not_available")
        self.assertEqual((self.asked, seen), ([], []))
        face.setOutputReady(True)
        face.setOutputReady(True)
        self.assertEqual(seen, [True])

    def test_no_link_asks_nothing(self):
        face = self.face(link="unreachable")
        self.assertNotEqual(face.link, "ok")
        for slot in (face.outputOpen, face.outputSave):
            self.assertEqual(slot("reply:1", 0).reason, "no_link")
        self.assertEqual(self.asked, [])

    def test_open_takes_three_kinds_and_save_takes_all(self):
        face = self.face()
        for index, name in enumerate(OUTPUTS):
            self.asked.clear()
            if index < 3:
                self.assertIsNone(face.outputOpen("reply:1", index), name)
                self.assertEqual(self.asked, [("open", "reply:1", index)])
            else:
                self.assertEqual(face.outputOpen("reply:1", index).reason, "not_openable", name)
                self.assertEqual(self.asked, [])
            self.asked.clear()
            self.assertIsNone(face.outputSave("reply:1", index), name)
            self.assertEqual(self.asked, [("save", "reply:1", index)])
        self.assertEqual(face.outputOpenKinds, [".md", ".docx", ".xlsx"])

    def test_result_is_one_known_line_and_a_new_click_clears_it(self):
        face = self.face()
        for code, text in (("opened", "Açıldı"), ("gone", "Dosya artık yok"), ("too_large", "Dosya çok büyük"),
                           ("no_link", "Bağlantı yok"),
                           ("saved", "İndirilenler içindeki JARVIS klasörüne kaydedildi"),
                           ("C:/Users/x/a.md", "İşlem yapılamadı"), (None, "İşlem yapılamadı"),
                           ([], "İşlem yapılamadı")):
            self.assertIsNone(face.outputResult("reply:1", 1, code))
            self.assertEqual(face.outputNotice, {"entryId": "reply:1", "index": 1, "text": text})
        self.notices.clear()
        face.outputResult("reply:1", 1, None)                        # the same line again: no signal
        self.assertEqual(self.notices, [])
        face.outputNotice["text"] = "x"                              # a reader cannot change what the face holds
        self.assertEqual(face.outputNotice["text"], "İşlem yapılamadı")
        face.outputSave("reply:1", 0)
        self.assertEqual((face.outputNotice, self.notices), ({}, [{}]))

    def test_result_cannot_be_called_from_qml(self):
        meta = view.FaceView.staticMetaObject
        names = {bytes(meta.method(i).name()).decode() for i in range(meta.methodCount())}
        self.assertLessEqual({"outputOpen", "outputSave"}, names)
        self.assertFalse({"outputResult", "setOutputReady"} & names)

    def test_an_inner_fault_is_a_refusal(self):
        face = self.face()
        with patch.object(face, "_output_chip", side_effect=RuntimeError("secret.md")):
            for got in (face.outputOpen("reply:1", 0), face.outputSave("reply:1", 0),
                        face.outputResult("reply:1", 0, "saved")):
                self.assertEqual(got.reason, "internal")
                self.assertNotIn("secret", repr(got))

    def test_both_machines_click_at_once_and_each_asks_its_own_shell(self):
        reply = port.Row("reply:1", "text", "JARVIS", "Masaüstü", "merhaba", "10:00",  # a row the wire takes
                         chips=tuple(map(out_chip, OUTPUTS)))
        full = vm(reply, window="large")
        barrier = threading.Barrier(2)

        def window(setup):
            face = view.FaceView(port.FakeService(views=(full,)) if setup == "predator-local" else
                                 Script(lambda: wire.decode_view(wire.encode_view("b", 1, full))[2]), lambda: T0)
            face.setOutputReady(True)
            asked = []
            face.outputOpenRequested.connect(lambda *a: asked.append(a), Qt.ConnectionType.DirectConnection)
            barrier.wait(10)
            for _ in range(20):
                face.refresh()
                face.outputOpen("reply:1", 0 if setup == "predator-local" else 1)
            return set(asked), len(asked)

        with ThreadPoolExecutor(2) as pool:
            local, remote = pool.map(window, ("predator-local", "nitro-remote"))
        self.assertEqual(local, ({("reply:1", 0)}, 20))
        self.assertEqual(remote, ({("reply:1", 1)}, 20))


class Recorder(FirstAnswer):
    """The real clock with an injected time, as the shell's recorder is."""

    def __init__(self):
        super().__init__()
        self.t, self.told = 0, 0

    def now(self):
        return self.t * 1_000_000

    def lost(self):
        self.told += 1

    def numbers(self):
        return [(r.text_ms, r.sound_ms) for r in self.rows()]


class LocalDevice(bind.Device):
    """The in-process service takes the device beside the command."""

    def send(self, d, device=""):
        return super().send(d)


def local_service(device):
    """The Predator window's service: the dictation wrapper around the in-process one."""
    return bind.dictation.DictationService(LocalDevice(device.shared, device.name), bind.FakeTranscriber())


class FirstStampTest(unittest.TestCase):
    """FIRSTANSWIRE1: press -> first reply text and first sound of the turns this window sent, nobody else's."""

    def rig(self, name="nitro", shared=None, wrap=lambda s: s, first=None):
        shared = shared or bind.Shared([bind.row("e1", "Salih"), bind.row("e2")])
        first, factory, posted = first or Recorder(), bind.FakeFactory(), []
        face = view.FaceView(wrap(bind.Device(shared, name)), lambda: 100.0, speech_out=(factory, posted.append),
                             first=first)

        def pull(t, **field):
            first.t = t
            if field:
                shared.speech[name] = bind.speech(**field)
            face.refresh()
            bind.drain(posted)

        def ask(t):
            first.t = t
            face.textEdited("merhaba")
            self.assertIsNone(face.send())

        def active(t):
            first.t = t
            factory.sinks[-1].on_state("active")
            bind.drain(posted)
        pull(0)
        return SimpleNamespace(face=face, first=first, shared=shared, factory=factory, pull=pull, ask=ask, active=active)

    def test_first_text_and_first_sound_stamped_once(self):
        # the Nitro window over the remote service and the Predator window over the local dictation wrapper (C12)
        for name, wrap in (("nitro", lambda s: s), ("predator", local_service)):
            with self.subTest(name):
                r = self.rig(name, wrap=wrap)
                r.ask(1000)
                self.assertEqual(r.first.numbers(), [(None, None)])
                r.pull(1200)  # no reply yet
                r.shared.rows.append(bind.row("reply:t-000000001"))
                r.pull(1500)
                self.assertEqual(r.first.numbers(), [(500, None)])
                r.pull(1800, ready=1)
                self.assertEqual(r.first.numbers(), [(500, None)])  # playing asked, device not started
                r.active(2100)
                self.assertEqual(r.first.numbers(), [(500, 1100)])
                r.active(2500)
                r.pull(2600, ready=2)
                self.assertEqual(r.first.numbers(), [(500, 1100)])

    def test_another_devices_turn_is_never_stamped_here(self):
        shared = bind.Shared([bind.row("e1", "Salih"), bind.row("e2")])
        nitro, predator = self.rig("nitro", shared), self.rig("predator", shared)
        nitro.ask(10)
        predator.ask(20)
        shared.rows += [bind.row("reply:t-000000002"), bind.row("reply:t-000000001")]
        predator.pull(50)
        nitro.pull(70)
        self.assertEqual((nitro.first.numbers(), predator.first.numbers()), ([(60, None)], [(30, None)]))
        predator.pull(80, job=bind.JOB_B, ready=1)
        predator.active(90)
        nitro.pull(95)
        self.assertEqual((nitro.first.numbers(), predator.first.numbers()), ([(60, None)], [(30, 70)]))

    def test_a_failure_reply_is_no_answer(self):
        r = self.rig()
        r.ask(10)
        r.shared.rows.append(port.Row(entry_id="reply:t-000000001", kind="text", who="JARVIS", label="JARVIS",
                                      text="olmadı", time="12:00", failed=True))
        r.pull(20)
        self.assertEqual((r.first.numbers(), r.face._first_wait), ([], []))

    def test_a_system_notice_is_no_answer(self):
        # the rows come from the service's own code: a stop, a gated reply, a gated question (it has no reply row)
        notices = {"stop": ("merhaba", local_service_module.STOP_WORD), "gated reply": ("merhaba", local_service_module.DORA_NOTE),
                   "gated question": (local_service_module.DORA_NOTE, local_service_module.DORA_NOTE)}
        for name, wrap in (("nitro", lambda s: s), ("predator", local_service)):
            for notice, (text, reply) in notices.items():
                with self.subTest(name, notice=notice):
                    def rows(ident, text, reply):
                        turn = {"id": ident, "kind": "text", "text": text, "state": "reply", "reply": reply}
                        return port.present(local_service_module._entries({"turns": [turn]}), {"ring": "idle"}, None,
                                            port.MODES[0], "large").rows
                    r = self.rig(name, wrap=wrap)
                    r.ask(10)
                    r.shared.rows += rows("t-000000001", text, reply)
                    self.assertEqual(r.shared.rows[-1].who, "Sistem")
                    r.pull(20)
                    self.assertEqual((r.first.numbers(), r.face._first_wait), ([], []))
                    r.ask(30)
                    asked, answered = rows("t-000000002", "merhaba", "selam")
                    r.shared.rows.append(asked)
                    r.pull(40)  # the turn's own row alone is no notice: it still waits
                    self.assertEqual((r.first.numbers(), r.face._first_wait), ([(None, None)], ["in:pc:t-000000002"]))
                    r.shared.rows.append(answered)  # control: this answer is stamped
                    r.pull(50)
                    self.assertEqual((r.first.numbers(), r.face._first_wait), ([(20, None)], []))

    def test_reading_aloud_by_hand_is_no_first_sound(self):
        r = self.rig()
        r.ask(10)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)  # _auto asked for the turn's speech; the user asks for another row before that job is seen
        self.assertIsNone(r.face.speakEntry("e2"))
        r.pull(30, ready=1)
        r.active(40)
        self.assertEqual(r.first.numbers(), [(10, None)])

    def test_a_hand_request_still_unseen_leaves_the_turn_without_a_sound(self):
        # race (C12): the hand press comes before the reply's own request, its job shows only in a later snapshot
        for name, wrap in (("nitro", lambda s: s), ("predator", local_service)):
            for ready in (0, 1):  # the hand job shows without and with a playable chunk
                with self.subTest(name, ready=ready):
                    r = self.rig(name, wrap=wrap)
                    r.ask(10)
                    self.assertIsNone(r.face.speakEntry("e2"))
                    r.shared.rows.append(bind.row("reply:t-000000001"))
                    r.pull(20)  # the reply shows, the hand job does not yet; _auto asks for the reply
                    self.assertEqual([d["entry_id"] for _, d in r.shared.sent if d["name"] == "speak_request"],
                                     ["e2", "reply:t-000000001"])
                    r.pull(30, job=bind.JOB_A, ready=ready)
                    if ready:
                        r.active(40)
                    r.pull(50, job=bind.JOB_B, ready=1)
                    r.active(60)
                    self.assertEqual(r.first.numbers(), [(10, None)])

    def test_a_hand_job_seen_before_the_reply_does_not_cost_the_sound(self):
        for name, wrap in (("nitro", lambda s: s), ("predator", local_service)):
            with self.subTest(name):
                r = self.rig(name, wrap=wrap)
                r.ask(10)
                self.assertIsNone(r.face.speakEntry("e2"))
                r.pull(20, job=bind.JOB_A, ready=1)
                r.active(25)
                r.shared.rows.append(bind.row("reply:t-000000001"))
                r.pull(30)
                r.pull(40, job=bind.JOB_B, ready=1)
                r.active(50)
                self.assertEqual(r.first.numbers(), [(20, 40)])

    def test_one_of_two_hand_jobs_seen_still_leaves_no_sound(self):
        r = self.rig()
        r.ask(10)
        r.face.speakEntry("e2")
        r.face.speakEntry("e2")
        r.pull(15, job=bind.JOB_A)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)
        r.pull(30, job=bind.JOB_B, ready=1)  # the second hand job
        r.active(40)
        self.assertEqual(r.first.numbers(), [(10, None)])

    def test_a_job_that_never_shows_costs_no_later_turn(self):
        r = self.rig()
        r.face.speakEntry("e2")
        r.face.speakEntry("e2")
        r.pull(5, job=bind.JOB_A, ready=1)  # the first hand job was replaced between two views
        r.ask(10)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)
        r.pull(30, job=bind.JOB_B, ready=1)
        r.active(40)
        self.assertEqual(r.first.numbers(), [(10, 30)])

    def test_a_job_from_before_the_turn_is_not_taken_for_a_later_hand_request(self):
        r = self.rig()
        r.face.speakEntry("e2")
        r.ask(10)
        r.face.speakEntry("e2")
        r.pull(15, job=bind.JOB_A)  # the first press's job; the second one is still unseen
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)
        r.pull(30, job=bind.JOB_B, ready=1)
        r.active(40)
        self.assertEqual(r.first.numbers(), [(10, None)])

    def test_a_refused_hand_request_costs_no_sound_a_lost_answer_does(self):
        for answer, want in ((port.Refusal("busy"), 30), (RuntimeError("lost"), None)):
            with self.subTest(repr(answer)):
                r = self.rig()
                r.ask(10)
                with patch.object(bind.Device, "send", side_effect=[answer]):
                    self.assertIsNotNone(r.face.speakEntry("e2"))
                r.pull(15)
                r.shared.rows.append(bind.row("reply:t-000000001"))
                r.pull(20)
                r.pull(30, ready=1)
                r.active(40)
                self.assertEqual(r.first.numbers(), [(10, want)])

    def lose(self, r, answer=RuntimeError("lost")):
        """A hand press whose answer is lost: the window cannot know whether the service got it."""
        with patch.object(bind.Device, "send", side_effect=[answer]):
            self.assertIsNotNone(r.face.speakEntry("e2"))

    def turn(self, r, n, t, job):
        """Turn n sent at t, reply at t+10, the job shows at t+20 and sounds at t+30."""
        r.ask(t)
        r.shared.rows.append(bind.row("reply:t-%09d" % n))
        r.pull(t + 10)
        r.pull(t + 20, job=job, ready=1)
        r.active(t + 30)

    def test_an_answer_lost_before_the_turn_leaves_that_turn_without_a_sound(self):
        # race (C12): the lost press reaches the service late, its job shows only after the reply
        for name, wrap in (("nitro", lambda s: s), ("predator", local_service)):
            for answer in (RuntimeError("lost"), None):  # a raise, a wrong type
                with self.subTest(name, answer=repr(answer)):
                    r = self.rig(name, wrap=wrap)
                    self.lose(r, answer=answer)
                    r.pull(5)  # the link is back, no job yet
                    self.turn(r, 1, 10, bind.JOB_A)
                    self.assertEqual(r.first.numbers(), [(10, None)])
                    r.pull(50, job=bind.JOB_B, ready=1)  # the reply's own job
                    r.active(60)
                    self.assertEqual(r.first.numbers(), [(10, None)])
                    self.turn(r, 2, 100, "c" * len(bind.JOB_A))
                    self.assertEqual(r.first.numbers(), [(10, None), (10, None)])

    def test_a_lost_hand_job_shown_after_the_turns_own_request_is_not_its_sound(self):
        # CDX-FIRSTANSWIRE1FIX2 F2: turn A's own job clears nothing for the lost press H, whose job shows in turn B
        for name, wrap in (("nitro", lambda s: s), ("predator", local_service)):
            with self.subTest(name):
                r = self.rig(name, wrap=wrap)
                self.lose(r)
                r.pull(5)
                self.turn(r, 1, 10, bind.JOB_A)  # A's own job, before H's
                self.turn(r, 2, 100, bind.JOB_B)  # H's job shows first, after B's own request
                self.assertEqual(r.first.numbers(), [(10, None), (10, None)])
                r.pull(140, job="c" * len(bind.JOB_A), ready=1)  # B's own job
                r.active(150)
                self.turn(r, 3, 200, "d" * len(bind.JOB_A))
                self.assertEqual(r.first.numbers(), [(10, None)] * 3)

    def test_the_reason_is_told_once_and_only_after_a_loss(self):
        r = self.rig()
        self.turn(r, 1, 10, bind.JOB_A)
        self.assertEqual((r.first.numbers(), r.first.told), ([(10, 30)], 0))
        self.lose(r)
        self.assertEqual(r.first.told, 1)
        r.pull(50)
        self.lose(r)
        self.assertEqual(r.first.told, 1)

    def test_a_loss_before_the_bound_job_sounds_leaves_no_sound(self):
        r = self.rig()
        r.ask(10)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)
        r.pull(30, ready=1)  # the turn's job is known, the device has not started
        self.lose(r)
        r.active(40)
        self.assertEqual(r.first.numbers(), [(10, None)])

    def test_a_new_connection_does_not_turn_the_sound_numbers_on_again(self):
        r = self.rig()
        self.lose(r)
        r.face.setConnection("remote", bind.Device(r.shared, "nitro"))
        r.pull(5)
        self.turn(r, 1, 10, bind.JOB_A)
        self.assertEqual(r.first.numbers(), [(10, None)])

    def test_an_answer_lost_before_an_unspoken_turn_still_counts_for_the_next(self):
        r = self.rig()
        self.lose(r)
        r.pull(5)
        r.shared.mode = "yazili"
        r.ask(10)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)
        r.shared.mode = "sesli"
        r.pull(25)
        self.turn(r, 2, 100, bind.JOB_A)
        self.assertEqual(r.first.numbers(), [(10, None), (10, None)])

    def test_a_lost_request_never_handled_costs_every_later_turn(self):
        r = self.rig()
        self.lose(r)
        r.pull(5)
        self.turn(r, 1, 10, bind.JOB_A)
        self.turn(r, 2, 100, bind.JOB_B)
        self.assertEqual(r.first.numbers(), [(10, None), (10, None)])

    def test_a_job_seen_after_a_loss_does_not_turn_the_sound_on_again(self):
        r = self.rig()
        self.lose(r)
        r.pull(5, job=bind.JOB_A, ready=1)  # it need not be the lost press's job: another request may have made it
        self.turn(r, 1, 10, bind.JOB_B)
        self.assertEqual(r.first.numbers(), [(10, None)])

    def test_a_late_accepted_answer_costs_no_later_turn(self):
        r = self.rig()
        now = iter([100.0, 200.0])  # the answer came after the timeout, but the service had taken the request
        with patch.object(r.face, "_now", lambda: next(now, 200.0)):
            self.assertIsNotNone(r.face.speakEntry("e2"))
        r.pull(5)  # its job was replaced between two views
        self.turn(r, 1, 10, bind.JOB_B)
        self.assertEqual(r.first.numbers(), [(10, 30)])

    def test_a_reply_request_whose_answer_was_lost_counts_for_the_next_turn(self):
        r = self.rig()
        r.ask(10)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        with patch.object(bind.Device, "send", side_effect=[RuntimeError("lost")]):
            r.pull(20)
        r.pull(25)
        self.turn(r, 2, 100, bind.JOB_A)  # the first reply's job, late
        self.assertEqual(r.first.numbers(), [(10, None), (10, None)])

    def test_a_request_lost_after_a_turn_gave_up_its_sound_still_counts(self):
        r = self.rig()
        self.lose(r)
        r.pull(5)
        r.ask(10)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)
        self.lose(r)
        r.pull(30, job=bind.JOB_A)
        self.turn(r, 2, 100, bind.JOB_B)  # the second lost press's job
        self.assertEqual(r.first.numbers(), [(10, None), (10, None)])

    def test_a_loss_and_a_skipped_later_job_leave_no_sound(self):
        r = self.rig()
        self.lose(r)
        r.pull(5, job=bind.JOB_A)  # the lost press's job
        self.assertIsNone(r.face.speakEntry("e2"))
        r.pull(6)  # accepted, but its job was replaced between two views
        self.turn(r, 1, 10, bind.JOB_B)
        self.assertEqual(r.first.numbers(), [(10, None)])

    def test_a_refused_reply_request_gives_up_nothing_for_the_lost_ones(self):
        r = self.rig()
        self.lose(r)
        r.pull(3)  # the link is back, so the second press is sent too
        self.lose(r)
        r.pull(5)
        r.ask(10)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        with patch.object(bind.Device, "send", side_effect=[port.Refusal("busy")]):
            r.pull(20)
        r.pull(30, job=bind.JOB_A)  # one lost press's job, the other is still unseen
        self.turn(r, 2, 100, bind.JOB_B)
        self.assertEqual(r.first.numbers(), [(10, None), (10, None)])

    def test_an_old_job_on_the_first_view_is_no_hand_requests_job(self):
        r = self.rig()
        r.ask(10)
        r.face.speakEntry("e2")
        r.face._speak_job = None  # no speech field read yet on this link
        r.pull(15, job=bind.JOB_A)
        self.assertEqual(r.face._speak_due, 1)
        r.face.setConnection("remote", bind.Device(r.shared))
        self.assertEqual((r.face._speak_due, r.face._speak_since), (0, 0))

    def test_a_second_start_of_the_same_job_is_not_reported(self):
        calls = []

        class Counting(Recorder):
            def sound_started(self, turn, at):
                calls.append((turn, at))
                return super().sound_started(turn, at)
        r = self.rig(first=Counting())
        r.ask(10)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)
        r.pull(30, ready=1)
        r.active(40)
        r.active(50)
        self.assertEqual(calls, [("in:pc:t-000000001", 40_000_000)])

    def test_a_later_job_is_not_the_turns_sound(self):
        r = self.rig()
        r.ask(10)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)
        r.pull(30)
        r.pull(40, job=bind.JOB_A)  # the turn's job, no sound yet
        r.pull(50, job=bind.JOB_B, ready=1)
        r.active(60)
        self.assertEqual(r.first.numbers(), [(10, None)])
        r.face._first_job = (bind.JOB_A, "in:pc:t-000000001")
        r.face._first_sound(bind.JOB_B, 0)  # a start of another job than the bound one
        self.assertEqual(r.first.numbers(), [(10, None)])

    def test_a_job_that_is_not_played_takes_no_later_sound(self):
        r = self.rig()
        r.ask(10)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)
        r.shared.speech["nitro"] = None
        r.pull(30)  # the gap keeps the turn
        self.assertEqual(r.face._first_next, "in:pc:t-000000001")
        r.pull(40, job=bind.JOB_A, state="engine_error", error="engine_error")
        self.assertEqual((r.face._first_next, r.face._first_job), (None, None))

    def test_a_refused_read_aloud_waits_for_no_job(self):
        r = self.rig()
        r.ask(10)
        r.shared.rows.append(bind.row("reply:t-000000001"))
        with patch.object(r.face, "speakEntry", return_value=port.Refusal("busy")):
            r.pull(20)
        self.assertIsNone(r.face._first_next)

    def test_a_new_link_drops_the_old_links_turns(self):
        r = self.rig()
        r.ask(10)
        r.face._first_next, r.face._first_job = "in:pc:t-000000001", (bind.JOB_A, "in:pc:t-000000001")
        r.face.setConnection("remote", bind.Device(r.shared))
        self.assertEqual((r.face._first_wait, r.face._first_next, r.face._first_job), ([], None, None))
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)
        self.assertEqual(r.first.numbers(), [])

    def test_a_key_send_is_measured_from_the_press(self):
        r = self.rig(wrap=local_service)
        r.face.textEdited("merhaba")
        r.first.t = 100

        def press(*args):
            r.first.t = 400  # work between the press and the send
            return "send"
        r.face.setDictation(lambda: None, True)  # no microphone is opened: the press sends
        with patch.object(r.face._d3, "press", press):
            self.assertIsNone(r.face.talkToggle("hotkey"))
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(1100)
        self.assertEqual(r.first.numbers(), [(1000, None)])
        r.ask(2000)  # the old press is spent: this send has its own start
        r.shared.rows.append(bind.row("reply:t-000000002"))
        r.pull(2300)
        self.assertEqual(r.first.numbers()[1:], [(300, None)])

    def test_a_send_without_a_press_is_not_measured(self):
        r = self.rig()
        r.ask(10)
        self.assertIsNone(r.face._send({"name": "send_text", "text": "merhaba"}))
        self.assertEqual((r.face._first_wait, len(r.first.numbers())), (["in:pc:t-000000001"], 1))

    def test_a_send_without_a_turn_id_is_not_measured(self):
        r = self.rig()
        with patch.object(bind.Device, "send", lambda s, d: port.validate(d, s.view())):
            r.ask(10)
        self.assertEqual((r.face._first_wait, r.first.numbers()), ([], []))

    def test_waiting_turns_are_capped(self):
        r = self.rig()
        for i in range(view.FIRST_WAIT + 2):
            r.ask(i)
        self.assertEqual(len(r.face._first_wait), 50)
        self.assertEqual(r.face._first_wait[-1], "in:pc:t-000000052")

    def test_a_raising_recorder_never_disturbs_the_window(self):
        class Broken:
            t = 0

            def __getattr__(self, name):
                raise RuntimeError(name)
        r = self.rig(first=Broken())
        r.face._first_at = 1
        self.assertIsNone(r.face._send({"name": "send_text", "text": "merhaba"}))
        r.shared.rows.append(bind.row("reply:t-000000001"))
        r.pull(20)
        self.assertEqual((r.face._link, r.face._first_wait), ("ok", []))
        self.assertEqual([d["name"] for _, d in r.shared.sent], ["send_text", "speak_request"])


class WarmChipTest(unittest.TestCase):
    """E1SHOW1: face.warm and the header chip that reads it."""

    setUp = own_views

    def made(self, warm=None, link="ok"):
        return port.present([], {"ring": "idle"}, "Proje", "yazili", "small", link, warm=warm)

    def face(self, *views):
        return view.FaceView(Script(*[lambda v=v: v for v in views]), lambda: T0)

    def chip(self, face, width=900):
        """(visible, text, right edge, room of the row) of the chip in a real Header.qml, loaded without a warning."""
        from PySide6.QtQuick import QQuickView
        v, warnings = QQuickView(), []
        v.engine().warnings.connect(lambda found: warnings.extend(w.toString() for w in found))
        v.rootContext().setContextProperty("face", face)
        v.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        v.resize(width, 56)
        v.setSource(QUrl.fromLocalFile(str(Path(view.__file__).parent / "qml" / "Header.qml")))
        v.show()
        APP.processEvents()
        try:
            self.assertEqual(v.status(), QQuickView.Status.Ready, warnings)
            root = v.rootObject()
            item, word = root.findChild(QObject, "warmChip"), root.findChild(QObject, "statusWord")
            self.assertEqual(warnings, [])
            return (item.property("visible"), item.property("text"), item.property("x") + item.property("width"),
                    word.property("x") + root.property("rowRoom"))
        finally:
            v.close()
            v.deleteLater()

    def test_neg_missing_warm_field_shows_no_chip(self):
        for face in (self.face(self.made()), self.face(vm()), FallbackFace()):
            self.assertEqual(self.chip(face)[:2], (False, ""))
        self.assertEqual(self.face(self.made()).warm, {})
        face = self.face(self.made({"on": True, "minutes": 5}), self.made())
        self.assertEqual(face.warm, {"on": True, "minutes": 5})
        face.refresh()  # the source went away: the old minutes go too
        self.assertEqual(face.warm, {})

    def test_neg_bad_warm_field_is_refused(self):
        for bad in (5, "x", [], {}, {"on": True}, {"on": 1, "minutes": 5}, {"on": True, "minutes": 31}):
            with self.subTest(bad=bad):
                broken = self.made({"on": True, "minutes": 4})
                object.__setattr__(broken, "warm", bad)
                face = self.face(self.made({"on": True, "minutes": 5}), broken)
                self.assertEqual(face.warm, {"on": True, "minutes": 5})
                face.refresh()
                self.assertEqual(face.warm, {})

    def test_neg_chip_has_no_session_id(self):
        broken = self.made({"on": True, "minutes": 5})
        object.__setattr__(broken, "warm", {"on": True, "minutes": 5, "session": "s-1"})
        self.assertEqual(self.chip(self.face(broken))[:2], (False, ""))
        self.assertEqual(set(self.face(self.made({"on": True, "minutes": 5})).warm), {"on", "minutes"})

    def test_neg_lost_link_shows_no_stale_minutes(self):
        def gone():
            raise OSError("down")
        good = self.made({"on": True, "minutes": 5})
        face = view.FaceView(Script(lambda: good, gone), lambda: T0)
        self.assertEqual(face.warm["minutes"], 5)
        face.refresh()
        self.assertNotEqual(face.link, "ok")
        self.assertEqual(face.warm, {})
        self.assertEqual(self.face(self.made({"on": True, "minutes": 5}, link="unreachable")).warm, {})

    def test_warm_chip_shows_minutes(self):
        for warm, text in (({"on": True, "minutes": 12}, "Sıcak · 12 dk"), ({"on": True, "minutes": 0}, "Sıcak · 0 dk"),
                           ({"on": False, "minutes": 0}, "Soğuk")):
            with self.subTest(warm=warm):
                self.assertEqual(self.chip(self.face(self.made(warm)))[:2], (True, text))  # the local window
                sent = wire.decode_view(wire.encode_view("b", 1, self.made(warm)))[2]
                self.assertEqual(self.chip(self.face(sent))[:2], (True, text))             # the remote window

    def test_chip_stays_inside_a_narrow_header(self):
        for width in (900, 420, 360):
            with self.subTest(width=width):
                _, _, right, room = self.chip(self.face(self.made({"on": True, "minutes": 12})), width)
                self.assertLessEqual(right, room + 0.5)

    def test_signal_comes_only_on_a_change_and_a_reader_holds_a_copy(self):
        warm = {"on": True, "minutes": 5}
        face, seen = self.face(self.made(warm), self.made(warm), self.made({"on": True, "minutes": 4})), []
        face.warmChanged.connect(lambda: seen.append(1))
        face.warm["minutes"] = 9
        self.assertEqual(face.warm, warm)
        face.refresh()
        self.assertEqual(seen, [])
        face.refresh()
        self.assertEqual((seen, face.warm["minutes"]), ([1], 4))


class AskingShooter:
    """A shooter whose finished picture waits for an answer; every call is noted with the busy flag it saw."""
    busy = False

    def __init__(self, drop=None):
        self.waiting, self.calls, self.drop, self.face = False, [], drop, None

    def take(self):
        self.calls.append(("take", self.face.shotBusy))
        self.waiting = True
        return SimpleNamespace(reason="screen", title="Geheim")

    def send_waiting(self):
        self.calls.append(("send", self.face.shotBusy))
        self.waiting = False

    def drop_waiting(self):
        self.calls.append(("drop", self.face.shotBusy))
        self.waiting = False
        if self.drop:
            raise self.drop


class ShotQuestionTests(unittest.TestCase):  # DORASHOT2
    SENTENCE = "Ekranda Dora var gibi, göndereyim mi?"

    def ask(self, **kw):
        shooter = AskingShooter(**kw)
        face = shooter.face = view.FaceView(None, Clock(), shooter=shooter)
        self.changes = []
        face.shotQuestionChanged.connect(lambda: self.changes.append(face.shotQuestion))
        self.assertEqual(face.shotQuestion, "")
        face.attachScreenshot()
        APP.processEvents()
        return face, shooter

    def test_a_waiting_picture_shows_the_sentence_once_and_blocks_a_second_shot(self):
        face, shooter = self.ask()
        self.assertEqual((face.shotQuestion, self.changes), (self.SENTENCE, [self.SENTENCE]))
        self.assertFalse(face.shotBusy)
        face.attachScreenshot()
        APP.processEvents()
        self.assertEqual(shooter.calls, [("take", True)])

    def test_a_double_send_sends_once_and_is_busy_meanwhile(self):
        face, shooter = self.ask()
        face.shotSend()
        self.assertEqual((face.shotQuestion, face.shotBusy), ("", True))
        face.shotSend()
        face.shotCancel()  # too late: the answer was Gönder
        APP.processEvents()
        self.assertEqual(shooter.calls, [("take", True), ("send", True)])
        self.assertEqual((face.shotBusy, face.lastRefusal), (False, ""))

    def test_cancel_drops_once(self):
        face, shooter = self.ask()
        face.shotCancel()
        face.shotCancel()
        face.shotSend()
        APP.processEvents()
        self.assertEqual(shooter.calls, [("take", True), ("drop", False)])
        self.assertEqual((face.shotQuestion, face.lastRefusal), ("", ""))

    def test_a_close_while_the_picture_is_taken_forgets_it(self):  # DORASHOT2FIX2
        for queued in (True, False):  # before the take starts, and inside it
            with self.subTest(queued=queued):
                shooter = AskingShooter()
                face = shooter.face = view.FaceView(None, Clock(), shooter=shooter)
                plain = shooter.take
                if not queued:
                    shooter.take = lambda: (plain(), face.shotCancel())[0]
                face.attachScreenshot()
                if queued:
                    face.shotCancel()
                APP.processEvents()
                self.assertEqual(shooter.calls, [("take", True), ("drop", True)])
                self.assertEqual((face.shotQuestion, face.shotBusy, face.lastRefusal), ("", False, ""))
                shooter.take = plain  # the next one asks again
                face.attachScreenshot()
                APP.processEvents()
                self.assertEqual((face.shotQuestion, len(shooter.calls)), (self.SENTENCE, 3))

    def test_neg_a_close_during_a_take_whose_drop_raises_shows_no_question(self):
        shooter = AskingShooter(drop=OSError("x"))
        face = shooter.face = view.FaceView(None, Clock(), shooter=shooter)
        face.attachScreenshot()
        face.shotCancel()
        APP.processEvents()
        self.assertEqual((face.shotQuestion, face.shotBusy, face.lastRefusal), ("", False, "internal"))

    def test_a_drop_that_raises_still_takes_the_row_away(self):
        face, _shooter = self.ask(drop=OSError("x"))
        face.shotCancel()
        self.assertEqual((face.shotQuestion, face.lastRefusal), ("", "internal"))

    def test_answers_without_a_question_reach_no_shooter(self):
        shooter = AskingShooter()
        for face in (view.FaceView(None, Clock(), shooter=shooter), view.FaceView(None, Clock())):
            shooter.face = face
            face.shotSend()
            face.shotCancel()
            APP.processEvents()
            self.assertEqual((shooter.calls, face.shotQuestion, face.shotBusy), ([], "", False))

    def test_a_shooter_that_forgot_takes_the_row_away_on_the_next_watch(self):
        face, shooter = self.ask()
        face._watch()
        self.assertEqual(face.shotQuestion, self.SENTENCE)
        shooter.waiting = False
        face._watch()
        self.assertEqual((face.shotQuestion, self.changes), ("", [self.SENTENCE, ""]))

    def test_a_waiting_that_cannot_be_read_takes_the_row_away(self):
        class Breaking(AskingShooter):
            def __getattribute__(self, name):
                if name == "waiting" and object.__getattribute__(self, "broken"):
                    raise OSError("x")
                return object.__getattribute__(self, name)
            broken = False

        shooter = Breaking()
        face = shooter.face = view.FaceView(None, Clock(), shooter=shooter)
        face.attachScreenshot()
        APP.processEvents()
        self.assertEqual(face.shotQuestion, self.SENTENCE)
        shooter.broken = True
        face._watch()
        self.assertEqual(face.shotQuestion, "")

    def test_only_a_true_waiting_shows_the_question(self):
        class Raising(AskingShooter):
            waiting = property(lambda self: 1 / 0, lambda self, value: None)

        class Odd(AskingShooter):
            waiting = property(lambda self: "yes", lambda self, value: None)

        for kind in (Raising, Odd):
            with self.subTest(kind=kind.__name__):
                shooter = kind()
                face = shooter.face = view.FaceView(None, Clock(), shooter=shooter)
                face.attachScreenshot()
                APP.processEvents()
                self.assertEqual((shooter.calls, face.shotQuestion, face.shotBusy), ([("take", True)], "", False))


class BrainScript(Script):
    """A service that also tells the saved brain choice; `saved` is its file, `answer` what a send returns."""

    def __init__(self, saved=("opus", "high"), menu=None, link="ok"):
        super().__init__(*[lambda: vm(link=self.link)] * 20)
        self.saved, self.link, self.answer, self.reads = saved, link, None, 0
        self.menu = {"fable": ("low", "high"), "opus": ("high", "max"), "haiku": ()} if menu is None else menu

    def brain_pick(self):
        self.reads += 1
        return {"family": self.saved[0], "effort": self.saved[1], "menu": self.menu}

    def send(self, d):
        self.sent.append(d)
        if self.answer is None:
            self.saved = (d["family"], d["effort"])
            return port.validate(d)
        return self.answer


def settle(face):
    """Every brain read the window has asked for is answered, the one asked meanwhile included."""
    for _ in range(9):
        drain()
        if face._brain_job is None:
            return face
    raise AssertionError("the brain read never ends")


def brain_face(service, mode="local", address=""):
    face = view.FaceView(service, lambda: T0)
    face.setConnection(mode, address)
    return settle(face)


class AheadScript(BrainScript):
    """A service whose poll reads the pick (net_client.RemoteService): brain_ahead for a read no person asked for."""

    def __init__(self):
        super().__init__()
        self.asked, self.follows, self.gate = [], [], None

    def follow_brain(self, rows):
        self.follows.append(rows)

    def brain_ahead(self):
        self.asked.append("ahead")
        if self.gate is not None:
            self.gate.wait(10)
        return super().brain_pick()

    def brain_pick(self):
        self.asked.append("person")
        return super().brain_pick()


class BrainAheadViewTest(unittest.TestCase):
    """HOSTPACK2RL: only a read that a person asked for opens a connection of its own."""

    setUp = own_views

    def test_neg_only_a_click_or_a_choice_asks_beside_the_poll(self):
        for mode, address in (("local", ""), ("remote", "100.64.0.7")):
            with self.subTest(mode=mode):
                service = AheadScript()
                face = brain_face(service, mode, address)
                face.refresh()
                settle(face)
                self.assertEqual({"ahead"}, set(service.asked))
                service.asked.clear()
                face.openBrain()
                settle(face)
                self.assertEqual(["person"], service.asked)
                service.asked.clear()
                self.assertIsNone(face.chooseBrain("fable", "low"))
                settle(face)
                self.assertEqual(["person"], service.asked)

    def test_the_poll_is_told_whom_it_reads_for(self):
        for mode, address, told in (("local", "", [False]), ("remote", "100.64.0.7", [True]), ("remote", None, [])):
            with self.subTest(mode=mode, address=address):
                service = AheadScript()
                brain_face(service, mode, address)
                self.assertEqual(told, service.follows)

    def test_race_a_click_during_an_automatic_read_is_asked_for_itself(self):
        service = AheadScript()
        face = brain_face(service)
        service.asked.clear()
        service.gate = threading.Event()
        self.addCleanup(service.gate.set)
        face._read_brain(True)
        face.openBrain()
        face._read_brain(True)  # an automatic one after the click does not take its place
        service.gate.set()
        settle(face)
        self.assertEqual(["ahead", "person"], service.asked)


class BrainChoiceViewTest(unittest.TestCase):
    """BRAINPICK3B: face.brain, chooseBrain and the notice."""

    setUp = own_views

    def shown(self, face):
        return face.brain.get("family"), face.brain.get("effort")

    def test_neg_refused_choice_leaves_chip_unchanged(self):
        for reason, text in list(view.FaceView._BRAIN_NOTICES.items()) + [("service", "İşlem yapılamadı"),
                                                                              ("local_only", "İşlem yapılamadı")]:
            with self.subTest(reason=reason):
                service = BrainScript()
                face = brain_face(service)
                service.answer = port.Refusal(reason)
                self.assertEqual(face.chooseBrain("fable", "low").reason, reason)
                self.assertEqual(self.shown(face), ("opus", "high"))
                self.assertEqual(face.brainNotice, text)
                service.answer = None
                self.assertIsNone(face.chooseBrain("fable", "low"))
                settle(face)
                self.assertEqual((self.shown(face), face.brainNotice), (("fable", "low"), ""))

    def test_neg_choice_outside_the_menu_is_not_sent(self):
        class Lookalike(str):
            """Equal to a listed name, but not a plain str."""

        service = BrainScript()
        face = brain_face(service)
        for family, effort, reason in (("sonnet", "high", "unknown_model"), ("Opus", "high", "unknown_model"),
                                       (None, "high", "unknown_model"), ([], "high", "unknown_model"),
                                       ("opus", "low", "bad_effort"), ("opus", "", "bad_effort"),
                                       ("opus", None, "bad_effort"), ("haiku", "low", "bad_effort"),
                                       (Lookalike("opus"), "high", "unknown_model"),
                                       ("opus", Lookalike("high"), "bad_effort")):
            with self.subTest(family=family, effort=effort):
                self.assertEqual(face.chooseBrain(family, effort).reason, reason)
        self.assertEqual(service.sent, [])
        self.assertEqual(self.shown(face), ("opus", "high"))

    def test_neg_menu_hides_unsupported_effort(self):
        face = brain_face(BrainScript(menu={"opus": ["max", "turbo", "high", "high"], "gpt": ("high",),
                                            "sonnet": ("turbo",), "haiku": ()}))
        self.assertEqual(face.brain["menu"], [{"family": "opus", "efforts": ["high", "max"]},
                                              {"family": "haiku", "efforts": [""]}])

    def test_neg_bad_record_draws_no_chip(self):
        good = {"family": "opus", "effort": "high", "menu": {}}
        self.assertEqual(view._brain_map(good, True), {"family": "opus", "effort": "high", "menu": []})
        for bad in (None, 5, "x", [], {}, dict(good, family=None), dict(good, family=[]), dict(good, family="gpt"),
                    dict(good, effort=None), dict(good, effort={}), dict(good, effort="HIGH"), dict(good, menu=None),
                    dict(good, menu=[]), dict(good, menu={"opus": "high"}), dict(good, menu={"opus": None}),
                    dict(good, menu={"opus": ("high", 5)}), dict(good, menu={"opus": ([],)})):
            with self.subTest(bad=bad):
                self.assertEqual(view._brain_map(bad, True), {})

    def test_neg_no_source_or_a_raising_one_draws_no_chip(self):
        self.assertEqual(brain_face(Script(vm)).brain, {})
        for broken in (lambda: 1 / 0, "opus", lambda: None, lambda: {"family": "opus"}):  # broken from the start
            with self.subTest(broken=broken):
                service = BrainScript()
                service.brain_pick = broken
                face = brain_face(service)
                self.assertEqual(face.brain, {})
                face.openBrain()
                settle(face)
                self.assertEqual(face.brain, {})

    def test_neg_a_failed_read_keeps_the_last_choice(self):
        """BRAINPICK4 F1: a raising source, no source and an unusable record keep the last good record."""
        service = BrainScript()
        face, read = brain_face(service), service.brain_pick
        before = face.brain
        self.assertEqual(self.shown(face), ("opus", "high"))
        for broken in (lambda: 1 / 0, "opus", lambda: None, lambda: {}, lambda: {"family": "gpt", "effort": "", "menu": {}},
                       lambda: {"family": "opus", "effort": "high", "menu": None}):
            with self.subTest(broken=broken):
                service.brain_pick = broken
                face.openBrain()
                settle(face)
                self.assertEqual(face.brain, before)
        service.brain_pick, service.saved = read, ("fable", "low")
        face.openBrain()  # a read that works is shown again
        settle(face)
        self.assertEqual(self.shown(face), ("fable", "low"))

    def test_neg_a_new_service_does_not_keep_the_old_ones_choice(self):
        service = BrainScript()
        face = brain_face(service)
        self.assertTrue(face.brain)
        service.brain_pick = lambda: 1 / 0
        face.setConnection("local", "")
        settle(face)
        self.assertEqual(face.brain, {})

    def test_another_machines_window_shows_the_same_menu(self):
        """BRAINPICK4FIX F1: it asks for the pick and shows it. HOSTPACK2 (Salih 30 Ara 13:36): with the menu of this
        PC's window; opening it sends no change."""
        local = brain_face(BrainScript()).brain
        self.assertNotEqual([], local["menu"])
        service = BrainScript()
        face = brain_face(service, "remote", "192.168.1.20")
        self.assertGreater(service.reads, 0)
        self.assertEqual(face.brain, local)  # CHANGED ASSERT (HOSTPACK2, Salih 30 Ara 13:36)
        face.openBrain()
        settle(face).refresh()
        self.assertEqual(face.brain, local)
        self.assertEqual(service.sent, [])

    def test_neg_another_machines_window_without_a_pick_draws_no_chip(self):
        """An older service has no brain_pick, or refuses the read: no chip, and no error in the window."""
        old = BrainScript()
        old.brain_pick = Mock(side_effect=net_client.ServiceUnavailable("no brain pick"))
        for service in (Script(*[vm] * 9), old):
            with self.subTest(service=type(service).__name__):
                face, seen = view.FaceView(service, lambda: T0), []
                face.lastRefusalChanged.connect(lambda seen=seen, face=face: seen.append(face.last_refusal))
                face.setConnection("remote", "192.168.1.20")
                settle(face).refresh()
                settle(face).openBrain()
                settle(face)
                self.assertEqual((face.brain, face.brainNotice, seen), ({}, "", []))

    def test_another_machines_window_follows_the_choice(self):
        """A click need not come there, so a new row and a link that comes back do; a quiet poll does not."""
        class Rows(BrainScript):
            rows = ()

            def view(self):
                return vm(*self.rows, link=self.link)

        for mode, address, follows in (("remote", "192.168.1.20", True), ("local", "", False)):
            with self.subTest(mode=mode):
                service = Rows()
                face = brain_face(service, mode, address)
                face.refresh()
                before = settle(face) and service.reads
                service.saved = ("fable", "low")
                face.refresh()
                self.assertEqual(settle(face) and service.reads, before)
                service.rows = (row(1),)
                face.refresh()
                self.assertEqual(settle(face) and service.reads, before + follows)
                self.assertEqual(self.shown(face), ("fable", "low") if follows else ("opus", "high"))
                service.saved = ("haiku", "")
                for service.link in ("unreachable", "ok"):
                    face.refresh()
                self.assertEqual(settle(face) and service.reads, before + 2 * follows)
                self.assertEqual(self.shown(face), ("haiku", "") if follows else ("opus", "high"))

    def gated(self, service):
        """service.brain_pick waits for the gate; the threads that ran it are listed."""
        gate, entered, threads, read = threading.Event(), threading.Event(), [], service.brain_pick

        def slow():
            threads.append(threading.current_thread())
            entered.set()
            gate.wait(30)
            return read()
        service.brain_pick = slow
        self.addCleanup(gate.set)
        return gate, entered, threads

    def test_a_slow_service_does_not_hold_the_window(self):
        """BRAINPICK4FIX F6: every call that asks for the pick returns while the service is still silent."""
        for mode, address in (("local", ""), ("remote", sorted(view.FaceView._LOOPBACK)[0]), ("remote", "192.168.1.20")):
            with self.subTest(mode=mode, address=address):
                service = BrainScript()
                gate, entered, threads = self.gated(service)
                face = view.FaceView(service, lambda: T0)
                face.setConnection(mode, address)
                self.assertTrue(entered.wait(30))
                face.refresh()
                face.openBrain()
                self.assertFalse(gate.is_set())  # all three came back with the read still waiting
                self.assertEqual((face.brain, len(threads)), ({}, 1))  # and one read at a time
                gate.set()
                settle(face)
                self.assertEqual(self.shown(face), ("opus", "high"))
                self.assertEqual(len(threads), 2)  # the asks made meanwhile are one more read
                self.assertNotIn(threading.current_thread(), threads)

    def test_race_a_choice_made_during_a_read_is_not_answered_by_it(self):
        """The read in flight saw the old file; the one asked after the save shows the new choice."""
        service = BrainScript()
        face, read = brain_face(service), service.brain_pick
        gate, entered = threading.Event(), threading.Event()
        self.addCleanup(gate.set)

        def old():
            got = read()
            entered.set()
            gate.wait(30)
            return got
        service.brain_pick = old
        face.openBrain()
        self.assertTrue(entered.wait(30))
        service.brain_pick = read
        self.assertIsNone(face.chooseBrain("fable", "low"))
        gate.set()
        settle(face)
        self.assertEqual(self.shown(face), ("fable", "low"))

    def test_race_a_read_older_than_a_save_is_not_published(self):
        """CDX-BRAINPICK4FIX F2: a save began after the read; its older pick is not shown, not even for a moment."""
        service = BrainScript()
        face, read = brain_face(service), service.brain_pick
        gate, entered = threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        service.saved = ("haiku", "")

        def old():
            got = read()
            entered.set()
            gate.wait(30)
            return got
        service.brain_pick = old
        face.openBrain()
        self.assertTrue(entered.wait(30))
        service.brain_pick = lambda: 1 / 0  # the read after the save fails, so what the old one published would stay
        self.assertIsNone(face.chooseBrain("fable", "low"))
        gate.set()
        settle(face)
        self.assertEqual(self.shown(face), ("opus", "high"))

    def test_neg_a_late_answer_of_the_old_connection_is_dropped(self):
        service = BrainScript()
        gate, entered, _ = self.gated(service)
        face = view.FaceView(service, lambda: T0)
        face.setConnection("local", "")
        self.assertTrue(entered.wait(30))
        service.brain_pick = lambda: 1 / 0
        face.setConnection("remote", "192.168.1.20")
        gate.set()
        settle(face).refresh()
        self.assertEqual(settle(face).brain, {})

    def test_a_service_that_comes_up_later_is_read_once(self):
        """The window opened before its service: the first good link reads the choice, no timer and no second read."""
        service = BrainScript(link="unreachable")
        read, service.brain_pick = service.brain_pick, lambda: 1 / 0
        face = brain_face(service, "remote", sorted(view.FaceView._LOOPBACK)[0])
        face.refresh()
        self.assertEqual((face.brain, service.reads), ({}, 0))
        service.link, service.brain_pick = "ok", read
        for _ in range(5):
            face.refresh()
            settle(face)
        self.assertEqual((self.shown(face), service.reads), (("opus", "high"), 1))
        service.link = "unreachable"
        face.refresh()
        service.link = "ok"
        face.refresh()  # the record is there already
        settle(face)
        self.assertEqual((self.shown(face), service.reads), (("opus", "high"), 1))

    def test_every_window_with_an_address_may_choose(self):
        """Setups: Predator local, its own loopback window and (HOSTPACK2, Salih 30 Ara 13:36) a remote one (Nitro)."""
        loop = sorted(view.FaceView._LOOPBACK)[0]
        for mode, address, seen, may in (("local", "", True, True), ("remote", loop, True, True),
                                         ("remote", "192.168.1.20", True, True), ("remote", None, False, False),
                                         (None, None, False, False)):
            with self.subTest(mode=mode, address=address):
                service = BrainScript()
                face = brain_face(service, mode, address)
                self.assertEqual(self.shown(face), ("opus", "high") if seen else (None, None))
                self.assertEqual(bool(face.brain), seen)
                self.assertEqual(bool(face.brain.get("menu")), may)
                self.assertEqual(face.chooseBrain("fable", "low") is None, may)
                self.assertEqual(len(service.sent), int(may))

    def test_neg_lost_link_draws_no_chip(self):
        service = BrainScript()
        face = brain_face(service)
        self.assertTrue(face.brain)
        service.link = "unreachable"
        face.refresh()
        self.assertEqual(face.brain, {})
        self.assertIsNotNone(face.chooseBrain("fable", "low"))
        self.assertEqual(service.sent, [])

    def test_neg_second_choice_while_one_is_in_flight_is_refused(self):
        service, inner = BrainScript(), []
        face = brain_face(service)
        send = service.send

        def nested(d):
            inner.append(face.chooseBrain("haiku", ""))
            return send(d)
        service.send = nested
        self.assertIsNone(face.chooseBrain("fable", "low"))
        settle(face)
        self.assertEqual([r.reason for r in inner], ["brain_busy"])
        self.assertEqual([d["family"] for d in service.sent], ["fable"])
        self.assertEqual((self.shown(face), face.brainNotice), (("fable", "low"), ""))

    def test_choice_is_one_brain_choice_command(self):
        service = BrainScript()
        face = brain_face(service)
        self.assertIsNone(face.chooseBrain("haiku", ""))
        settle(face)
        self.assertEqual(service.sent, [{"name": "brain_choice", "family": "haiku", "effort": ""}])
        self.assertEqual(self.shown(face), ("haiku", ""))

    def test_race_two_windows_show_the_file(self):
        """The other window saved in between: the chip shows what the service has, never this window's own guess."""
        service = BrainScript()
        one, two = brain_face(service), brain_face(service, "remote", sorted(view.FaceView._LOOPBACK)[0])
        self.assertIsNone(one.chooseBrain("fable", "low"))
        self.assertEqual(self.shown(two), ("opus", "high"))
        two.openBrain()
        settle(two)
        self.assertEqual(self.shown(two), ("fable", "low"))
        send = service.send

        def overtaken(d):
            answer = send(d)
            service.saved = ("haiku", "")  # the other window's choice lands right after this one
            return answer
        service.send = overtaken
        self.assertIsNone(one.chooseBrain("opus", "max"))
        settle(one)
        self.assertEqual(self.shown(one), ("haiku", ""))

    def test_a_lost_answer_shows_what_was_saved_once_the_link_is_back(self):
        service = BrainScript()
        face = brain_face(service)
        send = service.send

        def lost(d):
            send(d)
            raise OSError("answer lost")
        service.send = lost
        self.assertEqual(face.chooseBrain("fable", "low").reason, "service")
        settle(face).refresh()
        self.assertEqual(self.shown(face), ("fable", "low"))

    def test_a_refresh_does_not_read_the_choice(self):
        service = BrainScript()
        face = brain_face(service)
        before = service.reads
        face.refresh()
        settle(face)
        self.assertEqual(service.reads, before)

    def test_opening_the_menu_drops_the_old_notice(self):
        face = brain_face(BrainScript())
        face.chooseBrain("sonnet", "high")
        self.assertNotEqual(face.brainNotice, "")
        face.openBrain()
        self.assertEqual(face.brainNotice, "")

    def test_closed_lists_equal_the_brain_modules(self):
        from jarvis import brain_override
        self.assertEqual(view._BRAIN_FAMILIES, tuple(brain_override.FAMILIES))
        self.assertEqual(view._BRAIN_EFFORTS, tuple(brain_override.EFFORT_LADDER))

    def test_the_real_menu_of_a_saved_catalog_is_shown_whole(self):
        import tempfile
        from jarvis import brain_menu
        from tests.test_brain_menu import ROWS, catalog_file
        with tempfile.TemporaryDirectory() as tmp:
            offered = brain_menu.menu(brain_menu.rows(catalog_file(Path(tmp) / "provider-catalog.json", ROWS)))
        self.assertTrue(offered)
        face = brain_face(BrainScript(menu=offered))
        self.assertEqual({r["family"]: tuple(r["efforts"]) for r in face.brain["menu"]},
                         {name: tuple(efforts) or ("",) for name, efforts in offered.items()})


class NitroWordTest(unittest.TestCase):  # NITROWORD1
    def face(self, answer, mode="remote", address="10.0.0.2", sent=None):
        service = StatusService(answer, sent=sent)
        face = view.FaceView(service, Clock())
        face.setConnection(mode, address)
        return face, service

    def hint(self, face):
        return face.notices.get("link", {}).get("text", "")

    def raising(self, *args):
        def answer():
            raise net_client.ServiceUnavailable(*args)
        return answer

    def test_a_newer_view_is_told_as_another_version(self):
        for older, words in (("here", "Bu bilgisayardaki JARVIS daha eski"), ("there", "Predator'daki JARVIS daha eski"),
                             ("", "iki bilgisayarı aynı sürüme getir")):
            with self.subTest(older=older):
                face, _ = self.face(self.raising("wire_version", older))
                self.assertEqual((face.status["word"], face.link), ("Sürüm uyuşmuyor", "unreachable"))
                self.assertIn(words, self.hint(face))

    def test_neg_an_odd_direction_names_no_pc(self):
        for args in (("wire_version",), ("wire_version", None), ("wire_version", "HERE"), ("wire_version", ["here"]),
                     ("wire_version", "here", "x"), ("wire_version", "k" * 32)):
            with self.subTest(args=args):
                face, _ = self.face(self.raising(*args))
                self.assertEqual(self.hint(face), view._VERSION_HINTS[""])

    def test_neg_an_unreachable_predator_has_no_sentence(self):
        for args in (("unreachable",), (), ("status",), (None,), (["unpaired"],), ("UNPAIRED",)):
            with self.subTest(args=args):
                face, _ = self.face(self.raising(*args))
                self.assertEqual((face.status["word"], self.hint(face)), ("Predator'a ulaşılamıyor", ""))
                self.assertNotIn("link", face.notices)  # no empty entry

    def test_the_same_pc_is_never_told_of_two_pcs(self):
        face, _ = self.face(self.raising("wire_version", "here"), address=view.LOCAL_ADDRESS)
        self.assertEqual(self.hint(face), view._SAME_PC_HINT)
        self.assertFalse(face._loopback_down())  # it answered: "Servis çalışmıyor" would be false
        face, _ = self.face(self.raising("unreachable"), address=view.LOCAL_ADDRESS)
        self.assertTrue(face._loopback_down())

    def test_a_removed_window_is_told(self):
        face, service = self.face(lambda: ringed("idle"))
        told = []
        face.statusChanged.connect(lambda: told.append((face.status["word"], self.hint(face))))
        service.answer = lambda: port.Refusal("unpaired")
        face._watch()
        self.assertEqual(told, [("Eşleştirilmedi", view._UNPAIRED_HINT)])
        face._watch()
        self.assertEqual(face.status["word"], "Eşleştirilmedi")  # it stays
        service.answer = lambda: ringed("idle")
        face._watch()
        self.assertEqual((face.status["word"], self.hint(face)), ("Hazır", ""))

    def test_neg_sample_data_is_never_called_unpaired(self):
        face, _ = self.face(lambda: port.Refusal("unpaired"), mode="sample", address="")
        self.assertEqual((face.status["word"], self.hint(face)), ("Örnek veri", ""))

    def test_an_unknown_command_is_told_and_a_good_view_ends_it(self):
        error = net_client.ServiceUnavailable("wire_version", "")
        face, service = self.face(lambda: ringed("idle"))
        service.send = Mock(side_effect=error)
        face.textEdited("selam")
        face.send()
        self.assertEqual((face.status["word"], self.hint(face)), ("Sürüm uyuşmuyor", view._VERSION_HINTS[""]))
        self.assertEqual(face.composer["text"], "selam")
        face.refresh()
        self.assertEqual((face.status["word"], self.hint(face), face.link), ("Hazır", "", "ok"))

    def test_a_command_401_is_told_at_once_with_one_signal(self):  # NITROWORD1FIX F12
        for name, act in (("text", lambda face: (face.textEdited("selam"), face.send())),
                          ("pair_code", lambda face: face.pairCodeRequest())):
            with self.subTest(name=name):
                face, _ = self.face(lambda: ringed("idle"), sent=port.Refusal("unpaired"))
                if name == "pair_code":
                    face.setConnection("remote", view.LOCAL_ADDRESS)
                    face.settingsShown(True)
                self.assertEqual((face.link, self.hint(face)), ("ok", ""))
                told = []
                face.noticesChanged.connect(lambda: told.append((face.status["word"], self.hint(face), face.link)))
                act(face)
                self.assertEqual(told, [("Eşleştirilmedi", view._UNPAIRED_HINT, "unreachable")])
                self.assertEqual(face.lastRefusal, "unpaired")
                face.refresh()
                self.assertEqual((face.status["word"], self.hint(face), face.link), ("Hazır", "", "ok"))

    def test_the_watch_brings_the_link_back_when_the_refusal_ended_with_the_same_view(self):  # NITROWORD1FIX F12
        same = ringed("idle")
        face, _ = self.face(lambda: same, sent=port.Refusal("unpaired"))
        face._watch()  # settled: this view is the last one pulled
        face.textEdited("selam")
        face.send()
        self.assertEqual((face.status["word"], face.link), ("Eşleştirilmedi", "unreachable"))
        face._watch()
        self.assertEqual((face.status["word"], self.hint(face), face.link), ("Hazır", "", "ok"))

    def test_neg_no_other_refusal_takes_the_link_down(self):
        for mode, reason in (("local", "unpaired"), ("sample", "unpaired"), ("remote", "busy"), ("remote", "UNPAIRED")):
            with self.subTest(mode=mode, reason=reason):
                face, _ = self.face(lambda: ringed("idle"), mode=mode, address="", sent=port.Refusal(reason))
                word = face.status["word"]
                face.textEdited("selam")
                face.send()
                self.assertEqual((face.link, self.hint(face), face.status["word"], face.lastRefusal),
                                 ("ok", "", word, reason))

    def test_a_late_answer_keeps_its_own_reason(self):  # NITROWORD1FIX F11
        def late(clock, answer):
            def send(_d):
                clock.t += view.TIMEOUT_SECONDS + 1
                if isinstance(answer, Exception):
                    raise answer
                return answer
            return send
        for answer, word, want in (
                (port.Refusal("unpaired"), "Eşleştirilmedi", view._UNPAIRED_HINT),
                (net_client.ServiceUnavailable("wire_version", ""), "Sürüm uyuşmuyor", view._VERSION_HINTS[""]),
                (net_client.ServiceUnavailable("unreachable"), "Predator'a ulaşılamıyor", ""),
                (port.Refusal("busy"), "Predator'a ulaşılamıyor", ""),
                (port.Command("send_text", "in:pc:1"), "Predator'a ulaşılamıyor", "")):
            with self.subTest(answer=str(answer)[:60]):
                service, clock = StatusService(lambda: ringed("idle")), Clock()
                service.send = late(clock, answer)
                face = view.FaceView(service, clock)
                face.setConnection("remote", "10.0.0.2")
                face.textEdited("selam")
                face.send()
                self.assertEqual((face.status["word"], self.hint(face), face.link), (word, want, "unreachable"))
                self.assertEqual((face.lastRefusal, face.composer["text"]), ("service", "selam"))
                self.assertGreater(clock.t, view.TIMEOUT_SECONDS)

    def test_neg_a_row_named_like_a_notice_key_gets_no_notice(self):  # F13
        rows = [row(eid, "JARVIS", "olmadı", failed=True) for eid in ("link", "dict", "in:pc:9")]
        face = view.FaceView(Script(lambda: vm(*rows)), Clock())
        self.assertEqual(sorted(face.notices), ["in:pc:9"])

    def test_the_form_pairs_over_a_refused_key(self):
        service = StatusService(lambda: port.Refusal("unpaired"))
        calls = []
        service.pair = lambda *args: calls.append(("pair", args))
        service.pair_over = lambda *args: calls.append(("over", args)) or "dev-1"
        face = view.FaceView(service, Clock())
        self.addCleanup(drain)
        face.setConnection("remote", "100.64.0.5")
        for key, text in FIELDS:
            face.pairEdit(key, text)
        face.pairSubmit()
        drain()
        self.assertEqual(calls, [("over", ("100.64.0.5", 48117, "12345678", "Dizüstü"))])
        self.assertEqual(face.pair["status"], "done")

    def test_a_new_direction_alone_is_signalled(self):
        face, service = self.face(self.raising("wire_version", "here"))
        told = []
        face.noticesChanged.connect(lambda: told.append(self.hint(face)))
        service.answer = self.raising("wire_version", "there")
        face._watch()
        self.assertEqual(told, [view._VERSION_HINTS["there"]])

    def test_the_composer_says_the_sentence_and_wraps_it(self):
        from PySide6.QtQml import QQmlEngine, QQmlExpression
        for args, want in ((("wire_version", "here"), view._VERSION_HINTS["here"]),
                           (("unreachable",), "Predator'a ulaşılamıyor")):
            with self.subTest(args=args):
                face, _ = self.face(self.raising(*args))
                warnings = []
                shown = QmlSmokeTest.shown(self, "Composer.qml", face, warnings)
                notice = shown.rootObject().findChild(QObject, "linkNotice")
                self.assertEqual(notice.property("text"), want)
                self.assertLessEqual(notice.property("width"), shown.rootObject().property("width"))
                wraps = QQmlExpression(QQmlEngine.contextForObject(notice), notice, "wrapMode === Text.Wrap").evaluate()[0]
                self.assertIs(wraps, True)  # F16: without it a long sentence runs out of the window
                notice.setProperty("width", 60)
                self.assertGreater(notice.property("lineCount"), 1)
                self.assertEqual(warnings, [])
                shown.close()
                shown.deleteLater()


class OnceService:
    """A service that takes send ids: `rows`/`newer` make the view, `answers` the next sends (default: accepted)."""

    takes_send_id = True

    def __init__(self, *rows):
        self.rows, self.newer, self.answers, self.sent, self.asked = list(rows), 0, [], [], 0
        self.accepted = ()  # NITROONCE1FIX: the receipt, the ids this service says it has accepted (None: tells none)

    def view(self):
        return port.ViewModel(rows=tuple(self.rows), ring="idle", focus_label="", mode="yazili", window="normal",
                              link="ok", newer=self.newer, sent_ids=self.accepted)

    def send(self, d):
        self.sent.append(d)
        answer = self.answers.pop(0) if self.answers else port.validate(d, self.view())
        if isinstance(answer, Exception):
            raise answer
        return answer


class SendIdViewTest(unittest.TestCase):  # NITROONCE1: one id per draft; an arrived message clears its draft
    LOST = net_client.ServiceUnavailable("unreachable")
    OLD = row("in:pc:1", "Salih", "eski")

    def face(self, *rows):
        service = OnceService(*(rows or (self.OLD,)))
        face = view.FaceView(service, Clock())
        face.setConnection("remote", "10.0.0.2")
        return face, service

    def press(self, face, text=None):
        if text is not None:
            face.textEdited(text)
        face.send()

    def lost(self, text="bana hava durumunu söyle", *rows):
        """(face, service) after a send whose answer never came."""
        face, service = self.face(*rows)
        service.answers = [self.LOST]
        self.press(face, text)
        self.assertEqual((face.link, face.lastRefusal, face.composer["text"]), ("unreachable", "service", text))
        return face, service

    def mine(self, text="bana hava durumunu söyle", eid="in:pc:2"):
        return row(eid, "Salih", text)

    def ids(self, service):
        return [d["send_id"] for d in service.sent if d["name"] == "send_text"]

    def taken(self, service, *ids):
        """The service says in its view that it has accepted these sends (default: every one so far)."""
        service.accepted = tuple(dict.fromkeys(ids or self.ids(service)))

    def test_neg_the_same_words_of_an_earlier_send_do_not_clear_a_draft_that_never_arrived(self):  # CDX F1
        face, service = self.face()
        self.press(face, "evet")              # answered, its row is not shown yet
        service.answers = [self.LOST]
        self.press(face, "evet")              # this one never reaches the service
        first, second = self.ids(service)
        service.rows.append(self.mine("evet"))
        self.taken(service, first)
        face.refresh()
        self.assertEqual((face.link, face.composer["text"], first == second), ("ok", "evet", False))
        self.taken(service, first, second)    # only its own id clears it
        face.refresh()
        self.assertEqual(face.composer["text"], "")

    def test_neg_other_words_and_back_is_a_new_draft(self):  # CDX F5
        face, service = self.lost("selam")
        face.refresh()
        face.textEdited("selam!")
        face.textEdited("selam")
        self.assertIsNone(face._lost)
        self.taken(service)
        face.refresh()
        self.assertEqual(face.composer["text"], "selam")
        self.press(face)
        self.assertEqual(len(set(self.ids(service))), 2)

    def test_a_second_press_after_a_lost_answer_sends_the_same_id(self):
        face, service = self.lost()
        face.refresh()
        self.press(face)
        first, second = self.ids(service)
        self.assertRegex(first, r"\A[0-9a-f]{32}\Z")
        self.assertEqual((second, face.composer["text"]), (first, ""))

    def test_a_refused_send_keeps_the_id_too(self):
        face, service = self.face()
        service.answers = [port.Refusal("busy")]
        self.press(face, "selam")
        self.press(face)
        self.assertEqual(len(set(self.ids(service))), 1)

    def test_neg_a_changed_or_a_new_draft_gets_its_own_id(self):
        face, service = self.lost("selam")
        face.refresh()
        self.press(face, "selam!")            # changed text
        self.press(face, "selam!")            # the same words after an accepted send
        service.answers = [self.LOST]
        self.press(face, "tekrar")
        face.refresh()
        face.textEdited("")                   # he gave that draft up
        self.press(face, "tekrar")
        self.assertEqual((len(self.ids(service)), len(set(self.ids(service)))), (5, 5))

    def test_neg_another_service_never_gets_the_old_id(self):
        face, service = self.lost("selam")
        face.setConnection("remote", "10.0.0.3")
        face.refresh()
        self.press(face)
        self.assertEqual(len(set(self.ids(service))), 2)

    def test_neg_a_service_that_takes_no_id_is_sent_none(self):
        for takes in (False, None, 1, "yes"):
            with self.subTest(takes=takes):
                face, service = self.face()
                service.takes_send_id = takes
                self.press(face, "selam")
                self.assertEqual(service.sent, [{"name": "send_text", "text": "selam"}])

    def test_an_arrived_message_clears_its_draft_and_says_nothing(self):
        face, service = self.lost()
        note = row("note:in:pc:2", "JARVIS", "Düşünüyor")
        service.rows += [self.mine("  bana hava durumunu söyle "), note]
        self.taken(service)
        spoken = dict(face.notices)
        face.refresh()
        self.assertEqual((face.composer["text"], face.composer["state"], face.lastRefusal, face.link),
                         ("", "empty", "", "ok"))
        self.assertNotIn("link", face.notices)
        self.assertEqual((spoken, len(service.sent)), ({}, 1))  # nothing went out by itself

    def test_the_first_message_of_an_empty_talk_clears_its_draft_too(self):
        face, service = self.face()
        service.rows = []
        face.refresh()
        service.answers = [self.LOST]
        self.press(face, "selam")
        service.rows = [self.mine("selam")]
        self.taken(service)
        face.refresh()
        self.assertEqual(face.composer["text"], "")

    def test_neg_the_draft_stays_in_doubt(self):
        def paged(face, service):
            self.taken(service)
            service.newer = 2

        def words_only(face, service):
            service.rows.append(self.mine())

        def another_id(face, service):
            service.rows.append(self.mine())
            self.taken(service, "b" * 32)

        def tells_none(face, service):
            service.rows.append(self.mine())
            service.accepted = None

        def genuine(face, service):
            self.taken(service)

        def edited(face, service):
            face.textEdited("bana hava durumunu söyle lütfen")
            self.taken(service)

        def dictating(face, service):
            face._dict = SimpleNamespace(composer_state=lambda: "listening", pull=Mock(), notice=lambda: None)
            self.taken(service)

        def held(act):
            """(face, draft before) once the link is back, `act` ran and this view was looked at."""
            face, service = self.lost()
            face.refresh()
            self.assertEqual((face.link, face._lost is None), ("ok", False))
            act(face, service)
            draft = face._c.text
            face._arrived(service.view())
            return face, draft

        self.assertEqual(held(genuine)[0]._c.text, "")  # the same steps do clear it when nothing is in doubt
        cases = {"no new row": lambda face, service: None,
                 "the same words in a row, no id": words_only, "another id": another_id,
                 "a service that tells no ids": tells_none, "a paged view": paged,
                 "a changed draft": edited, "a dictation runs": dictating}
        for name, act in cases.items():
            with self.subTest(name):
                face, draft = held(act)
                self.assertEqual((face._c.text, face._c.state), (draft, view.composer.TYPING))

    def test_neg_the_same_words_said_before_are_no_arrival(self):
        text = "bana hava durumunu söyle"
        face, service = self.lost(text, self.mine(text, "in:pc:1"))
        face.refresh()
        self.assertEqual((face.link, face.composer["text"]), ("ok", text))

    def test_neg_a_composer_that_may_not_send_keeps_draft_and_id(self):
        face, service = self.lost()
        self.taken(service)
        face._arrived(service.view())  # the link is still away: the composer refuses the step
        self.assertEqual((face._c.text, face._lost is None), ("bana hava durumunu söyle", False))
        service.accepted = ()
        face.refresh()
        self.press(face)
        self.assertEqual(len(set(self.ids(service))), 1)

    def test_two_equal_halves_of_a_long_draft_are_two_sends(self):
        half = "kelime " * 380 + "son."
        face, service = self.face()
        self.press(face, half + " " + half)
        self.press(face)
        self.assertEqual([d["text"] for d in service.sent], [half, half])
        self.assertEqual(len(set(self.ids(service))), 2)

    def test_neg_a_refused_send_or_a_page_command_waits_for_no_row(self):
        face, service = self.face()
        service.answers = [port.Refusal("busy")]
        self.press(face, "selam")
        self.assertIsNone(face._lost)
        for name in view.PAGE_COMMANDS:
            with self.subTest(name):
                face, service = self.lost()
                face.refresh()
                self.assertIsNotNone(face._lost)
                service.answers = [port.Command(name)]
                face._send({"name": name})
                self.assertIsNone(face._lost)

    def test_neg_a_send_from_a_paged_view_is_never_cleared(self):
        face, service = self.face()
        service.newer = 3
        face.refresh()
        service.answers = [self.LOST]
        self.press(face, "selam")
        self.taken(service)
        service.newer = 0
        face.refresh()
        self.assertEqual(face.composer["text"], "selam")

    def test_an_arrived_part_of_a_long_draft_leaves_the_rest(self):
        text = "kelime " * 900
        face, service = self.lost(text)
        head = service.sent[0]["text"]
        self.assertLess(len(head), len(text))
        self.taken(service)
        face.refresh()
        rest = face.composer["text"]
        self.assertTrue(rest and text.endswith(rest))
        self.assertEqual("".join((head + rest).split()), "".join(text.split()))
        self.press(face)
        self.assertEqual((face.composer["text"], len(set(self.ids(service)))), ("", 2))


class AskAgainViewTest(unittest.TestCase):  # NITROONCE1: "Yeniden dene" of a refused window
    def refused(self, mode="remote", reason="unpaired", ask=True, left=None):
        service = StatusService(lambda: port.Refusal(reason))
        service.asked = []
        if ask:
            service.ask_again = lambda: service.asked.append(1)
        if left is not None:
            service.can_ask_again = lambda: left
        face = view.FaceView(service, Clock())
        face.setConnection(mode, "10.0.0.2")
        return face, service

    def test_one_press_is_one_ask_and_the_watch_pulls(self):
        face, service = self.refused()
        link = face.notices["link"]
        self.assertEqual((link["actionLabel"], link["actionId"]), ("Yeniden dene", "retry:link"))
        for n in (1, 2):
            face.noticeAction(link["actionId"])
            self.assertEqual((len(service.asked), face.notice_action_calls), (n, 0))
        service.answer = lambda: ringed("idle")
        face._watch()
        self.assertEqual((face.link, face.status["word"], "link" in face.notices), ("ok", "Hazır", False))
        face.noticeAction("retry:link")  # the link is back: nothing to ask
        self.assertEqual(len(service.asked), 2)

    def test_the_button_of_the_window_asks_and_goes_with_the_offer(self):
        for ask, visible in ((True, True), (False, False)):
            with self.subTest(ask=ask):
                face, service = self.refused(ask=ask)
                warnings = []
                shown = QmlSmokeTest.shown(self, "Composer.qml", face, warnings)
                button = shown.rootObject().findChild(QObject, "linkRetry")
                self.assertIs(button.property("visible"), visible)
                if ask:
                    button.activated.emit()
                    self.assertEqual(len(service.asked), 1)
                    service.answer = lambda: ringed("idle")
                    face._watch()
                    self.assertIs(button.property("visible"), False)
                self.assertEqual(warnings, [])
                shown.close()
                shown.deleteLater()

    def test_neg_no_other_window_offers_or_makes_the_ask(self):
        for name, kwargs in (("local", {"mode": "local"}), ("another reason", {"reason": "busy"}),
                             ("an older service", {"ask": False}), ("no ask is left", {"left": False}),
                             ("an odd word for what is left", {"left": 1})):
            with self.subTest(name):
                face, service = self.refused(**kwargs)
                link = face.notices.get("link", {})
                self.assertEqual((link.get("actionLabel", ""), link.get("actionId", "")), ("", ""))
                face.noticeAction("retry:link")
                self.assertEqual(service.asked, [])
        face, service = self.refused()
        for odd in ("retry:dict", "retry", "RETRY:LINK", None, 1, ["retry:link"]):
            face.noticeAction(odd)
        self.assertEqual(service.asked, [])

    def test_try_again_asks_once_more_after_the_poll_has_stopped(self):
        from tests import test_face_net_client as net  # here, not above: no TestCase rerun
        case = net.ViewPollTests()
        self.addCleanup(case.doCleanups)
        fake, svc, _ = case.stopped()  # the real RemoteService after three refused keys
        face = view.FaceView(svc, Clock())
        face.setConnection("remote", "10.0.0.2")

        def watched():
            for _ in range(3):
                face._watch()
                if svc._thread is not None:
                    svc._thread.join(30)
            return len(fake.seen("/view"))
        self.assertEqual((watched(), face.status["word"]), (3, "Eşleştirilmedi"))  # it does not ask by itself
        face.noticeAction(face.notices["link"]["actionId"])
        self.assertEqual((watched(), face.status["word"]), (4, "Eşleştirilmedi"))
        self.assertNotIn("actionId", {k: v for k, v in face.notices["link"].items() if v})  # CLREV F1: no ask is left
        face.noticeAction("retry:link")
        self.assertEqual(watched(), 4)

    def test_a_locked_address_is_told_the_minutes_in_the_form(self):
        self.addCleanup(drain)
        for reason, part in (("locked:7", "7 dakika bekle, sonra yeniden dene"), ("locked:x", "Eşleştirilemedi.")):
            with self.subTest(reason):
                face = view.FaceView(PairService(port.Refusal(reason)), Clock())
                face.setConnection("remote", "100.64.0.5")
                for key, text in FIELDS:
                    face.pairEdit(key, text)
                face.pairSubmit()
                drain()
                self.assertIn(part, face.pair["message"])


def holo(kind="text", title="a.md", text="Merhaba."):
    return {"kind": kind, "title": title, "text": text}


class CardService:
    """One reply with file chips and the open card; view_open answers `answer` (None opens the card, an exception is raised)."""

    def __init__(self, card=None, answer=None, link="ok", opens=False):
        self.card, self.answer, self.link, self.opens, self.sent = card, answer, link, opens, []

    def view(self):
        reply = port.Row(entry_id="reply:1", kind="text", who=port.WHO["jarvis"], label="Masaüstü", text="merhaba",
                         time="t", chips=tuple(map(out_chip, OUTPUTS)))
        shown = vm(reply, link=self.link, window="reader")
        return port.ViewModel(**{**{s: getattr(shown, s) for s in port.ViewModel.__slots__}, "holo": self.card})

    def send(self, d):
        self.sent.append(d)
        accepted = port.validate(d, self.view())  # like the real service: a Command says yes
        if d["name"] == "view_close":
            self.card = None
        elif d["name"] == "view_open":
            if isinstance(self.answer, Exception):
                self.card = holo() if self.opens else self.card  # opens: the card is there, only the answer is lost
                raise self.answer
            if self.answer is not None:
                return self.answer
            self.card = holo()
        return accepted


class HoloViewTests(unittest.TestCase):
    """E2WIRE1: "Aç" on a .md chip opens the card in this PC's own window; the converter fills what HoloCard.qml reads."""

    setUp = own_views  # UIGC1
    OPEN = {"name": "view_open", "entry_id": "reply:1", "index": 0}

    def face(self, service, mode="local", address=""):
        self.clock = Clock()
        face = view.FaceView(service, self.clock)
        face.setConnection(mode, address)
        face.setOutputReady(True)
        face.refresh()
        self.asked = []
        face.outputOpenRequested.connect(lambda *a: self.asked.append(("open", *a)))
        face.outputSaveRequested.connect(lambda *a: self.asked.append(("save", *a)))
        return face

    def test_neg_only_this_pcs_own_window_shows_or_closes_the_card(self):
        for mode, address in (("remote", "100.64.0.9"), ("remote", "127.0.0.2"), ("remote", None), ("sample", ""), (None, None)):
            with self.subTest(mode=mode, address=address):
                service = CardService(holo())
                face = self.face(service, mode, address)
                self.assertEqual({}, face.holoView)
                self.assertEqual("not_local", face.holoClose().reason)
                face.outputOpen("reply:1", 0)
                self.assertEqual([], [d for d in service.sent if d["name"].startswith("view_")])
                self.assertEqual([("open", "reply:1", 0)], self.asked)

    def test_neg_a_lost_link_shows_no_card(self):
        self.assertEqual({}, self.face(CardService(holo(), link="unreachable")).holoView)

    def test_neg_a_card_of_another_shape_is_not_drawn(self):
        for bad in ([], "x", {}, holo(kind="image"), holo(text=""), holo(text=7), {**holo(), "path": "C:/x"}):
            with self.subTest(card=str(bad)[:80]):
                self.assertEqual({}, view._holo_map(SimpleNamespace(holo=bad), True))
        for not_true in (None, 1, "x"):
            self.assertEqual({}, view._holo_map(SimpleNamespace(holo=holo()), not_true))

    def test_a_table_becomes_rows_and_a_broken_one_stays_text(self):
        def drawn(text):
            return view._holo_map(SimpleNamespace(holo=holo("table", "d.csv", text)), True)
        self.assertEqual({"kind": "table", "title": "d.csv", "rows": [["Ad", "Not"], ["a, b", "1\n2"]]},
                         drawn('Ad,Not\n"a, b","1\n2"\n'))
        for text in ('a,"b', '"a"b,c', ",,\n,"):
            with self.subTest(text=text):
                self.assertEqual({"kind": "text", "title": "d.csv", "text": text}, drawn(text))

    def test_neg_a_big_table_is_cut_and_says_so(self):
        def rows(text):
            return view._holo_map(SimpleNamespace(holo=holo("table", "d.csv", text)), True)["rows"]
        self.assertEqual([["a"]] * 500, rows("a\n" * 500))
        self.assertEqual([["a"]] * 500 + [["… 2 satır daha"]], rows("a\n" * 501 + "\n,\nb\n"))  # blank rows are not counted
        self.assertEqual([["a"] * 50], rows(",".join("a" * 50)))
        self.assertEqual([["a"] * 49 + ["…"]], rows(",".join("a" * 51)))
        self.assertEqual([[""] * 49 + ["…"]], rows("," * 60000 + "x"))  # never an empty card that cannot be closed

    def test_a_card_is_parsed_once_and_a_new_one_again(self):
        import csv
        service = CardService(holo("table", "d.csv", "a,b"))
        with patch("csv.reader", side_effect=csv.reader) as reader:
            face = self.face(service)
            for _ in range(3):
                service.card = dict(service.card)  # a decoded view brings an equal card, not the same one
                face.refresh()
            self.assertEqual((1, [["a", "b"]]), (reader.call_count, face.holoView["rows"]))
            service.card = holo("table", "d.csv", "c")
            face.refresh()
            self.assertEqual((2, [["c"]]), (reader.call_count, face.holoView["rows"]))
            service.link = "unreachable"
            face.refresh()
            self.assertEqual({}, face.holoView)

    def test_the_open_card_and_its_close(self):
        for mode, address in (("local", ""), ("remote", view.LOCAL_ADDRESS)):
            with self.subTest(mode=mode):
                service, changes = CardService(), []
                face = self.face(service, mode, address)
                face.holoViewChanged.connect(lambda f=face, c=changes: c.append(f.holoView))
                self.assertIsNone(face.outputOpen("reply:1", 0))
                face.refresh()
                self.assertEqual({"kind": "text", "title": "a.md", "text": "Merhaba."}, face.holoView)
                self.assertIsNone(face.holoClose())
                face.refresh()
                self.assertEqual([self.OPEN, {"name": "view_close"}], service.sent)
                self.assertEqual([{"kind": "text", "title": "a.md", "text": "Merhaba."}, {}], changes)
                self.assertEqual([], self.asked)  # the shell opened nothing beside the card

    def test_neg_a_second_card_is_said_under_the_row(self):
        face = self.face(CardService(holo(), port.Refusal("already_open")))
        self.assertEqual("already_open", face.outputOpen("reply:1", 0).reason)
        self.assertEqual({"entryId": "reply:1", "index": 0, "text": "Önce açık kartı kapat"}, face.outputNotice)
        self.assertEqual([], self.asked)

    def test_neg_a_lost_answer_never_shows_the_file_twice(self):
        """E2WIRE1RL: no answer says nothing about the card, so the shell opens nothing beside it."""
        shown = {"kind": "text", "title": "a.md", "text": "Merhaba."}
        for mode, address in (("local", ""), ("remote", view.LOCAL_ADDRESS)):
            for opened in (True, False):  # the answer was lost after the card opened, or before
                with self.subTest(mode=mode, opened=opened):
                    service = CardService(answer=OSError("gone"), opens=opened)
                    face = self.face(service, mode, address)
                    self.assertEqual("service", face.outputOpen("reply:1", 0).reason)
                    self.assertEqual([self.OPEN], service.sent)
                    self.assertEqual({"entryId": "reply:1", "index": 0, "text": "Bağlantı yok"}, face.outputNotice)
                    face.refresh()
                    self.assertEqual(shown if opened else {}, face.holoView)
                    service.answer = port.Refusal("already_open") if opened else None  # the user clicks again
                    self.assertEqual(opened, face.outputOpen("reply:1", 0) is not None)
                    face.refresh()
                    self.assertEqual(shown, face.holoView)
                    self.assertEqual([], self.asked)

    def test_neg_a_late_answer_never_shows_the_file_twice(self):
        service = CardService()
        face = self.face(service)
        send = service.send

        def late(d):
            self.clock.t += view.TIMEOUT_SECONDS + 1
            return send(d)
        service.send = late
        self.assertEqual("service", face.outputOpen("reply:1", 0).reason)
        self.assertEqual((holo(), []), (service.card, self.asked))

    def test_any_other_refusal_opens_the_file_as_before(self):
        for reason in ("not_available", "too_large", "not_text", "empty", "unknown_kind", "unreadable"):
            with self.subTest(reason=reason):
                service = CardService(answer=port.Refusal(reason))
                face = self.face(service)
                self.assertIsNone(face.outputOpen("reply:1", 0))
                self.assertEqual([self.OPEN], service.sent)
                self.assertEqual(([("open", "reply:1", 0)], {}), (self.asked, face.outputNotice))

    def test_neg_other_files_and_the_save_button_ask_for_no_card(self):
        service = CardService()
        face = self.face(service)
        for index in (1, 2):  # B.DOCX, c.xlsx
            face.outputOpen("reply:1", index)
        face.outputSave("reply:1", 0)
        self.assertEqual([], service.sent)
        self.assertEqual([("open", "reply:1", 1), ("open", "reply:1", 2), ("save", "reply:1", 0)], self.asked)


class HoloWindowTests(unittest.TestCase):
    """E2WIRE1: the card in the real FaceWindow.qml."""

    def open(self, service):
        from PySide6.QtQml import QQmlApplicationEngine
        from PySide6.QtTest import QTest
        from jarvis.face import shell
        from tests import test_face_full_layout as layout
        self.warnings, self.layout, engine = [], layout, QQmlApplicationEngine()
        engine.warnings.connect(lambda errors: self.warnings.extend(e.toString() for e in errors))
        win, face = shell.build(engine, service, lambda: 0.0, shell.MemoryStore(), [(0, 0, 1280, 800)], 1.0, start="full")

        def close():
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()
            layout._flush()
        self.addCleanup(close)
        win.setProperty("reducedMotion", True)
        face.setConnection("local", "")
        face.setOutputReady(True)
        win.show()
        win.requestActivate()
        self.assertTrue(QTest.qWaitForWindowExposed(win))
        self.assertTrue(layout._wait_for(lambda: not win.property("animating")))
        face.refresh()
        layout._settle(win)
        return win, face

    def item(self, win, name):
        return win.findChild(QObject, name)

    def box(self, item):
        from PySide6.QtCore import QPointF
        at = item.mapToItem(None, QPointF(0, 0))
        return at.x(), at.y(), item.width(), item.height()

    def test_open_escape_and_the_button_close_it_and_the_composer_gets_the_keyboard_back(self):
        from PySide6.QtTest import QTest
        service = CardService()
        win, face = self.open(service)
        composer = self.item(win, "composerText")
        self.assertIsNotNone(composer)
        for how in ("escape", "button"):
            with self.subTest(how=how):
                service.sent.clear()
                composer.forceActiveFocus()
                self.layout._settle(win)
                self.assertTrue(composer.property("activeFocus"))
                self.assertIsNone(self.item(win, "holoCard"))
                self.assertIsNone(face.outputOpen("reply:1", 0))
                face.refresh()
                self.assertTrue(self.layout._wait_for(lambda: self.item(win, "holoCard") is not None))
                self.layout._settle(win)
                self.assertFalse(composer.property("activeFocus"))
                if how == "escape":
                    QTest.keyClick(win, Qt.Key.Key_Escape)
                else:
                    x, y, w, h = self.box(self.item(win, "holoClose"))
                    QTest.mouseClick(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                                     view_point(x + w / 2, y + h / 2))
                self.assertEqual(["view_open", "view_close"], [d["name"] for d in service.sent])
                face.refresh()
                self.assertTrue(self.layout._wait_for(lambda: self.item(win, "holoCard") is None))
                self.layout._settle(win)
                self.assertTrue(composer.property("activeFocus"))
                self.assertEqual("full", win.property("shellState"))  # Escape closed the card only
        self.assertEqual([], self.warnings)

    def test_neg_a_click_on_the_card_reaches_nothing_below_it(self):
        from PySide6.QtTest import QTest
        service = CardService(holo(text="satır\n\n" * 40))
        win, _face = self.open(service)
        card = self.item(win, "holoRoot")
        shield, = [item for item in card.childItems() if item.z() == -1]
        slot = card.parentItem()
        sx, sy, sw, sh = self.box(slot)
        x, y, w, h = self.box(card)
        self.assertTrue(w > 0 and h > 0 and x >= sx and y >= sy and x + w <= sx + sw and y + h <= sy + sh)
        self.assertEqual((x, y, w, h), self.box(shield))
        for button in (Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton):
            QTest.mousePress(win, button, Qt.KeyboardModifier.NoModifier, view_point(x + 3, y + h / 2))
            self.assertTrue(shield.property("pressed"))
            QTest.mouseRelease(win, button, Qt.KeyboardModifier.NoModifier, view_point(x + 3, y + h / 2))
        below = wheel_probe(slot, card)
        turn_wheel(win, view_point(x + 3, y + h / 2))
        self.assertEqual([], below.turns)
        service.card = None
        _face.refresh()
        self.layout._settle(win)
        self.assertFalse(shield.property("visible"))
        turn_wheel(win, view_point(x + 3, y + h / 2))
        self.assertEqual([-120], below.turns)  # the same turn does arrive once the card is gone
        self.assertEqual([], self.warnings)

    def test_the_settings_page_and_the_card_never_stand_in_the_same_place(self):
        """VIEWLAND1: both live in the reading room and both take Escape; the card waits behind the page like the talk."""
        from PySide6.QtTest import QTest
        for when in ("before the page", "under the open page"):
            with self.subTest(card=when):
                service = CardService(holo() if when == "before the page" else None)
                win, face = self.open(service)
                composer, page = self.item(win, "composerText"), self.item(win, "settingsPage")
                composer.forceActiveFocus() if service.card is None else self.item(win, "holoClose").forceActiveFocus()
                win.setProperty("settingsAsk", True)
                self.layout._settle(win)
                service.card = service.card or holo()
                face.refresh()
                self.layout._settle(win)
                card = self.item(win, "holoCard")
                self.assertIsNotNone(card)
                self.assertTrue(page.isVisible())
                self.assertFalse(card.isVisible())
                self.assertFalse(card.property("activeFocus"))  # a card nobody sees gets no key
                self.assertTrue(composer.property("activeFocus"))  # what he types still reaches the bar
                QTest.keyClick(win, Qt.Key.Key_Tab)
                self.assertFalse(self.item(win, "holoClose").property("activeFocus"))
                QTest.keyClick(win, Qt.Key.Key_Escape)  # the page's Escape: the card stays open
                self.layout._settle(win)
                self.assertFalse(win.property("settingsOpen"))
                self.assertEqual([], [d["name"] for d in service.sent])
                self.assertTrue(card.isVisible())
                self.assertTrue(composer.property("activeFocus"))
                x, y, w, h = self.box(self.item(win, "holoClose"))
                QTest.mouseClick(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                                 view_point(x + w / 2, y + h / 2))
                self.assertEqual(["view_close"], [d["name"] for d in service.sent])
                face.refresh()
                self.assertTrue(self.layout._wait_for(lambda: self.item(win, "holoCard") is None))
                self.assertEqual([], self.warnings)


def view_point(x, y):
    from PySide6.QtCore import QPoint
    return QPoint(round(x), round(y))


def wheel_probe(slot, card):
    """An item that lies in the slot directly under the card and keeps the wheel turns that reach it."""
    from PySide6.QtQuick import QQuickItem

    class Probe(QQuickItem):
        def wheelEvent(self, event):
            self.turns.append(event.angleDelta().y())
            event.accept()
    probe = Probe(slot)
    probe.turns = []
    probe.setSize(slot.size())
    probe.setZ(card.z())
    probe.stackBefore(card)
    return probe


def turn_wheel(win, at):
    from PySide6.QtCore import QCoreApplication, QPoint, QPointF
    from PySide6.QtGui import QWheelEvent
    QCoreApplication.sendEvent(win, QWheelEvent(
        QPointF(at), QPointF(win.mapToGlobal(at)), QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False))



class OwnWindowStartTest(unittest.TestCase):
    """OWNWIN1: a remote window shows Başlat only when the service said yes in a good view of an ok link."""

    def face(self, said, mode="remote", can=None, link="ok"):
        shown = port.ViewModel(**{**{s: getattr(vm(), s) for s in port.ViewModel.__slots__}, "can_start": said, "link": link})
        service = Script(lambda: shown)
        if can is not None:
            service.can_start = can  # what a window's own service object claims
        face = view.FaceView(service, Clock())
        face.setConnection(mode, "" if mode == "local" else "127.0.0.1")
        face.refresh()
        return face, service

    def test_the_service_says_yes_for_this_window(self):
        self.assertIs(self.face(True)[0].startAvailable, True)

    def test_neg_only_a_true_of_the_service_counts(self):
        for said in (False, None, 1, "yes", [True]):
            for can in (None, True):
                with self.subTest(said=said, can=can):
                    self.assertIs(self.face(said, can=can)[0].startAvailable, False)

    def test_neg_another_mode_or_a_lost_link_shows_no_start(self):
        for mode, link in (("", "ok"), ("nitro", "ok"), ("remote", "lost")):
            with self.subTest(mode=mode, link=link):
                self.assertIs(self.face(True, mode, link=link)[0].startAvailable, False)
        face, service = self.face(True)
        service.answers[:] = [lambda: None]
        face.refresh()
        self.assertIs(face.startAvailable, False)

    def test_the_in_process_window_still_asks_its_own_service(self):
        self.assertIs(self.face(False, "local", can=True)[0].startAvailable, True)
        self.assertIs(self.face(True, "local")[0].startAvailable, False)


class FakeShot:
    """A grabToImage result whose answer comes when the test says so."""

    def __init__(self, side=10, name="u"):
        self.side, self.name, self.calls = side, name, []
        self.ready = SimpleNamespace(connect=self.calls.append)

    def image(self):
        return SimpleNamespace(name=self.name, isNull=lambda: not self.side, width=lambda: self.side, height=lambda: 5)

    def url(self):
        return SimpleNamespace(toString=lambda: "itemgrabber:" + self.name)

    def come(self):
        for call in self.calls:
            call()


class FakeItem:
    def __init__(self, shot, wide=100, high=50):
        self.shot, self.size, self.asked = shot, (wide, high), []

    def width(self):
        return self.size[0]

    def height(self):
        return self.size[1]

    def grabToImage(self, size):
        self.asked.append((size.width(), size.height()))
        return self.shot


class StillStateTests(unittest.TestCase):
    """ASIMAGE2: which shown blocks are still pictures, and every way back to the live block."""

    TABLE = "| a | b |\n|---|---|\n| 1 | 2 |"

    def face(self, *views):
        views = views or (vm(row(1, text=self.TABLE), row(2, text="x\n\n" + self.TABLE, as_picture=True)),)
        face = view.FaceView(port.FakeService(views=list(views)), Clock())
        self.made = []
        face.stillMade.connect(lambda entry, index: self.made.append((entry, index)))
        return face

    def grabbed(self, face, name="u", side=10, come=True, key=("2", 1), column=700.0):
        shot = FakeShot(side, name)
        item = FakeItem(shot)
        face.stillGrab(*key, item, 1.0, column)
        if come:
            shot.come()
        return shot, item

    def test_only_the_tables_and_charts_of_that_row_are_wanted(self):
        face = self.face()
        self.assertEqual([[b.get("asPicture") for b in r["blocks"]] for r in face.rows.rows], [[None], [None, True]])
        self.assertNotIn("asPicture", face.rows.rows[0]["blocks"][0])
        wanted = [face.stillOf(*key)["wanted"] for key in (("1", 0), ("2", 0), ("2", 1), ("2", 2), ("9", 0), ("2", -1))]
        self.assertEqual(wanted, [False, False, True, False, False, False])

    def test_a_made_still_is_shown(self):
        face = self.face()
        self.assertEqual(face.stillOf("2", 1)["url"], "")
        _shot, item = self.grabbed(face)
        self.assertEqual(item.asked, [(200, 100)])
        self.assertEqual(face.stillOf("2", 1), {"wanted": True, "url": "itemgrabber:u", "wide": 700.0,
                                                "grain": view.FaceView.PICTURE_SCALE})
        self.assertEqual(self.made, [("2", 1)])

    def test_neg_a_block_nobody_asked_for_is_not_drawn(self):
        face = self.face()
        for key in (("1", 0), ("2", 0), ("9", 0)):
            self.assertEqual(self.grabbed(face, key=key)[1].asked, [])
        self.assertEqual((face._stills, face._still_jobs, face._live, self.made), ({}, {}, {}, []))

    def test_neg_an_older_drawing_never_replaces_a_newer_one(self):
        face = self.face()
        old, _item = self.grabbed(face, "old", come=False)
        self.grabbed(face, "new")
        old.come()
        self.assertEqual(face.stillOf("2", 1)["url"], "itemgrabber:new")
        face = self.face()
        old, _item = self.grabbed(face, "old", come=False)
        new, _item = self.grabbed(face, "new", come=False)
        old.come()  # the newer drawing is not ready: nothing is kept and nothing is said
        self.assertEqual((face._stills, self.made, list(face._still_jobs)), ({}, [], [("2", 1)]))
        new.come()
        self.assertEqual((face.stillOf("2", 1)["url"], self.made), ("itemgrabber:new", [("2", 1)]))

    def test_neg_a_picture_that_is_not_there_leaves_the_live_block(self):
        big = view.FaceView.PICTURE_SIDE
        for name, side, size in (("null", 0, (100, 50)), ("too large pixels", big + 1, (100, 50)),
                                 ("too large item", 10, (big, 50)), ("not drawn", None, (100, 50))):
            with self.subTest(name):
                face = self.face()
                shot = None if side is None else FakeShot(side)
                item = FakeItem(shot, *size)
                face.stillGrab("2", 1, item, 1.0, 700.0)
                if shot is not None:
                    shot.come()
                self.assertEqual(item.asked, [] if name == "too large item" else [(200, 100)])
                self.assertFalse(face.stillOf("2", 1)["wanted"])
                self.assertEqual((face._stills, self.made), ({}, [("2", 1)]))

    def test_live_again_ends_the_still_and_the_running_drawing(self):
        face = self.face()
        self.grabbed(face)
        late, _item = self.grabbed(face, "late", come=False)
        face.showLive("2", 1)
        late.come()
        self.assertFalse(face.stillOf("2", 1)["wanted"])
        self.assertEqual(face.stillOf("2", 1)["url"], "")
        self.assertEqual(self.made, [("2", 1), ("2", 1)])

    def test_the_oldest_still_goes_back_to_live(self):
        most = view.FaceView.STILLS
        self.assertEqual(most, 24)
        face = self.face(vm(*(row(n, text=self.TABLE, as_picture=True) for n in range(1, most + 2))))
        keys = [(str(n), 0) for n in range(1, most + 2)]
        for key in (*keys[:most], keys[0]):           # the first one again: no new one, and now the newest
            self.grabbed(face, key=key)
        self.assertEqual((len(face._stills), face._live), (most, {}))
        self.made.clear()
        held = []
        face.stillMade.connect(lambda *_key: held.append(len(face._stills)))
        self.grabbed(face, key=keys[most])
        self.assertEqual(self.made, [keys[1], keys[most]])      # the oldest is let go before the new one is news
        self.assertEqual(held, [most, most])
        self.assertEqual([k for k in keys if not face.stillOf(*k)["wanted"]], [keys[1]])
        self.assertEqual(sorted(face._stills), sorted(k for k in keys if k != keys[1]))

    def test_neg_who_hears_of_a_released_still_finds_the_cap_kept(self):
        most = view.FaceView.STILLS
        keys = [(str(n), 0) for n in range(1, most + 3)]
        for name in ("another arrives", "the new one goes live"):
            with self.subTest(name):
                face = self.face(vm(*(row(n, text=self.TABLE, as_picture=True) for n in range(1, most + 3))))
                for key in keys[:most]:
                    self.grabbed(face, key=key)
                again, _item = self.grabbed(face, "again", come=False, key=keys[0])   # the oldest is being drawn anew
                late, _item = self.grabbed(face, "late", come=False, key=keys[most + 1])
                held = []

                def heard(*key):
                    held.append(len(face._stills))
                    if key == keys[0] and len(held) == 1:
                        late.come() if name == "another arrives" else face.showLive(*keys[most])
                face.stillMade.connect(heard)
                self.grabbed(face, key=keys[most])
                again.come()
                self.assertLessEqual(max(held), most)
                self.assertNotIn(keys[0], [*face._stills])            # its late drawing does not bring it back
                self.assertEqual(set(face._stills) & set(face._live), set())
                self.assertEqual(keys[most] in face._stills, name == "another arrives")

    def test_neg_live_for_a_block_that_is_not_there_is_nothing(self):
        face = self.face()
        for key in (("9", 0), ("2", 7), ("2", -1)):
            face.showLive(*key)
        self.assertEqual((face._live, self.made), ({}, []))

    def test_neg_live_again_for_a_live_block_is_no_news(self):
        face = self.face()
        self.grabbed(face)
        self.made.clear()
        face.showLive("2", 1)
        face.showLive("2", 1)
        self.assertEqual(self.made, [("2", 1)])

    def test_neg_another_table_at_the_same_place_is_not_held_live(self):
        first = vm(row(2, text=self.TABLE, as_picture=True))
        for name, text in (("another", self.TABLE.replace("1", "7")), ("grown", self.TABLE + "\n| 3 | 4 |"),
                           ("moved", "x\n\n" + self.TABLE)):
            with self.subTest(name):
                face = self.face(first, first, vm(row(2, text=text, as_picture=True)))
                face.showLive("2", 0)
                face.refresh()
                self.assertFalse(face.stillOf("2", 0)["wanted"])     # the same table stays live
                face.refresh()
                self.assertEqual(face._live, {})
                key = ("2", 1 if name == "moved" else 0)
                self.assertTrue(face.stillOf(*key)["wanted"])
                self.grabbed(face, key=key)
                self.assertEqual(face.stillOf(*key)["url"], "itemgrabber:u")

    def test_a_block_that_changed_or_left_takes_its_still_along(self):
        first = vm(row(2, text=self.TABLE, as_picture=True))
        grown = vm(row(2, text=self.TABLE + "\n| 3 | 4 |", as_picture=True))
        for after in (grown, vm(row(3))):
            for come in (True, False):
                with self.subTest(rows=after.rows[0].entry_id, come=come):
                    face = self.face(first, first, after)
                    shot, _item = self.grabbed(face, key=("2", 0), come=come)
                    face.refresh()
                    self.assertEqual(len(face._stills) + len(face._still_jobs), 1)   # the same block keeps it
                    face.refresh()
                    self.assertEqual((face._stills, face._still_jobs), ({}, {}))
                    shot.come()
                    self.assertEqual(face._stills, {})

    def test_live_is_kept_while_the_row_is_shown_and_forgotten_with_it(self):
        first, there = vm(row(2, text=self.TABLE, as_picture=True)), row(2, text=self.TABLE, as_picture=True)
        face = self.face(first, vm(there, row(3)), vm(row(3)), vm(there, row(3)))
        face.showLive("2", 0)
        face.refresh()
        self.assertFalse(face.stillOf("2", 0)["wanted"])
        face.refresh()
        self.assertEqual(face._live, {})
        face.refresh()
        self.assertTrue(face.stillOf("2", 0)["wanted"])


if __name__ == "__main__":
    unittest.main()
