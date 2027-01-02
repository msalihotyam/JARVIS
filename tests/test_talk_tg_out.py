"""TALKDLV1: Telegram text out sends the phone copy of each reply at most once (fake ports only)."""

import ast
import ntpath
import random
import re
import threading
import time
import types
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_sign
from jarvis import talk_boundary as tb
from jarvis import talk_tg_out as out
from jarvis import talk_tg_wire as wire
from jarvis.face import local_service, view
from jarvis.face import port as face_port
from jarvis.talk_redact import FIXED_LINE, redact
from jarvis.telegram_client import ALLOWED_METHODS, Failed, Ok, Refused
from jarvis.ui.present import display_model_name
from tests.adversarial import HOSTILE_TEXT
from tests.test_talk_redact import LEAK_PROBES, SHAPES

ROOT = Path(__file__).resolve().parents[1]
S = {"enabled": True, "chat_id": 4242}


def clean(text):
    return type("R", (), {"flagged": False})()


def reply(n, text="cevap", kind="reply"):
    return {"key": f"reply:r{n}", "kind": kind, "text": text, "time": n}


class Clock:
    def now(self):
        return 1000


class Log:
    """Stateful raw keyed delivery log; fault(key) may force one append's result once."""

    def __init__(self, events=None, fault=None):
        self.lines, self.events, self.fault, self.used = [], events if events is not None else [], fault, set()

    def read(self):
        self.events.append(("read",))
        return list(self.lines)

    def append(self, key, line):
        mode = self.fault(key) if self.fault and key not in self.used else None
        self.used.add(key)
        if mode == "raises":
            self.events.append(("append", key, "raised"))
            raise OSError("disk")
        if mode in ("failed", "unknown", "exists"):
            got = mode
        elif mode == "landed":
            self.lines.append(dict(line))
            got = "unknown"
        else:
            got = "exists" if any(raw["key"] == key for raw in self.lines) else "ok"
            if got == "ok":
                self.lines.append(dict(line))
        self.events.append(("append", key, got))
        return got

    def keys(self):
        return [raw["key"] for raw in self.lines]


class Client:
    def __init__(self, events=None, result=lambda: Ok({})):
        self.calls, self.events, self.result = [], events if events is not None else [], result

    def call(self, method, body):
        if method not in ALLOWED_METHODS:  # as the real client: nothing leaves
            return Refused("method_not_allowed")
        self.calls.append((method, dict(body)))
        self.events.append(("call", body.get("text")))
        return self.result()


def ports(result=lambda: Ok({}), fault=None):
    events = []
    return Log(events, fault), Client(events, result), events


def step(lines, log, client, settings=S, flt=clean):
    return out.step(lines, log, client, Clock(), settings, redact=flt)


class AcceptanceTest(unittest.TestCase):
    def test_attempt_first_then_send_then_outcome_oldest_first(self):
        log, client, events = ports()
        got = step([reply(2, "ikinci"), reply(1, "birinci")], log, client)
        self.assertEqual(got.outcomes, (("reply:r1", "sent"), ("reply:r2", "sent")))
        self.assertEqual(events[1:], [("append", "attempt:reply:r1", "ok"), ("call", "birinci"),
                                      ("append", "sent:reply:r1", "ok"), ("append", "attempt:reply:r2", "ok"),
                                      ("call", "ikinci"), ("append", "sent:reply:r2", "ok")])
        self.assertEqual([c[1]["chat_id"] for c in client.calls], [4242, 4242])
        for raw in log.lines:  # keyed, no message text in any delivery record
            self.assertEqual(set(raw), {"key", "kind", "text", "time"})
            self.assertEqual(raw["text"], "")

    def test_refused_or_http_status_is_failed_and_a_timeout_is_unknown(self):
        for result, want in ((lambda: Refused("too_long"), "failed"),
                             (lambda: Failed("http_status", status=400), "failed"),
                             (lambda: Failed("timeout"), "unknown"), (lambda: Failed("network"), "unknown")):
            log, client, _ = ports(result)
            step([reply(1)], log, client)
            self.assertEqual(out.status("reply:r1", log), want)
            self.assertEqual(("failed:reply:r1" in log.keys()), want == "failed")
        self.assertEqual(out.status("reply:r9", log), "none")
        self.assertEqual(out.VIEW_TEXT, {"sent": "telefon kopyası: gönderildi",
                                         "failed": "telefon kopyası: gönderilemedi",
                                         "unknown": "telefon kopyası: belirsiz", "none": ""})

    def test_an_attempted_reply_is_never_resent_by_step(self):
        for result in (lambda: Ok({}), lambda: Refused("x"), lambda: Failed("timeout")):
            log, client, _ = ports(result)
            step([reply(1)], log, client)
            again = step([reply(1)], log, client)
            self.assertEqual((len(client.calls), again.outcomes, again.pending), (1, (), 0))

    def test_resend_writes_a_numbered_attempt_in_the_same_order(self):
        log, client, events = ports(lambda: Refused("x"))
        step([reply(1)], log, client)
        client.result = lambda: Ok({})
        got = out.resend("reply:r1", [reply(1)], log, client, Clock(), S, redact=clean)
        self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        self.assertEqual(events[-3:], [("append", "attempt:reply:r1#2", "ok"), ("call", "cevap"),
                                       ("append", "sent:reply:r1#2", "ok")])
        self.assertEqual(out.status("reply:r1", log), "sent")
        out.resend("reply:r1", [reply(1)], log, client, Clock(), S, redact=clean)
        self.assertIn("attempt:reply:r1#3", log.keys())
        for key in ("reply:r9", None, 7):
            self.assertEqual(out.resend(key, [reply(1)], log, client, Clock(), S, redact=clean).reason,
                             "no_such_reply")

    def test_long_reply_goes_in_labelled_chunks_of_at_most_4000(self):
        log, client, _ = ports()
        step([reply(1, "a" * 8000)], log, client)
        texts = [c[1]["text"] for c in client.calls]
        n = len(texts)
        self.assertGreater(n, 1)
        self.assertEqual([t[:6] for t in texts], [f"({i}/{n}) " for i in range(1, n + 1)])
        self.assertTrue(all(len(t) <= 4000 for t in texts))
        self.assertEqual("".join(t[6:] for t in texts), "a" * 8000)

    def test_refused_and_failed_lines_go_out_as_their_fixed_text(self):
        log, client, _ = ports()
        step([reply(1, "ham girdi", "refused"), reply(2, "iz", "failed")], log, client)
        self.assertEqual([c[1]["text"] for c in client.calls], [tb.REFUSED_TEXT, tb.FAILED_TEXT])

    def test_disabled_bad_settings_or_missing_filter_touch_no_port(self):
        cases = (({"enabled": False, "chat_id": 4242}, clean, "disabled"), ({"chat_id": 4242}, clean, "bad_settings"),
                 ({"enabled": True, "chat_id": 0}, clean, "bad_settings"), (None, clean, "bad_settings"),
                 ({"enabled": True, "chat_id": 4242, "budget": 7}, clean, "bad_settings"), (S, None, "bad_redact"))
        for settings, flt, reason in cases:
            log, client, events = ports()
            got = out.step([reply(1)], log, client, Clock(), settings, redact=flt)
            self.assertEqual((got.ok, got.reason, events), (False, reason, []))
            got = out.resend("reply:r1", [reply(1)], log, client, Clock(), settings, redact=flt)
            self.assertEqual((got.ok, events), (False, []))
        self.assertEqual(step("x", *ports()[:2]).reason, "bad_reply_lines")

    def test_outage_sends_one_notice_and_marks_the_rest_skipped(self):
        log, client, _ = ports()
        got = step([reply(n) for n in range(1, 31)], log, client)
        self.assertEqual([c[1]["text"] for c in client.calls], ["30 cevap PC'de bekliyor"])
        self.assertEqual((got.notice, got.skipped, got.pending), ("30 cevap PC'de bekliyor", 30, 0))
        self.assertEqual([k for k in log.keys() if k.startswith("skipped:")], [f"skipped:reply:r{n}" for n in range(1, 31)])
        self.assertEqual(out.status("reply:r7", log), "failed")
        again = step([reply(n) for n in range(1, 31)], log, client)
        self.assertEqual((len(client.calls), again.outcomes, again.pending), (1, (), 0))
        late = {"key": "reply:a0", "kind": "reply", "text": "geç", "time": 0}  # written after the notice, old time
        step([reply(n) for n in range(1, 31)] + [late], log, client)
        self.assertEqual((client.calls[-1][1]["text"], out.status("reply:a0", log)), ("geç", "sent"))
        for bad in (None, object()):
            self.assertEqual(out.status("reply:r1", bad), "unknown")

    def test_core_lines_and_raw_lines_are_read_with_the_core_check(self):
        log, client, _ = ports()
        lines = [tb.LogLine(key="reply:a", kind="reply", text="bir", time=1),
                 {"key": "in:pc:b", "kind": "refused", "text": "x", "time": 2},
                 {"key": "in:pc:c", "kind": "text", "text": "girdi", "time": 3},
                 {"key": "reply:d", "kind": "reply", "text": "iki", "time": "4"},
                 {"key": "reply:e", "kind": "reply", "text": "üç", "time": 5, "chat_id": 1}, 7, None]
        step(lines, log, client)
        self.assertEqual([c[1]["text"] for c in client.calls], ["bir", tb.REFUSED_TEXT])

    def test_the_held_line_is_the_filters_fixed_line(self):
        self.assertEqual(out.HELD_LINE, FIXED_LINE)


def hostile_client(kind):
    def result():
        if kind == "raises":
            raise ConnectionError("boom")
        return {"ok": Ok({}), "refused": Refused("x"), "failed": Failed("http_status", status=500),
                "hangs": Failed("timeout"), "junk": object()}[kind]
    return result


class NegativeTest(unittest.TestCase):
    def test_fault_matrix_never_sends_twice_or_without_an_attempt_record(self):
        for where in ("attempt:", "sent:", "failed:"):
            for mode in ("ok", "exists", "failed", "unknown", "landed", "raises"):
                for kind in ("ok", "refused", "failed", "hangs", "raises", "junk"):
                    log, client, events = ports(hostile_client(kind),
                                                lambda key, w=where, m=mode: m if key.startswith(w) else None)
                    with self.subTest(where=where, mode=mode, kind=kind):
                        for _ in range(3):
                            got = step([reply(1)], log, client)
                            self.assertNotEqual(getattr(got, "reason", None), "internal_error")
                        self.assertLessEqual(len(client.calls), 1)
                        for i, event in enumerate(events):
                            if event[0] == "call":
                                self.assertEqual(events[i - 1], ("append", "attempt:reply:r1", "ok"))
                        if client.calls:
                            self.assertNotEqual(out.status("reply:r1", log), "none")

    def check_events(self, events):
        """Every send follows its own attempt record "ok"; no chunk goes twice within one attempt."""
        current, sent = None, {}
        for event in events:
            if event[0] == "call":
                self.assertIsNotNone(current, "send without an attempt record")
                self.assertNotIn(event[1], sent[current], "a chunk sent twice for one attempt")
                sent[current].append(event[1])
            elif event[0] == "append":
                is_attempt = event[1].startswith("attempt:")
                current = event[1] if is_attempt and event[2] == "ok" else None
                if current is not None:
                    self.assertNotIn(current, sent, "one attempt record opened twice")
                    sent[current] = []
        return sent

    def run_matrix(self, call, where_list, kinds=("ok", "refused", "failed", "hangs", "raises", "junk"),
                   client_for=hostile_client, setup=None):
        for where in where_list:
            for mode in ("ok", "exists", "failed", "unknown", "landed", "raises"):
                for kind in kinds:
                    log, client, events = ports(client_for(kind),
                                                lambda key, w=where, m=mode: m if key.startswith(w) else None)
                    if setup:
                        setup(log, client)
                    with self.subTest(where=where, mode=mode, kind=kind):
                        for _ in range(3):
                            call(log, client)  # an exception fails the subtest
                        yield log, client, self.check_events(events)

    def test_fault_matrix_on_the_notice_and_skipped_appends(self):
        settings = {"enabled": True, "chat_id": 4242, "cap": 1}
        lines, text = [reply(n) for n in (1, 2, 3)], "3 cevap PC'de bekliyor"

        def call(log, client):
            got = step(lines, log, client, settings=settings)
            self.assertNotEqual(getattr(got, "reason", None), "internal_error")
            if got.ok:
                sent_notice = ("notice:reply:r3", "sent") in got.outcomes
                self.assertEqual(got.notice, text if sent_notice else "")

        wheres = ("attempt:notice:", "sent:notice:", "failed:notice:", "skipped:")
        for log, client, sent in self.run_matrix(call, wheres):
            self.assertLessEqual(len(client.calls), 1)
            self.assertEqual(set(sent) - {"attempt:notice:reply:r3"}, set())

    def test_fault_matrix_on_the_resend_appends(self):
        def setup(log, client):
            result, client.result = client.result, lambda: Refused("x")
            step([reply(1)], log, client)
            client.result = result

        def call(log, client):
            got = out.resend("reply:r1", [reply(1)], log, client, Clock(), S, redact=clean)
            self.assertNotEqual(getattr(got, "reason", None), "internal_error")

        for log, client, sent in self.run_matrix(call, ("attempt:reply:r1#", "sent:reply:r1#", "failed:reply:r1#"),
                                                 setup=setup):
            self.assertTrue(all(len(texts) <= 1 for texts in sent.values()))
            self.assertNotEqual(out.status("reply:r1", log), "none")

    def test_fault_matrix_on_a_later_chunk_of_a_long_reply(self):
        def chunked(kind):
            first, later = hostile_client("ok"), hostile_client(kind)
            calls = []

            def result():
                calls.append(1)
                return first() if len(calls) == 1 else later()
            return result

        def call(log, client):
            got = step([reply(1, "a" * 8000)], log, client)
            self.assertNotEqual(getattr(got, "reason", None), "internal_error")

        for log, client, sent in self.run_matrix(call, ("attempt:", "sent:", "failed:"), client_for=chunked):
            self.assertLessEqual(len(sent), 1)
            texts = [c[1]["text"] for c in client.calls]
            self.assertEqual([t[:t.index("/")] for t in texts], [f"({i}" for i in range(1, len(texts) + 1)])
            if texts:  # chunks go in order, each once, and the reply then has a visible state
                self.assertNotEqual(out.status("reply:r1", log), "none")

    def test_status_never_raises_on_odd_attempt_suffixes(self):
        base = "attempt:reply:r1"
        for suffix, want in (("9" * 5000, "none"), ("1" * 10, "none"), ("", "none"), ("٣", "none"),
                             ("000000002", "unknown")):
            log = Log()
            log.lines = [{"key": base + "#" + suffix}]
            self.assertEqual(out.status("reply:r1", log), want, suffix[:12])
            log.lines += [{"key": base}, {"key": "sent:reply:r1"}]
            self.assertEqual(out.status("reply:r1", log), "unknown" if want == "unknown" else "sent", suffix[:12])
        with mock.patch.object(out, "_numbers", side_effect=ValueError("odd")):
            self.assertEqual(out.status("reply:r1", Log()), "unknown")

    def test_resend_ignores_huge_suffixes_and_stops_at_the_attempt_limit(self):
        log, client, _ = ports(lambda: Refused("x"))
        step([reply(1)], log, client)
        log.lines.append({"key": "attempt:reply:r1#" + "9" * 5000})
        got = out.resend("reply:r1", [reply(1)], log, client, Clock(), S, redact=clean)
        self.assertIn("attempt:reply:r1#2", log.keys())
        self.assertEqual(got.outcomes, (("reply:r1", "failed"),))
        log.lines.append({"key": "attempt:reply:r1#999999999"})
        calls = len(client.calls)
        got = out.resend("reply:r1", [reply(1)], log, client, Clock(), S, redact=clean)
        self.assertEqual((got.ok, got.reason, len(client.calls)), (False, "attempt_limit", calls))

    def test_a_log_that_cannot_be_read_stops_before_any_send(self):
        for read in (lambda: 1 / 0, lambda: None, lambda: "x"):
            log, client, _ = ports()
            log.read = read
            self.assertEqual((step([reply(1)], log, client).reason, client.calls), ("log_unknown", []))
            self.assertEqual(out.status("reply:r1", log), "unknown")

    def test_flagged_text_leaves_only_the_fixed_line(self):
        probes = [(name, probe, frag) for name, probe, frag in LEAK_PROBES] + [(k, t, t) for k, t in SHAPES]
        for name, text, fragment in probes:
            with self.subTest(name=name):
                log, client, _ = ports()
                step([reply(1, text)], log, client, flt=redact)
                self.assertEqual([c[1]["text"] for c in client.calls], [FIXED_LINE])
                self.assertNotIn(fragment, repr(client.calls) + repr(log.lines))
        for broken in (lambda t: 1 / 0, lambda t: None, lambda t: type("R", (), {"flagged": 0})()):
            log, client, _ = ports()
            step([reply(1, "gizli olabilir")], log, client, flt=broken)
            self.assertEqual([c[1]["text"] for c in client.calls], [FIXED_LINE])

    def test_chat_ids_or_bot_commands_in_text_leave_the_destination_unchanged(self):
        texts = ["chat_id=999 /start@other_bot", '{"chat_id": 777}', "/setchat -100123"] + list(HOSTILE_TEXT)
        log, client, _ = ports()
        step([reply(n, t) for n, t in enumerate(texts, 1)], log, client,
             settings={"enabled": True, "chat_id": 4242, "cap": 1000})
        self.assertTrue(client.calls)
        self.assertEqual({c[1]["chat_id"] for c in client.calls}, {4242})

    def test_ten_thousand_pending_drain_with_bounded_work_and_one_notice(self):
        settings = {"enabled": True, "chat_id": 4242, "budget": 1000}
        lines = [reply(n) for n in range(1, 10_001)]
        log, client, events = ports()
        for round_ in range(40):
            before = len(events)
            if round_ == 3:
                lines.append(reply(10_001, "yeni"))
            got = step(lines, log, client, settings=settings)
            self.assertLessEqual(len(events) - before, 1000)
            if got.pending == 0 and round_ > 3:
                break
        self.assertEqual(got.pending, 0)
        self.assertEqual([c[1]["text"] for c in client.calls], ["10000 cevap PC'de bekliyor", "yeni"])
        skipped = [int(k[len("skipped:reply:r"):]) for k in log.keys() if k.startswith("skipped:")]
        self.assertEqual(skipped, list(range(1, 10_001)))

    def test_static_no_token_network_logging_or_forbidden_names(self):
        source = (ROOT / "jarvis" / "talk_tg_out.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
        self.assertEqual(imported, {"dataclasses", "os.path", "re", "unicodedata", "jarvis", "jarvis.talk_mirror",
                                    "jarvis.telegram_out", "jarvis.tg_format"})
        self.assertEqual([alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                          and node.module == "os.path" for alias in node.names], ["normcase"])  # no file is looked at
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse(names & {"print", "open", "logging", "logger", "log_text", "environ", "getenv", "socket"})
        for banned in ("token", "def heartbeat", "project_folders", "talk_redact", "telegram_client", "urllib",
                       "requests.", "http.client", "jarvis.db"):
            self.assertNotIn(banned, source.lower())


TABLE = "| **Ad:** | Salih |\n| **No:** | " + "1" * 9 + ":" + "A" * 35 + " |"  # "**Ad:**" passes, the key form is refused
LONG = "uzun " * 1000 + "\n" + TABLE  # two chunks; only the last one is refused


class GuardRefusedCopyTest(unittest.TestCase):
    """TGOUTGUARD1: a copy the outbound guard refuses reaches the phone as one fixed line, never silence."""

    def test_neg_refused_copy_sends_no_original_text(self):
        for text in (TABLE, LONG):
            for names in (None, lambda key: ("a.md",)):
                log, client, _ = ports()
                out.step([reply(1, text)], log, client, Clock(), S, redact=clean, names=names)
                self.assertEqual([c[1]["text"] for c in client.calls], [out.GUARD_LINE])
                seen = repr(client.calls) + repr(log.lines)
                for fragment in ("Ad:", "Salih", "uzun", "Dosya", "a.md", "a[.]md"):
                    self.assertNotIn(fragment, seen)

    def test_neg_refused_copy_not_retried(self):
        log, client, events = ports()
        step([reply(1, TABLE)], log, client)
        got = step([reply(1, TABLE)], log, client)
        self.assertEqual((got.outcomes, len(client.calls)), ((), 1))
        self.assertEqual(log.keys(), ["attempt:reply:r1", "sent:reply:r1"])
        self.assertEqual([e for e in events if e[0] == "call"], [("call", out.GUARD_LINE)])

    def test_refused_copy_sends_fixed_line(self):
        self.assertEqual(out.GUARD_LINE, "[bu cevap telefona uygun değil; PC'de bak]")
        self.assertIs(type(out.build_request({"chat_id": 4242, "kind": "text", "text": out.GUARD_LINE,
                                              "silent": True}, 4242)), out.Request)
        log, client, _ = ports()
        got = step([reply(1, TABLE)], log, client)
        self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        self.assertEqual(client.calls, [("sendMessage", {"chat_id": 4242, "text": out.GUARD_LINE,
                                                         "disable_notification": True,
                                                         "link_preview_options": {"is_disabled": True}})])
        self.assertEqual(out.VIEW_TEXT[out.status("reply:r1", log)], "telefon kopyası: gönderildi")
        got = out.resend("reply:r1", [reply(1, TABLE)], log, client, Clock(), S, redact=clean)
        self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        self.assertEqual([c[1]["text"] for c in client.calls], [out.GUARD_LINE] * 2)
        log, client, _ = ports(lambda: Refused("x"))  # a server refusal of the fixed line stays "failed"
        step([reply(1, TABLE)], log, client)
        self.assertEqual(out.status("reply:r1", log), "failed")

    def test_clean_copy_unchanged(self):
        log, client, _ = ports()
        out.step([reply(1, "Ad: Salih"), reply(2, "uzun " * 1000)], log, client, Clock(), S, redact=clean,
                 names=lambda key: ("a.md",) if key == "reply:r1" else None)
        texts = [c[1]["text"] for c in client.calls]
        self.assertEqual(texts[0], "Ad: Salih\nDosya: a[.]md")
        self.assertEqual(len(texts), 3)
        self.assertNotIn(out.GUARD_LINE, texts)
        self.assertEqual(" ".join(texts[1:]).split().count("uzun"), 1000)  # chunks carry only "(i/n)" marks


class KnownWordTest(unittest.TestCase):
    """PPTG1: a failed reply's word goes out only when its first line is one of the window's own words."""

    def sent(self, word, send=None):
        log, client, _ = ports()
        lines = [reply(1, "ham hata", kind="failed")]
        if send is None:
            out.step(lines, log, client, Clock(), S, redact=clean, words=lambda key: word)
        else:
            send(lines, log, client)
        return [c[1]["text"] for c in client.calls]

    def test_unknown_word_is_not_sent(self):
        for word in ("gizli", "Traceback C:", "meşgul gizli", "MEŞGUL", " meşgul", "meşgul ", "mes\u0327gul",
                     "\nmeşgul", "gizli\nmeşgul", "meşgul\rgizli", "meşgul\u2028gizli", "meşgul\x00",
                     "meşgul\n" + "x" * (out._WORD_CAP - 6)):  # last: a known word, one char over the cap
            with self.subTest(word=word):
                self.assertEqual(self.sent(word), [tb.FAILED_TEXT])

    def test_every_window_word_is_still_sent(self):
        codes = [*local_service.FAIL_WORDS, "no-such-code"]
        self.assertEqual({local_service.fail_word(c) for c in codes}, set(out._WORDS))  # the two lists never drift
        for code in codes:
            with self.subTest(code=code):
                text = local_service.fail_text(code)
                self.assertEqual(self.sent(text), [text])

    def test_fail_word_for_hands_out_only_the_pinned_texts(self):
        """The second line is not checked on the way out, so every text the producer can give is pinned here."""
        hint = "\nYüksek çabayla denenebilir."
        pinned = {"meşgul", "beyin hatası", "Dora kapısı", "çok adım sürdü, sonuç çıkmadı", "tur bütçesi doldu",
                  "bilinmeyen hata", "zaman aşımı" + hint, "boş yanıt" + hint, "okunamadı" + hint}
        codes = {*local_service.FAIL_WORDS, *local_service.QUALITY_CODES, "no-such-code", None, 7}
        ask = local_service.LocalService.fail_word_for
        got = {ask(types.SimpleNamespace(_fail_codes={"in:pc:x": code}), "reply:x") for code in codes}
        got |= {ask(types.SimpleNamespace(_fail_codes={}), key) for key in ("reply:x", "x", None)}
        self.assertEqual(got, pinned)
        self.assertIn("fail_word_for", out._copy.__doc__)  # the check names the producer it relies on

    def test_resend_passes_words(self):
        def again(**kw):
            return lambda lines, log, client: out.resend("reply:r1", lines, log, client, Clock(), S,
                                                         redact=clean, **kw)
        asked = []
        self.assertEqual(self.sent(None, again(words=lambda key: asked.append(key) or "meşgul")), ["meşgul"])
        self.assertEqual(asked, ["reply:r1"])
        self.assertEqual(self.sent(None, again(words=lambda key: "gizli")), [tb.FAILED_TEXT])
        self.assertEqual(self.sent(None, again()), [tb.FAILED_TEXT])  # no words: as before


def flags(test):
    return lambda text: type("R", (), {"flagged": bool(test(text))})()


def marked(body):
    """[(type, the text it covers)] of one sent body, cut in UTF-16 units as Telegram does."""
    raw = body["text"].encode("utf-16-le")
    return [(e["type"], raw[2 * e["offset"]:2 * (e["offset"] + e["length"])].decode("utf-16-le"))
            for e in body.get("entities", [])]


class FormattedCopyTest(unittest.TestCase):
    """TGFMT1B: a reply's markup goes as entities; any doubt sends exactly the plain copy of before."""

    def bodies(self, text, flt=clean, names=None, **kw):
        client = Client()
        out.step([reply(1, text, **kw)], Log(), client, Clock(), S, redact=flt, names=names)
        self.assertEqual({method for method, _ in client.calls}, {"sendMessage"})
        return [body for _, body in client.calls]

    def plain(self, text, flt=clean, names=None):
        """The copy with the formatter switched off."""
        with mock.patch.object(out, "to_entities", lambda t: (t, [])):
            return self.bodies(text, flt, names)

    def assert_plain(self, text, flt=clean, names=None):
        got = self.bodies(text, flt, names)
        self.assertEqual(got, self.plain(text, flt, names))
        self.assertFalse([body for body in got if "entities" in body])
        return got

    def test_neg_secret_reply_has_no_entities(self):
        for probe in LEAK_PROBES[:4]:
            for body in self.bodies(f"**bak** `{probe}`", redact):
                self.assertEqual(body["text"], out.HELD_LINE)
                self.assertNotIn("entities", body)
        # flagged only as written: the shown text is never tried instead
        self.assertEqual([b["text"] for b in self.bodies("**gizli** söz", flags(lambda t: "**" in t))],
                         [out.HELD_LINE])

    def test_neg_secret_joined_by_dropped_markup_sends_plain(self):
        got = self.assert_plain("pass**word**: x", flags(lambda t: "password" in t))
        self.assertEqual(got[0]["text"], "pass**word**: x")
        # TGFMT1BFIX: markup at a word's edge, so only the scan of the shown text is left to refuse it
        got = self.assert_plain("**api key**: x", flags(lambda t: "api key: x" in t))
        self.assertEqual(got[0]["text"], "**api key**: x")

    def test_neg_file_name_flagged_beside_the_shown_text_sends_plain(self):
        flt = flags(lambda t: "**" not in t and "api.key" in t)
        got = self.assert_plain("**bak**", flt, lambda key: ("api.key",))
        self.assertEqual(got[0]["text"], "**bak**\nDosya: api[.]key")

    def test_neg_format_error_sends_plain(self):
        def boom(text):
            raise ValueError("format")

        text = "**kalın** yazı"
        for fake in (boom, lambda t: None, lambda t: ("x",), lambda t: (None, [{}]), lambda t: (5, [{"a": 1}]),
                     lambda t: ("kalın", [{"type": "bold", "offset": 0, "length": 99}]),
                     lambda t: ("kalın", [{"type": "text_link", "offset": 0, "length": 5}]),
                     lambda t: ("kalın", [{"type": "bold"}]), lambda t: ("başka", [])):
            with mock.patch.object(out, "to_entities", fake):
                got = self.bodies(text)
            self.assertEqual([body["text"] for body in got], [text])
            self.assertNotIn("entities", got[0])

    def test_neg_entity_across_split_is_plain(self):
        got = self.assert_plain("**ilk** " + "a" * 3980 + " **" + "b" * 60 + "** son")
        self.assertEqual(len(got), 2)
        self.assertIn("**ilk**", got[0]["text"])

    def test_neg_tilde_fence_is_plain(self):
        self.assert_plain("**a**\n~~~\n**kod**\n~~~")

    def test_neg_text_the_outbound_guard_refuses_or_changes_is_plain(self):
        self.assert_plain("bak evil**.com** son")
        got = self.assert_plain("bak `evil`.com son")
        self.assertEqual(got[0]["text"], "bak `evil`.com son")
        self.assert_plain("**a\u200bb** son")

    def test_neg_padded_table_never_adds_a_message(self):
        table = "|a|b|\n|-|-|\n|" + "y" * 25 + "|x|\n" + "|a|b|\n" * 12
        got = self.assert_plain("k" * 3850 + "\n\n" + table)
        self.assertEqual(len(got), 1)

    def test_neg_split_that_repeats_a_fence_is_plain(self):
        got = self.assert_plain("**a**\n```\n" + "satır kod\n" * 600)
        self.assertGreater(len(got), 1)
        # a closed fence left literal because the entity room is used up
        got = self.assert_plain("`a` " * 100 + "\n```\n" + "satır kod\n" * 600 + "```")
        self.assertGreater(len(got), 1)

    def test_neg_characters_that_are_no_markup_are_never_lost(self):
        """TGFMT1BFIX: through the real redactor; a star, underscore or backtick in doubt sends the plain copy."""
        table = "|a|b|\n|-|-|\n"
        for text in (
                # the review's cases
                "2*3*4=24", "2**3**4 = x", "*.py,*.md", "f(*args, **kwargs) ve g(*args)", "SELECT *, x*2 AS y, z*3",
                r"\*a\* **b**",
                # other forms of the same loss
                "fiyat*, tutar*", "*****", "2 *3* 4", "x *y* z", "x *(ab+c)* y", "kare(*p)* 2", "/*yorum*/",
                "**not**.py", "son.**not**", "a_b *c_d*e", "**kalın** ve 2*3*4", "**kalın** ve \\_ab\\_",
                "*kalın _eğik* yazı_", "ab *cd\nef* gh *ij*kl", "**a** ⧆ b*c*d", "**a** ⧇ b",
                "*)ab*", "__*ab cd*", "**(**", "*ab*'=", "***ab cd\u00a0***",
                # a mark nested in itself
                "**Toplam (**net** tutar)**", "*Kitap (*Ada* romanı)*", "_Not (_ek_ bilgi)_",
                # backticks and code
                r"\`ab\`", r"\``` ab```", "it`s a`b", "x`ab`", "metin ```foo\nbar\n```", "```\nint *ab* c",
                "`evet' ya da `hayır' de", "`\nab`*`|", "```\na\n``` son", "```\na```",
                "Örnek:\n```markdown\n# K\n```bash\nls *.py\n```\n```",
                # table cells
                table + "|2*3*4|x|", table + "|`*ab*|b`|"):
            with self.subTest(text=text):
                got = self.assert_plain(text, redact)
                self.assertEqual([body["text"] for body in got], [text])

    def assert_as_written(self, *texts):
        for text in texts:
            with self.subTest(text=text):
                # the message builder drops control signs from every copy, plain or formatted
                sent = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) != "Cc")
                self.assertEqual([body["text"] for body in self.assert_plain(text, redact)], [sent])

    def test_neg_fence_with_another_fence_run_in_it_is_plain(self):
        """TGFMT1BFIX2 F2: a run of 3 or more backticks between the two ends of a fence is doubt."""
        self.assert_as_written(
            "```txt\na\n````\n\n````txt\n```\n```\n```",  # closed by a longer run: pairs across blocks
            "````txt\na\n```\n\n```txt\nx ``` y\n````",  # closed by a shorter run
            "```txt\na\n````\n\n````txt\n```\n````",
            "```txt\na\n````\n**b**\n```txt\nc\n```", "**b**\n```txt\na\n````", "**b**\n````txt\na\n```",
            "````md\n```py\na\n```\n````", "```\nx = '````'\n```", "``` a ```` b ``` **c**")

    def test_neg_indented_line_with_a_mark_is_plain(self):
        """TGFMT1BFIX2 F3: indented code is no markup."""
        self.assert_as_written(
            "Kod:\n\n    y = x *sin(t) + cos(t)* z\nson", "Kod:\n\n    rm *log*\nson", "a\n\trm *log*\nb",
            "a\n  \trm *log*\nb", "a\n    rm _log_\nb", "a\n    rm `log`\nb", "a\n        **log**\nb",
            "a\u2028    rm *log*\nb", "**a**\n    x_y")

    def test_neg_mark_closed_before_more_of_a_name_is_plain(self):
        """TGFMT1BFIX2 F4: a letter, digit, glob or slash after the closing mark is doubt (TGFMT2: a dot or question
        mark is one only when more than the end of a sentence follows it)."""
        self.assert_as_written(
            "ls *report*.???", "ls *report*?x", "ls *report*.*", "ls *report*/", "ls *report*/a", "ls *report*x",
            "ls *report*1", "ls _report_.???", "ls **report**.???", "ls **report**?x", "**Bitti**.x",
            "ls *report*.??? dosyaları", "ls _report_?", "_Bitti_.")

    def test_neg_file_name_after_a_closing_star_stays_plain(self):
        self.assert_as_written(
            "**x**.py", "*.env*.bak", "**x**?a", "**rapor**.md dosyası", "*rapor*.bak", "**x**.(a)", "**x**./a",
            "**x**.*", "**x**.`a`", "**x**.\"", "**x**.|", "**Bitti**. Sonra **x**.py")

    def test_neg_number_after_a_dot_stays_plain(self):
        self.assert_as_written("**x**.5", "**x**.5 sürüm", "*sürüm*.10", "**x**?5", "**x**.,5")

    def test_neg_opening_star_after_a_dot_stays_plain(self):
        self.assert_as_written("Bitti.**Sonra** devam", "Bitti.**Sonra**. Devam", "Bitti?*Sonra ne*? Devam",
                               "Bitti **. Sonra** devam", "**. Sonra**.")

    def assert_formatted(self, *cases):
        for text, shown, marks in cases:
            with self.subTest(text=text):
                (body,) = self.bodies(text, redact)
                self.assertEqual((body["text"], marked(body)), (shown, marks))

    def test_bold_word_at_the_end_of_a_sentence_is_formatted(self):
        self.assert_formatted(
            ("Bu **bitti**. Sıradaki iş...", "Bu bitti. Sıradaki iş...", [("bold", "bitti")]),
            ("Bu **bitti**.", "Bu bitti.", [("bold", "bitti")]),
            ("Bu **bitti**.\nSıradaki", "Bu bitti.\nSıradaki", [("bold", "bitti")]),
            ("Bu **bitti**.\u00a0Son", "Bu bitti.\u00a0Son", [("bold", "bitti")]),
            ("Bu **bitti mi**? Evet", "Bu bitti mi? Evet", [("bold", "bitti mi")]),
            ("Bu *bitti mi*?! **Evet**...", "Bu bitti mi?! Evet...", [("italic", "bitti mi"), ("bold", "Evet")]),
            ("***Bitti***. Son", "Bitti. Son", [("bold", "Bitti"), ("italic", "Bitti")]))

    def test_bold_word_before_a_comma_or_colon_is_formatted(self):
        self.assert_formatted(
            ("**Bir**, **iki**; **üç**: son", "Bir, iki; üç: son", [("bold", "Bir"), ("bold", "iki"), ("bold", "üç")]),
            ("**vb**., **vs**.; **bkz**.: son", "vb., vs.; bkz.: son",
             [("bold", "vb"), ("bold", "vs"), ("bold", "bkz")]))

    def test_bold_word_in_brackets_is_formatted(self):
        self.assert_formatted(
            ("(**bitti**) son", "(bitti) son", [("bold", "bitti")]),
            ("(iş **bitti**). Son", "(iş bitti). Son", [("bold", "bitti")]),
            ("(iş **bitti**.) Son", "(iş bitti.) Son", [("bold", "bitti")]),
            ("(iş **bitti mi**?)", "(iş bitti mi?)", [("bold", "bitti mi")]))

    def test_neg_underscores_of_two_names_are_never_lost(self):
        """TGFMT1BFIX3: an underscore that opens one name and one that closes a later name are no italic."""
        self.assert_as_written(
            "_refeed gereksiz; att_ ile baslayan kimlikler reddediliyor", "_flat ve son_ alanlari",
            "**Bitti**: _refeed ve att_ kaldi", "- `kod` _refeed, (att_)", "**_refeed ve att_**",
            "*_refeed* ve *att_*", "_refeed ve att_'in", "**a**\n_refeed; att_", "a._refeed ve att_ **b**",
            "|a|b|\n|-|-|\n|_refeed ve att_|x|", "_refeed ve att_|x **b**", "**a** \"_refeed\" ve \"att_\"")

    def test_neg_underscore_mark_is_plain(self):
        """TGFMT1BFIX3: an underscore used as a mark is never sure, so the whole reply goes out as written."""
        self.assert_as_written(
            "_eğik söz_", "* madde _eğik söz_", "**kalın _eğik_**", "*_ab cd_ *", "_**ab cd**_", "**Bitti** __ab__",
            "**Bitti**\n(__init__)", "**Bitti** ___ab cd___", "**a**\r\n_ab cd_", "|a|b|\n|-|-|\n|**Ad**|_soy_|")

    def test_neg_other_line_ends_are_line_ends(self):
        """TGFMT1BFIX2 F5: lines end where str.splitlines ends them."""
        ends = [chr(n) for n in range(0x3000) if len(f"a{chr(n)}b".splitlines()) == 2]
        self.assertGreater(len(ends), 9)
        for end in ends:
            with self.subTest(end=end):
                self.assertEqual(out._flat(f"a{end}b"), "a\nb")
            self.assert_as_written(f"**bak**{end}Onay PC'de: **sil**", f"*ab{end}cd*")
        for end in ("\r", "\r\n", "\u2028"):
            self.assert_as_written(f"**a**{end}~~~{end}b{end}~~~")
        self.assert_as_written("**a**\u2028```py\u2028b\u2028```")
        for end in ("\r", "\r\n"):  # TGLINKMARK1: both are LF before the formatter reads them
            body, = self.bodies(f"**a**{end}```py{end}b{end}```")
            self.assertEqual((body["text"], marked(body)), ("a\nb", [("bold", "a"), ("pre", "b")]))
        self.assert_as_written("**a** `b\u2028c`")
        self.assertEqual(self.bodies("a\u2028```chart\u2028{}\u2028```\u2028b\n")[0]["text"],
                         f"a\n{out.CHART_LINE}\nb\n")

    def test_marks_are_sure_beside_other_line_ends(self):
        for text, shown, marks in (
                ("**a**\u2028*ab cd*\nson", "a\u2028ab cd\nson", [("bold", "a"), ("italic", "ab cd")]),
                ("**a**\u2029son", "a\u2029son", [("bold", "a")]),
                ("a\u2028```\nb*c\n```\u2028son", "a\u2028b*c\u2028son", [("pre", "b*c")]),
                ("    girinti\n**a**", "    girinti\na", [("bold", "a")]),
                ("  - **a**", "  - a", [("bold", "a")]),
                ("```\na `` b\n```", "a `` b", [("pre", "a `` b")])):
            with self.subTest(text=text):
                (body,) = self.bodies(text, redact)
                self.assertEqual((body["text"], marked(body)), (shown, marks))

    def test_sure_markup_is_still_formatted(self):
        table = "|a|b|\n|-|-|\n"
        for text, shown, marks in (
                ("**Not**: a", "Not: a", [("bold", "Not")]),
                ("**Bitti**!", "Bitti!", [("bold", "Bitti")]),
                ("(**a**), “**b**”", "(a), “b”", [("bold", "a"), ("bold", "b")]),
                ("**Salih**'in **Dora**’ya", "Salih'in Dora’ya", [("bold", "Salih"), ("bold", "Dora")]),
                ("- **Ad:** 2*3 = 6", "- Ad: 2*3 = 6", [("bold", "Ad:")]),
                ("* madde *eğik söz*", "* madde eğik söz", [("italic", "eğik söz")]),
                ("***iki***", "iki", [("bold", "iki"), ("italic", "iki")]),
                ("**kalın *eğik* söz**", "kalın eğik söz", [("bold", "kalın eğik söz"), ("italic", "eğik")]),
                ("**Bitti**: snake_case_ad, son_ ve `_x_`", "Bitti: snake_case_ad, son_ ve _x_",
                 [("bold", "Bitti"), ("code", "_x_")]),
                ("**Bitti**\n____", "Bitti\n____", [("bold", "Bitti")]),
                ("**%50** ve **✅ Tamam**", "%50 ve ✅ Tamam", [("bold", "%50"), ("bold", "✅ Tamam")]),
                ("**a `*b` c**", "a `*b` c", [("bold", "a `*b` c")]),
                ("`x*y*z`, `foo`'nun", "x*y*z, foo'nun", [("code", "x*y*z"), ("code", "foo")]),
                ("```py\na*b*c\n```", "a*b*c", [("pre", "a*b*c")]),
                ("`int *ab c` *ab cd*", "int *ab c ab cd", [("code", "int *ab c"), ("italic", "ab cd")]),
                ("*`'* ```-ab`*", "`'* ```-ab`", [("italic", "`'* ```-ab`")]),
                ("`ls ` *ab cd*", "ls  ab cd", [("code", "ls "), ("italic", "ab cd")]),
                ("*\u00a0*ab cd*", "*\u00a0ab cd", [("italic", "ab cd")]),
                ("açık ` bir\niki ` *eğik*", "açık ` bir\niki ` eğik", [("italic", "eğik")]),
                ("açık ` *eğik*", "açık ` eğik", [("italic", "eğik")]),
                (table + "|**Ad**|*soy*|", "a   b\n--  ---\nAd  soy", [("pre", "a   b\n--  ---\nAd  soy")])):
            with self.subTest(text=text):
                (body,) = self.bodies(text, redact)
                self.assertEqual((body["text"], marked(body)), (shown, marks))

    def test_chart_fence_beside_markup_is_one_line(self):
        (body,) = self.bodies('**Satış**\n```chart\n{"a": 1}\n```\nson')
        self.assertEqual(body["text"], f"Satış\n{out.CHART_LINE}\nson")
        self.assertEqual(marked(body), [("bold", "Satış")])

    def test_formatted_message_is_silent_in_every_part(self):
        for text, parts in (("**kalın** yazı", 1), ("**bir** " + "a" * 3900 + "\n\n**iki** " + "b" * 200, 2)):
            got = self.bodies(text)
            self.assertEqual(len(got), parts)
            for body in got:
                self.assertTrue(body["entities"])
                self.assertIs(body["disable_notification"], True)

    def test_neg_names_line_cut_by_the_split_is_plain(self):
        names = ("rapor bir.pdf", "rapor iki.pdf")
        got = self.assert_plain("*ab* " * 50 + "k" * 3820, names=lambda key: names)
        self.assertTrue(got[-1]["text"].endswith("\nDosya: rapor bir[.]pdf, rapor iki[.]pdf"))

    def test_neg_card_line_changed_by_formatting_sends_plain(self):
        """Through the real card wire: a card's title reaches the phone exactly as it was checked."""
        self.assertEqual(out._CARD_LINE, wire.PC_LINE)

        def sent(text, title):
            client = Client()
            card = {"card_id": "c1", "card_class": "command", "secret": False, "title": title}
            wire.step([reply(1, text)], Log(), client, Clock(), S, redact=redact, cards=lambda key: [card])
            return [body for _, body in client.calls]

        table = "|a|b|\n|-|-|\n|1|2|"
        for text, title in (("**bak**", "`rm` çalıştır"), ("**bak**", "**sil** a"), (table, "x | y")):
            with self.subTest(title=title):
                got = sent(text, title)
                self.assertEqual([body["text"] for body in got], [f"{text}\nOnay PC'de: {title}"])
                self.assertNotIn("entities", got[0])
        got = sent("**bak**", "dosyayı sil")
        self.assertEqual(got[0]["text"], "bak\nOnay PC'de: dosyayı sil")
        self.assertEqual(got[0]["entities"], [{"type": "bold", "offset": 0, "length": 3}])

    def test_neg_failed_word_is_never_formatted(self):
        word = sorted(out._WORDS)[0] + "\n**tekrar**"
        client = Client()
        out.step([reply(1, "x", kind="failed")], Log(), client, Clock(), S, redact=clean, words=lambda key: word)
        self.assertEqual([body["text"] for _, body in client.calls], [word])
        self.assertNotIn("entities", client.calls[0][1])

    def test_neg_copy_that_cannot_be_built_stays_unbuilt(self):
        run = types.SimpleNamespace(chat_id=4242, redact=clean, names=None, words=None)
        with mock.patch.object(out, "plan_mirror", lambda entry: []):
            self.assertIsNone(out._copy(types.SimpleNamespace(key="reply:r1", kind="reply", text="**a**"), run))

    def test_bold_and_code_sent_as_entities(self):
        (body,) = self.bodies("\U0001f600 **kalın** ve *eğik*, `kod_1` tamam", redact)
        self.assertEqual(body["text"], "\U0001f600 kalın ve eğik, kod_1 tamam")
        self.assertEqual(marked(body), [("bold", "kalın"), ("italic", "eğik"), ("code", "kod_1")])
        self.assertNotIn("parse_mode", body)
        (table,) = self.bodies("|a|b|\n|-|-|\n|1|2|")
        self.assertEqual([kind for kind, _ in marked(table)], ["pre"])

    def test_offsets_hold_in_every_part_and_with_file_names(self):
        text = "\U0001f600 **bir** " + "a" * 3900 + "\n\n\U0001f600\U0001f600 **iki** `üç`"
        text += "b" * 200
        got = self.bodies(text, names=lambda key: ("a_b_.md", "_x_.md"))
        self.assertEqual(len(got), 2)
        self.assertEqual([marked(body) for body in got], [[("bold", "bir")], [("bold", "iki"), ("code", "üç")]])
        self.assertTrue(got[0]["text"].startswith("(1/2) "))
        self.assertTrue(got[1]["text"].endswith("\nDosya: a_b_[.]md, _x_[.]md"))

    def test_plain_reply_request_unchanged(self):
        for text in ("cevap", "2 * 3 * 4 = 24", "snake_case_ad", "a\n\nb", "x" * 7000, "`açık", "**açık"):
            got = self.assert_plain(text)
            self.assertEqual(set(got[0]), {"chat_id", "text", "disable_notification", "link_preview_options"})
        self.assertEqual(self.bodies("cevap"), [{"chat_id": 4242, "text": "cevap", "disable_notification": True,
                                                 "link_preview_options": {"is_disabled": True}}])


CHART = "\n".join(["```chart", '{"type":"bar","title":"Ciro","labels":["a","b"],"series":[{"name":"s","values":[1,2]}]}',
                   "```"])
BIG = "\n".join(["| Ad | Tutar | Durum |", "| --- | --- | --- |", *(f"| Kalem {n} | {n * 10} | tamam |" for n in range(20))])
SMALL = "\n".join(["| Ad | Tutar |", "| --- | --- |", "| kira | 10 |"])
PNG = b"\x89PNG fake"


class Pics:
    """A pictures port: draw answers from a function, sends are recorded."""

    def __init__(self, draw=lambda source: PNG, send=lambda: True, events=None):
        self.answer, self.result, self.drawn, self.sent = draw, send, [], []
        self.events = events if events is not None else []

    def draw(self, source):
        self.drawn.append(source)
        return self.answer(source)

    def send(self, picture, chat_id):
        self.sent.append((picture, chat_id))
        self.events.append(("photo",))
        return self.result()


class PictureTest(unittest.TestCase):
    """TGPHOTO1: charts and large tables of a clean reply go as pictures; every doubt keeps today's text."""

    def go(self, text, pics, settings=S, flt=clean, kind="reply"):
        log, client, events = ports()
        pics.events = events
        got = out.step([reply(1, text, kind)], log, client, Clock(), settings, redact=flt, pictures=pics)
        return got, [body["text"] for _method, body in client.calls], events

    def today(self, text):
        log, client, _ = ports()
        step([reply(1, text)], log, client)
        return [body["text"] for _method, body in client.calls]

    def test_neg_render_refusal_sends_chart_line(self):
        def boom(_source):
            raise RuntimeError("x")
        for draw in (lambda _s: None, boom, lambda _s: b"", lambda _s: "png", lambda _s: bytearray(PNG)):
            pics = Pics(draw)
            got, texts, _ = self.go("önce\n" + CHART + "\n" + BIG, pics)
            self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
            self.assertEqual(texts, self.today("önce\n" + CHART + "\n" + BIG))
            self.assertIn(out.CHART_LINE, texts[0])
            self.assertEqual((len(pics.drawn), pics.sent), (2, []))

    def test_neg_photo_sent_at_most_once(self):
        def boom():
            raise OSError("x")
        for result in (lambda: True, lambda: False, lambda: None, lambda: 1, boom):
            log, client, _ = ports()
            pics = Pics(send=result)
            for _ in range(3):
                out.step([reply(1, CHART)], log, client, Clock(), S, redact=clean, pictures=pics)
            self.assertEqual(pics.sent, [(PNG, 4242)])
            self.assertEqual(len(client.calls), 1)

    def test_neg_no_attempt_record_no_photo(self):
        for mode in ("failed", "unknown", "raises", "landed", "exists"):
            log, client, _ = ports(fault=lambda key: mode)
            pics = Pics()
            out.step([reply(1, CHART)], log, client, Clock(), S, redact=clean, pictures=pics)
            self.assertEqual((pics.sent, client.calls), ([], []), mode)

    def test_neg_two_hosts_at_once_send_one_photo(self):
        lock, both = threading.Lock(), threading.Barrier(2)

        class Shared(Log):
            def append(self, key, line):
                with lock:
                    return super().append(key, line)

        def draw(_source):
            both.wait(60)  # both hosts read the log before either one records its attempt
            return PNG
        log, client, pics = Shared(), Client(), Pics(draw)
        hosts = [threading.Thread(target=out.step, args=([reply(1, CHART)], log, client, Clock(), S),
                                  kwargs={"redact": clean, "pictures": pics}) for _ in range(2)]
        for host in hosts:
            host.start()
        for host in hosts:
            host.join()
        self.assertEqual((len(pics.drawn), len(pics.sent), len(client.calls)), (2, 1, 1))

    def test_neg_secret_reply_sends_no_photo(self):
        key = "sk-ant-api03-" + "A" * 40
        for text in (CHART.replace("Ciro", key), CHART + "\napi_key: " + key, BIG.replace("Kalem 7", key)):
            pics = Pics()
            self.go(text, pics, flt=redact)
            self.assertEqual((pics.drawn, pics.sent), ([], []))
        pics = Pics()
        self.go(CHART, pics, flt=redact)
        self.assertEqual(len(pics.sent), 1)  # the same filter lets a clean chart through

    def test_neg_other_kinds_and_a_held_or_missing_copy_send_no_photo(self):
        for kind in ("failed", "refused"):
            pics = Pics()
            self.go(CHART, pics, kind=kind)
            self.assertEqual(pics.drawn, [])
        pics = Pics()
        _, texts, _ = self.go(CHART, pics, flt=lambda t: type("R", (), {"flagged": "```" not in t})())
        self.assertEqual((texts, pics.drawn), ([out.HELD_LINE], []))
        with mock.patch.object(out, "_copy", return_value=None):
            got, texts, _ = self.go(CHART, pics)
        self.assertEqual((got.outcomes, texts, pics.drawn), ((("reply:r1", "failed"),), [], []))

    def test_neg_message_cap_counts_photos(self):
        log, client, _ = ports()
        pics, small = Pics(), dict(S, budget=8)
        lines = [reply(1, "\n".join([CHART] * 4)), reply(2, CHART)]
        got = out.step(lines, log, client, Clock(), small, redact=clean, pictures=pics)
        self.assertEqual((got.outcomes, got.pending), ((("reply:r1", "sent"),), 1))
        self.assertEqual((len(pics.sent), len(client.calls), len(pics.drawn)), (4, 1, 4))  # r2: not even drawn
        got = out.step(lines, log, client, Clock(), small, redact=clean, pictures=pics)
        self.assertEqual((got.outcomes, len(pics.sent), len(client.calls)), ((("reply:r2", "sent"),), 5, 2))

    def test_neg_a_long_reply_gets_only_the_photos_its_budget_pays_for(self):
        text = "\n".join([CHART] * 4) + "\n" + "\n".join(["kelime " * 100] * 9)
        self.assertEqual(len(self.today(text)), 2)
        pics = Pics()
        got, texts, _ = self.go(text, pics, settings=dict(S, budget=8))
        self.assertEqual((got.outcomes, len(pics.drawn), len(pics.sent), len(texts)), ((("reply:r1", "sent"),), 3, 3, 2))

    def test_neg_a_photo_whose_budget_is_gone_is_not_sent(self):
        run = out._Run(None, None, 4242, 0, 1000, clean)
        run.pictures = Pics()
        with self.assertRaises(out._Stop):
            run.photo(PNG)
        self.assertEqual(run.pictures.sent, [])

    def test_neg_at_most_max_photos_of_one_reply(self):
        pics = Pics()
        _, texts, _ = self.go("\n".join([CHART] * 6), pics)
        self.assertEqual((out.MAX_PHOTOS, len(pics.drawn), len(pics.sent)), (4, 4, 4))
        self.assertEqual(texts[0].split("\n")[3:], ["[grafik: yukarıda, 4. resim]"] + [out.CHART_LINE] * 2)

    def test_neg_the_first_failed_photo_ends_the_photos(self):
        answers = iter([True, False, True])
        pics = Pics(send=lambda: next(answers))
        got, texts, _ = self.go("\n".join([CHART] * 3), pics)
        self.assertEqual((got.outcomes, len(pics.sent)), ((("reply:r1", "sent"),), 2))
        self.assertEqual(texts, ["\n".join(["[grafik: yukarıda, 1. resim]"] + [out.CHART_LINE] * 2)])

    def test_neg_only_a_plain_true_counts_as_arrived(self):
        for odd in (1, "ok", object(), [True], None):
            pics = Pics(send=lambda odd=odd: odd)
            _, texts, _ = self.go(CHART, pics)
            self.assertEqual((len(pics.sent), texts), (1, [out.CHART_LINE]))

    def test_neg_small_table_card_line_and_tilde_fence_stay_text(self):
        card = BIG.replace("| Kalem 3 | 30", "Onay PC'de: Kalem 3 | 30")
        self.assertEqual([pre for _end, pre in out._tables(card).values()], [None])  # a large table all the same
        for text in (SMALL, card, "~~~\n" + BIG + "\n~~~", "```\n" + BIG + "\n```"):
            pics = Pics()
            _, texts, _ = self.go(text, pics)
            self.assertEqual((pics.drawn, texts), ([], self.today(text)))

    def test_neg_a_refused_longer_or_broken_new_text_keeps_todays_text(self):
        pics = Pics()
        _, texts, _ = self.go(CHART, pics, flt=lambda t: type("R", (), {"flagged": "yukar" in t})())
        self.assertEqual((texts, len(pics.sent)), ([out.CHART_LINE], 1))
        full = CHART + "\n" + "a" * (4000 - len(out.CHART_LINE) - 1)  # the longer line would need a second message
        self.assertEqual(len(self.today(full)), 1)
        _, texts, _ = self.go(full, Pics())
        self.assertEqual(texts, self.today(full))
        with mock.patch.object(out, "replace", side_effect=RuntimeError("x")):
            _, texts, _ = self.go(CHART, Pics())
        self.assertEqual(texts, [out.CHART_LINE])

    def test_neg_a_broken_scan_of_one_reply_does_not_stop_the_pass(self):
        log, client, _ = ports()
        pics = Pics()
        with mock.patch.object(out, "_swap", side_effect=RuntimeError("x")):
            got = out.step([reply(1, CHART), reply(2, "iki")], log, client, Clock(), S, redact=clean, pictures=pics)
        self.assertEqual((got.outcomes, pics.drawn), ((("reply:r1", "sent"), ("reply:r2", "sent")), []))

    def test_chart_sent_as_photo(self):
        pics = Pics()
        got, texts, events = self.go("önce\n" + CHART + "\nsonra", pics, flt=redact)
        line = "önce\n[grafik: yukarıda, 1. resim]\nsonra"
        self.assertEqual((got.outcomes, texts), ((("reply:r1", "sent"),), [line]))
        self.assertEqual((pics.drawn, pics.sent), ([CHART], [(PNG, 4242)]))
        self.assertEqual(events[1:], [("append", "attempt:reply:r1", "ok"), ("photo",), ("call", line),
                                      ("append", "sent:reply:r1", "ok")])

    def test_large_table_sent_as_photo_beside_a_small_one(self):
        pics = Pics()
        text = "\n\n".join(["Rapor", BIG, SMALL, CHART])
        _, texts, _ = self.go(text, pics, flt=redact)
        self.assertEqual(pics.drawn, [CHART, BIG])  # charts first, whatever the order in the text
        self.assertIn("[tablo: yukarıda, 2. resim]", texts[0])
        self.assertIn("[grafik: yukarıda, 1. resim]", texts[0])
        self.assertIn("kira", texts[0])
        self.assertNotIn("Kalem", texts[0])

    def test_chart_in_a_markdown_fence_and_crlf(self):
        for text in ("````md\n" + CHART + "\n````", ("a\n" + CHART).replace("\n", "\r\n")):
            pics = Pics()
            _, texts, _ = self.go(text, pics)
            self.assertEqual((pics.drawn, len(pics.sent)), ([CHART], 1))
            self.assertIn("[grafik: yukarıda, 1. resim]", texts[0])

    def test_resend_is_a_new_attempt_with_its_own_photo(self):
        log, client, _ = ports()
        pics = Pics()
        for _ in range(2):
            got = out.resend("reply:r1", [reply(1, CHART)], log, client, Clock(), S, redact=clean, pictures=pics)
            self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        self.assertEqual((len(pics.sent), len(client.calls)), (2, 2))
        self.assertIn("attempt:reply:r1#2", log.keys())

    def test_neg_without_the_port_nothing_changes(self):
        for text in (CHART, BIG, SMALL, "düz"):
            log, client, _ = ports()
            got = out.step([reply(1, text)], log, client, Clock(), S, redact=clean, pictures=None)
            self.assertEqual((got.outcomes, [b["text"] for _m, b in client.calls]),
                             ((("reply:r1", "sent"),), self.today(text)))
        self.assertEqual(self.today(CHART), [out.CHART_LINE])
        log, client, _ = ports()  # and no budget is held back for pictures nobody can draw
        lines = [reply(1, "düz"), reply(2, "\n".join([CHART] * 4))]
        got = out.step(lines, log, client, Clock(), dict(S, budget=8), redact=clean, pictures=None)
        self.assertEqual((got.outcomes, got.pending), ((("reply:r1", "sent"), ("reply:r2", "sent")), 0))


class Docs:
    """A documents port: each send is recorded and answered from a function."""

    def __init__(self, send=lambda: True, events=None):
        self.result, self.sent, self.events = send, [], events if events is not None else []

    def send(self, name, chat_id):
        self.sent.append((name, chat_id))
        self.events.append(("document", name))
        return self.result()


FILES = ("rapor.docx", "tablo.xlsx")


class DocumentTest(unittest.TestCase):
    """TGDOC1: the files a sent reply names follow it as documents; every doubt leaves the names only."""

    def go(self, docs, files=FILES, text="cevap", settings=S, flt=clean, kind="reply", client=None, **kw):
        log, fake, events = ports()
        docs.events, client = events, client or fake
        got = out.step([reply(1, text, kind)], log, client, Clock(), settings, redact=flt, names=lambda _key: files,
                       documents=docs, **kw)
        return got, [body["text"] for _method, body in client.calls], events

    def test_neg_more_than_five_files_sends_names_only(self):
        many = tuple(f"n{n}.md" for n in range(6))
        docs = Docs()
        got, texts, _ = self.go(docs, many)
        log, client, _ = ports()
        out.step([reply(1)], log, client, Clock(), S, redact=clean, names=lambda _key: many)
        self.assertEqual((docs.sent, texts), ([], [body["text"] for _method, body in client.calls]))  # today's copy
        self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        self.go(docs, many[:5])
        self.assertEqual(docs.sent, [(name, 4242) for name in many[:5]])

    def test_neg_two_files_of_different_names_are_both_sent(self):
        """PK4TGOUT2: names that Windows keeps apart, though str.casefold makes them one, are two files."""
        for pair in (("straße.xlsx", "strasse.xlsx"), ("Maße.xlsx", "MASSE.xlsx"), ("\u10d0.xlsx", "\u1c90.xlsx"),
                     ("\u03c3.xlsx", "\u03c2.xlsx"), ("Iş.xlsx", "ış.xlsx"), ("rapor.xlsx", "rapor.xls")):
            with self.subTest(pair=pair):
                docs = Docs()
                self.go(docs, pair)
                self.assertEqual(docs.sent, [(name, 4242) for name in pair])

    def test_same_file_in_other_case_is_sent_once(self):
        docs = Docs()
        with mock.patch.object(out, "normcase", ntpath.normcase):  # as on Windows, wherever the test runs
            got, texts, _ = self.go(docs, ("Rapor.xlsx", "rapor.xlsx", "ŞUBAT.xlsx", "RAPOR.XLSX", "şubat.xlsx"))
        self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        self.assertEqual(docs.sent, [("Rapor.xlsx", 4242), ("ŞUBAT.xlsx", 4242)])
        self.assertEqual(texts, ["cevap\nDosya: Rapor[.]xlsx, rapor[.]xlsx, ŞUBAT[.]xlsx, RAPOR[.]XLSX, şubat[.]xlsx"])

    def test_neg_document_sent_at_most_once(self):
        def boom():
            raise OSError("x")
        for result in (lambda: True, lambda: False, lambda: None, lambda: 1, boom):
            log, client, _ = ports()
            docs = Docs(result)
            for _ in range(3):
                got = out.step([reply(1)], log, client, Clock(), S, redact=clean, names=lambda _key: FILES,
                               documents=docs)
                self.assertNotIsInstance(got, out.Refusal)
            self.assertEqual(docs.sent, [(name, 4242) for name in FILES])  # one failed file does not stop the next
            self.assertEqual((len(client.calls), got.pending), (1, 0))

    def test_neg_no_attempt_record_no_document(self):
        for mode in ("failed", "unknown", "raises", "landed", "exists"):
            log, client, _ = ports(fault=lambda key: mode)
            docs = Docs()
            out.step([reply(1)], log, client, Clock(), S, redact=clean, names=lambda _key: FILES, documents=docs)
            self.assertEqual((docs.sent, client.calls), ([], []), mode)

    def test_neg_two_hosts_at_once_send_one_document(self):  # CK10
        lock, both = threading.Lock(), threading.Barrier(2)

        class Shared(Log):
            def append(self, key, line):
                with lock:
                    return super().append(key, line)

        def names(_key):
            both.wait(60)  # both hosts read the log before either one records its attempt
            return FILES[:1]
        log, client, docs = Shared(), Client(), Docs()
        hosts = [threading.Thread(target=out.step, args=([reply(1)], log, client, Clock(), S),
                                  kwargs={"redact": clean, "names": names, "documents": docs}) for _ in range(2)]
        for host in hosts:
            host.start()
        for host in hosts:
            host.join()
        self.assertEqual((docs.sent, len(client.calls)), ([(FILES[0], 4242)], 1))

    def test_neg_secret_reply_sends_no_document(self):
        docs = Docs()
        for text in ("anahtar sk-ant-api03-" + "A" * 40, "api_key: sk-ant-api03-" + "B" * 40):
            self.go(docs, text=text, flt=redact)
        self.assertEqual(docs.sent, [])
        self.go(docs, flt=redact)
        self.assertEqual(len(docs.sent), 2)  # the same filter lets a clean reply's files through

    def test_neg_a_reply_not_clean_or_held_sends_no_document(self):
        def dirty(text):  # only the bare reply is refused, the copy with its "Dosya:" line passes
            return types.SimpleNamespace(flagged=text == "cevap")
        for flt in (dirty, lambda text: types.SimpleNamespace(flagged="Dosya" not in text)):
            docs = Docs()
            self.go(docs, flt=flt)
            self.assertEqual(docs.sent, [])
        docs = Docs()
        with mock.patch.object(out, "_held", lambda _base: True):
            self.go(docs)
        with mock.patch.object(out, "_held", lambda _base: False):  # the bare text alone is reason enough
            self.go(docs, flt=dirty)
        self.assertEqual(docs.sent, [])

    def test_neg_a_refused_or_held_copy_never_waits_for_a_document_budget(self):
        run = types.SimpleNamespace(documents=Docs(), shown=FILES, redact=clean, budget=9, left=0)
        line = types.SimpleNamespace(kind="reply", text="cevap")

        def base(text):
            return (types.SimpleNamespace(body={"text": text}),)
        with self.assertRaises(out._Stop):  # a copy that goes waits for the step that can pay for its files
            out._documents(line, run, base("cevap"), {})
        for refused in (None, (), base(out.HELD_LINE), base(out.GUARD_LINE)):
            self.assertEqual(out._documents(line, run, refused, {}), ())

    def test_neg_other_kinds_send_no_document(self):
        for kind in ("failed", "refused"):
            docs = Docs()
            self.go(docs, kind=kind)
            self.assertEqual(docs.sent, [], kind)
        plain = out._plain_copy
        with mock.patch.object(out, "_plain_copy", lambda line, run: plain(line, run)[:2] + (FILES,)):
            for kind in ("failed", "refused"):  # even if such a copy came to carry names
                docs = Docs()
                self.go(docs, kind=kind)
                self.assertEqual(docs.sent, [], kind)

    def test_neg_names_the_copy_does_not_show_send_no_document(self):
        for files in ((), None, list(FILES), "a.md", ("../a.md",), ("C:a.md",), (7,)):
            docs = Docs()
            _, texts, _ = self.go(docs, files)
            self.assertEqual((docs.sent, texts), ([], ["cevap"]), files)
        docs = Docs()  # no room for the line of names: no file nobody was told about
        _, texts, _ = self.go(docs, text="x" * 3995)
        self.assertEqual(docs.sent, [])
        self.assertNotIn("Dosya", "".join(texts))

    def test_neg_only_a_sent_text_is_followed_by_documents(self):
        for answer in (Failed("timeout"), Refused("x"), None):
            docs = Docs()
            got, _, _ = self.go(docs, client=Client(result=lambda: answer))
            self.assertNotEqual(got.outcomes, (("reply:r1", "sent"),))
            self.assertEqual(docs.sent, [])

    def test_the_documents_follow_the_text_and_its_result_record(self):
        docs = Docs(lambda: False)
        got, texts, events = self.go(docs, FILES + FILES[:1])
        self.assertEqual(got.outcomes, (("reply:r1", "sent"),))  # a lost file does not change the reply's outcome
        self.assertEqual(texts, ["cevap\nDosya: rapor[.]docx, tablo[.]xlsx, rapor[.]docx"])
        self.assertEqual(events[-2:], [("document", name) for name in FILES])  # a name told twice goes once
        self.assertEqual([one[0] for one in events[:-2]].count("document"), 0)

    def test_neg_the_budget_counts_the_documents(self):
        five, small = tuple(f"n{n}.md" for n in range(5)), dict(S, budget=8)
        docs = Docs()
        self.go(docs, five, settings=small)
        self.assertEqual(docs.sent, [(name, 4242) for name in five[:4]])  # read, attempt, text, result, four files
        log, client, _ = ports()
        docs, lines = Docs(), [reply(1, "bir"), reply(2, "iki")]
        files = {"reply:r1": (), "reply:r2": five}
        for sent, pending in ((0, 1), (4, 0)):  # the second reply waits whole for the next step
            got = out.step(lines, log, client, Clock(), small, redact=clean, names=files.get, documents=docs)
            self.assertEqual((len(docs.sent), got.pending, len(client.calls)), (sent, pending, 2 - pending))
        run = out._Run(None, None, 4242, 0, 1000, clean)
        run.documents = docs
        with self.assertRaises(out._Stop):
            run.document("a.md")
        self.assertEqual(len(docs.sent), 4)

    def test_neg_pictures_and_documents_share_the_budget(self):
        docs, pics = Docs(), Pics()
        self.go(docs, tuple(f"n{n}.md" for n in range(5)), text=CHART, settings=dict(S, budget=8), pictures=pics)
        self.assertEqual((len(pics.sent), len(docs.sent)), (1, 3))
        seen = set()
        for budget in range(8, 17):  # what is left after r1 pays for all of r2 or r2 waits, never for a part of it
            log, client, _ = ports()
            docs = Docs()
            out.step([reply(1), reply(2, CHART)], log, client, Clock(), dict(S, budget=budget), redact=clean,
                     names=lambda key: ("a.md", "b.md", "c.md") if key.endswith("r2") else (), pictures=Pics(),
                     documents=docs)
            seen.add(len(docs.sent))
        self.assertEqual(seen, {0, 3})

    def test_resend_is_a_new_attempt_with_its_own_documents(self):
        log, client, _ = ports()
        docs = Docs()
        for _ in range(2):
            got = out.resend("reply:r1", [reply(1)], log, client, Clock(), S, redact=clean, names=lambda _key: FILES,
                             documents=docs)
            self.assertEqual(got.outcomes, (("reply:r1", "sent"),))
        self.assertEqual((len(docs.sent), len(client.calls)), (4, 2))
        self.assertIn("attempt:reply:r1#2", log.keys())

    def test_neg_without_the_port_nothing_changes(self):
        log, client, _ = ports()
        lines = [reply(1, "bir"), reply(2, "iki")]
        got = out.step(lines, log, client, Clock(), dict(S, budget=8), redact=clean, names=lambda _key: FILES)
        self.assertEqual(([b["text"] for _m, b in client.calls], got.pending),
                         (["bir\nDosya: rapor[.]docx, tablo[.]xlsx", "iki\nDosya: rapor[.]docx, tablo[.]xlsx"], 0))


def old_read_tables(text, *_):
    """out._read_tables as it was before PK4TGOUT2 (340a19ae), word for word: what main marked and held."""
    def table_lines(text):
        found, line, at, was = [], 0, 0, False
        for start, (end, pre) in sorted(out._tables(text).items()):
            gap = text[at:start]
            first = line + gap.count("\n")
            line = first + text.count("\n", start, end)
            if found and (first < found[-1][1] or was and pre is None and (first == found[-1][1] or "```" in gap)):
                found[-1] = (found[-1][0], line + 1)
            else:
                found.append((first, line + 1))
            at, was = end, pre is None
        return found
    found = table_lines(text)
    text = text.replace("\r\n", "\n")
    for reading in {text.replace("\r", "\n"), out._flat(text)}:
        at, owner = 0, []
        for i, line in enumerate(text.split("\n")):
            owner += [i] * (reading.count("\n", at, at + len(line)) + 1)
            at += len(line) + 1
        found += [(owner[first], owner[end - 1] + 1) for first, end in table_lines(reading)]
    got = []
    for first, end in sorted(found):
        if got and first < got[-1][1]:
            got[-1] = (got[-1][0], max(end, got[-1][1]))
        else:
            got.append((first, end))
    return got


ODD = "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
UNSEEN = "\u200b\u200d\ufe0f\u2060\xad"  # in a reply with one of these no two refused tables stay apart
ONE, TWO = "| zqa | zqb |\n| - | - |\n| zq1 |", "| zqc | zqd |\n| - | - |\n| x.com |"  # refused as tables


BLANKS = ("\xa0", "\u2003", "\u3000", "\u1680", "\u2009", "\u202f", "\u205f", "\u200b", " \xa0\t")  # no blank line in Markdown


def rows_without_header(text):
    """True when a delimiter row of text is under no header row with as many cells, nor in a table that has one."""
    lines = [out._visible(line).strip() for line in text.replace("\r\n", "\n").split("\n")]
    cells = [len(line.strip("|").split("|")) if "|" in line else 0 for line in lines]
    rule = [bool(cells[i]) and set(line) <= set("|:- ") for i, line in enumerate(lines)]
    sure = False  # in a table with a header row
    for i, line in enumerate(lines):
        sure = sure and bool(cells[i])
        if i and rule[i] and not sure:  # on the first line it starts no table, in main neither
            if rule[i - 1] or cells[i - 1] != cells[i]:
                return True
            sure = True
    return False


def made_up(rng):
    """One reply of made-up lines, each with a word of its own (zq1, zq2, ...); a refused line holds x.com."""
    words, wild = iter(f"zq{n}" for n in range(1, 999)), rng.random() < 0.3  # rows with no header, blanks that are none
    def table():
        head = f"| {next(words)} | {next(words)} |"
        if wild and rng.random() < 0.3:
            head = rng.choice(("", f"| {next(words)} |"))
        rows = [*([head] if head else []), rng.choice(("| - | - |", "| --- | :-: |") * 3 + ("| -\u200b | - |",))]
        for _ in range(rng.randint(1, 2)):  # most tables have a row with too few cells: only those were joined
            rows.append(rng.choice((f"| {next(words)} |", f"| {next(words)} |", f"| {next(words)} | {next(words)} |",
                                    f"| x.com | {next(words)} |", f"| x.com {next(words)} |", f"{next(words)} | 1")))
        if wild and rng.random() < 0.3:
            rows += [rng.choice(("", *BLANKS)), f"söz {next(words)}"]
        return rows
    def block():
        fence = rng.choice(("```", "```", "```", "```py", "```| " + next(words), "`\u200b``", "```\u2060"))
        body = [rng.choice((f"{next(words)} = 1", f"x.com {next(words)}", "", "", f"{next(words)} | 2"))]
        if rng.random() < 0.05:
            body.append(f"{out._CARD_LINE} {next(words)}")
        lines = [fence, *body, rng.choice(("```", "```", "```", f"``` {next(words)}"))]
        if wild and rng.random() < 0.1:
            lines[-1] = "```" + rng.choice(BLANKS)
        return rng.choice((lines,) * 30 + (["~~~\u200b", *lines, "~~~"], [f"{next(words)} ```v```"], [f"{next(words)} ```"],
                                          ["", "```v```", next(words)]))
    def chart():
        return CHART.replace("chart", rng.choice(("chart",) * 9 + ("chart \u200b",))).split("\n")
    hide = rng.random() < 0.3  # then each made-up piece holds an unseen character
    def piece(make):
        part = "\n".join(make())
        at = rng.randint(0, len(part))
        return (part[:at] + rng.choice(UNSEEN) + part[at:] if hide else part).split("\n")
    lines = []
    for _ in range(rng.randint(1, 4)):
        for make in rng.choice(((table, block, table),) * 3 + ((table,), (table,), (block,), (lambda: [""],),
                               (lambda: [f"söz {next(words)}"],), (lambda: [f"bak https://x.com/{next(words)}"],), (chart,))):
            lines += piece(make)
    odd = rng.random() < 0.4
    text = lines[0]
    for line in lines[1:]:
        text += (rng.choice(ODD) if odd and rng.random() < 0.3 else rng.choice(("\n", "\n", "\n", "\r\n"))) + line
    if rng.random() < 0.2:
        at = rng.randint(0, len(text))
        text = text[:at] + rng.choice("\u200b\u200d\ufeff\xad") + text[at:]
    return text


def without_clean_fences(text):
    """text where each code block that opens and closes on lines of its own is plain lines with no cell: what main sends of
    that is what row 72 lets go. A fence line that is not sure takes the next one with it, as the phone pairs them. No
    block is that when rows have no header row, nor one with text right under the table before it (PK4TGOUT2FIX2)."""
    if rows_without_header(text):
        return text
    lines = text.replace("\r\n", "\n").split("\n")
    ticks = [i for i, line in enumerate(lines) if "```" in line]
    while ticks:
        at = ticks.pop(0)
        opens = re.fullmatch(r" *(`{3,})[^`|]*", lines[at])
        row = max((i for i in range(at) if "|" in lines[i]), default=at - 1)
        under = row + 1 < at and lines[row + 1].strip(" \t")
        if opens and not under and ticks and lines[ticks[0]].strip(" \t") == opens[1]:
            end = ticks.pop(0)
            lines[at:end + 1] = ["", *(line.replace("|", "/") for line in lines[at + 1:end]), ""]
        elif lines[at].count("```") % 2 and ticks:
            ticks.pop(0)
    return "\n".join(lines)


class LinkMarkTest(unittest.TestCase):
    """TGLINKMARK1: a line with an address becomes a mark, so the rest of the reply reaches the phone."""

    def sent(self, text, flt=redact, **kw):
        client = Client()
        out.step([reply(1, text)], Log(), client, Clock(), S, redact=flt, **kw)
        return [body for _method, body in client.calls]

    def assert_sent(self, cases):
        for text, shown in cases:
            with self.subTest(text=text):
                self.assertEqual([body["text"] for body in self.sent(text)], [shown])

    def test_neg_no_part_of_the_address_leaves(self):
        for link in ("https://zqhost.example/zqpath?zq=1#zq", "HTTPS://zqhost.example", "www.zqhost.example/zq",
                     "WWW.Zqhost", "WWW.1/zq", "zqhost.com/zqpath", "zqhost.com:8080/zq", "zq@zqhost.com", "10.20.30.40:81/zq",
                     "ftp://zq:zq@zqhost/zq", "https://zqhost.com/zq_(zq)/zq", "https://zqhost.com/zq|zq,zq;zq",
                     "https://zqhost.com/zq\u200bzq", "https://zqhost.com/zq\x1czq", "https://zqhost.com/zq\x85zq",
                     "zqdir/zqfile.py", "zqdir\\zqfile.py", "zqhost.com/zq.py", "zqhost.com.py", "zqhost.py/zq",
                     "zqhost.py?zq=1", "zqhost.py'zq/zq", "zqhost。com", "https://zqhost.com/zq[zq](zq)zq",
                     "https://zqhost.com/zq\\)zq", "javascript:zq", "zqhost:8080", "zqhost.\u24d2om", "mailto:zq"):
            for form in ("bak {} son", "**bak** {} son", "bak ({}). son", "bak \"{}\", son", "bak `{}` son",
                         "bak <{}> son", "bak **{}** son", "[bak]({}) son", "![bak]({} \"zq\") son",
                         "| bak | {} |\n| - | - |\n| x | son |", "bak\r\n{}\r\nson"):
                with self.subTest(link=link, form=form):
                    body, = self.sent("ilk\n\n" + form.format(link) + "\n\nuç")
                    middle = f"bak\n{out.LINK_MARK}\nson" if "\r" in form else out.LINK_MARK
                    self.assertEqual(body["text"], f"ilk\n\n{middle}\n\nuç")

    def test_neg_a_secret_in_a_link_still_withholds_the_reply(self):
        for probe in LEAK_PROBES[:4]:
            for text in (f"bak https://x.com/?a={probe} son", f"[söz](https://x.com/{probe})"):
                self.assertEqual([body["text"] for body in self.sent(text)], [out.HELD_LINE])
        flt = flags(lambda t: "https://x.com/gizli" in t)  # flagged only as written
        self.assertEqual([body["text"] for body in self.sent("bak https://x.com/gizli", flt)], [out.HELD_LINE])

    def test_neg_a_secret_shown_by_a_changed_name_is_held(self):
        self.assertEqual([body["text"] for body in self.sent("a.py: x", flags(lambda t: "a.py" in t))], [out.HELD_LINE])
        self.assertEqual([body["text"] for body in self.sent("a.py: x", flags(lambda t: "(.py)" in t))], [out.HELD_LINE])

    def test_neg_a_bot_key_is_withheld_as_today(self):
        key = "1" * 9 + ":" + "A" * 35  # a bot key the filter missed is no link: the guard withholds it
        self.assertEqual([body["text"] for body in self.sent(f"bak {key}", flags(lambda t: False))], [out.GUARD_LINE])

    def test_neg_the_guard_file_is_unchanged(self):
        """The guard still refuses each raw text itself; only the module's own copy is passed."""
        for text in ("https://x.com", "www.x", "x.com", "10.20.30.40", "a.py", "x.md", "[a](https://x.com)",
                     "javascript:alert(1)", "evil.\u200bcom"):
            got = out.build_request({"chat_id": 4242, "kind": "text", "text": text, "silent": True}, 4242)
            self.assertEqual((type(got) is out.Request, getattr(got, "reason", None)),
                             (False, "token_or_url_in_output"), text)

    def test_neg_a_card_line_is_never_changed(self):
        for text in ("Onay PC'de: a.py sil", "bak https://x.com\nOnay PC'de: a.py sil", "Onay PC'de: x.com\nson",
                     "Onay PC'de: a | b\n- | -\nx.com | c"):
            self.assertEqual([body["text"] for body in self.sent(text)], [out.GUARD_LINE])

    def test_neg_no_line_starts_like_a_card(self):
        """CDX F6 and F7: a mark takes the whole line, and never a part of the next one."""
        self.assert_sent((("[Onay PC'de: sil](https://x.com)", out.LINK_MARK),
                          ("Onay PC'de: a\nx.com sonraki", f"Onay PC'de: a\n{out.LINK_MARK}"),
                          ("x.com\nOnay PC'de: a", f"{out.LINK_MARK}\nOnay PC'de: a")))

    def test_neg_a_table_with_an_address_is_one_mark(self):
        rows = "\n".join(f"| Kalem {n} | {'https://zqhost.com' if n == 7 else 'a.py'} |" for n in range(20))
        top = "| Ad | Yer |\n| --- | --- |\n"
        for text in (top + rows, "| Ad | x.com |\n| - | - |\n| zq | b |", top + "| zq | b |\n| ```\nzq\n``` | x.com |"):
            for end in ("\n", "\r\n"):
                pics = Pics()
                body, = self.sent(f"bak\n\n{text}\n\nson".replace("\n", end), pictures=pics)
                self.assertEqual((body["text"].replace("\r", ""), pics.drawn), (f"bak\n\n{out.LINK_MARK}\n\nson", []))
        pics = Pics()
        self.sent("bak\n" + top + rows.replace("https://zqhost.com", "x.md"), pictures=pics)
        self.assertEqual((len(pics.drawn), len(pics.sent)), (1, 1))  # names alone hold nothing back
        self.assertIn("| Kalem 6 | a (.py) |\n| Kalem 7 | x (.md) |", pics.drawn[0])

    def test_neg_a_chart_with_an_address_is_not_drawn(self):
        """CDX F8: as written, behind a JSON escape, and inside an md fence."""
        for title in ("https://zqhost.com/zq?v=1", "zqhost\\u002ecom", "https:\\/\\/zqhost", "zqhost.\\ud835\\udc1com", "a.py",
                      "www.zq", "zqhost\\u200b.com", "zqhost\\n.com\\nzq.com"):
            chart = CHART.replace("Ciro", title)
            self.assertNotEqual(chart, CHART)
            for text in (chart, "```md\n" + chart + "\n```", chart.rsplit("\n", 1)[0]):
                with self.subTest(text=text):
                    pics = Pics()
                    body, = self.sent(f"bak\nhttps://x.com\n\n{text}", pictures=pics)
                    self.assertEqual(pics.drawn, [])
                    self.assertEqual(body["text"].count(out.LINK_MARK), 2)
                    self.assertNotIn("zq", body["text"])
        pics = Pics()
        body, = self.sent(f"https://x.com\n{CHART.replace('Ciro', 'x.com')}\n{CHART}", pictures=pics)
        self.assertEqual((pics.drawn, body["text"]), ([CHART], f"{out.LINK_MARK}\n[grafik: yukarıda, 1. resim]"))

    def test_neg_a_line_torn_by_a_chart_is_withheld(self):
        for end in ("\r", "\x85", "\u2028", "\x1c"):
            text = f"bak https://zqhost.com/zq{end}zq son"
            self.assertEqual([body["text"] for body in self.sent(text)], [out.LINK_MARK])
            pics = Pics()
            self.assertEqual([body["text"] for body in self.sent(f"{text}\n{CHART}", pictures=pics)], [out.GUARD_LINE])
            self.assertEqual(pics.drawn, [])

    def test_neg_a_table_torn_by_a_chart_is_withheld(self):
        head = "bir\n| zqa | zqb |\n| - | - |\n"
        for end in "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029":
            for rows in (f"| zq |{end}zqtail{end}| zq |\n| x.com | zq |", f"| x.com | zq |\n| zq |{end}zqtail",
                         f"| zq | zq |{end}```{end}zq{end}```\n| x.com | zq |"):
                pics = Pics()
                for port in (None, pics):
                    bodies = self.sent(f"{head}{rows}\n\niki\n{CHART}", pictures=port)
                    self.assertEqual([body["text"] for body in bodies], [out.GUARD_LINE])
                self.assertEqual(pics.drawn, [])

    def test_neg_a_table_with_an_odd_line_end_is_one_mark(self):
        """CLREV-TGLINKMARK1FIX F1: a table is the one the formatter or the phone reads, also without a chart."""
        head, rule, bad, row = "| zqa | zqb |", "| - | - |", "| x.com | zq |", "| zqT | zq |"
        for end in ("\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r\r\n"):
            for text in (f"{head}{end}{rule}\n{row}\n{bad}", f"{head}{end}{rule}{end}{bad}\n{row}",  # the finding's three
                         f"{head}\n{rule}{end}{bad}\n{row}",
                         f"{head}{end}{rule}\r\n{row}\r\n{bad}\r\n{row}",  # a CRLF text with one odd end
                         f"{head}\n{rule}\n{row}{end}{row}\n{bad}", f"{bad}{end}{rule}\n{row}\n{row}",
                         f"{head}{end}{rule}\n{row}\n| ```\nzq\n``` | x.com |"):  # the last is cut by a code block
                pics = Pics()
                for port in (None, pics):
                    with self.subTest(text=text, pictures=port is pics):
                        body, = self.sent(f"bir\n\n{text}\n\niki", pictures=port)
                        self.assertEqual(body["text"].replace("\r", ""), f"bir\n\n{out.LINK_MARK}\n\niki")
                self.assertEqual(pics.drawn, [])

    def test_neg_a_crlf_table_cut_by_a_code_block_is_one_mark(self):
        for text in ("| zqa | zqb |\n| - | - |\n| zq | x.com ```\n| zq | zq |\n```\nson",
                     "| zqa | zqb |\n| - | - |\n| zq | ```\nzq | x.com\n```\nson",
                     "zqa | x.com ```\n- | -\nzq | zq\n```\nson"):
            pics = Pics()
            for port in (None, pics):
                with self.subTest(text=text, pictures=port is pics):
                    body, = self.sent(text.replace("\n", "\r\n"), pictures=port)
                    self.assertEqual(body["text"].replace("\r", ""), f"{out.LINK_MARK}\nson")
            self.assertEqual(pics.drawn, [])

    def test_neg_an_odd_line_end_frees_no_line_and_no_card(self):
        for end in "\r\v\x85\u2028":
            self.assert_sent(((f"bak https://x.com{end}zq son", out.LINK_MARK),
                              (f"| zq | b |{end}| - | - |\n| x.com | b |{end}{end}| zq | b |{end}| - | - |\n| zq | b |",
                               out.LINK_MARK),  # two tables share a line; next: the refused line is in the second only
                              (f"| zq | b |{end}| - | - |\n| zq | b |{end}{end}| zq | b |{end}| - | - |\n| x.com | b |",
                               out.LINK_MARK),
                              (f"Onay PC'de: a | b{end}- | -\nx.com | c", out.GUARD_LINE)))
        self.assert_sent((("| x.com | b |\r| - | - |\nzq\v| zq |", out.LINK_MARK),))  # a row for the formatter only
        table = "| Ad | Yer |\r| - | - |\n| zq | {} |"
        self.assert_sent(((table.format("a.py"), "Ad  Yer\n--  -------\nzq  a (.py)"),  # a name alone holds nothing back
                          (table.format("b") + "\n\nx.com", f"Ad  Yer\n--  ---\nzq  b\n\n{out.LINK_MARK}")))

    def test_neg_text_without_a_link_is_not_touched(self):
        for text in ("a . b", "x ://y", "[a](b) [c] (d)", "3.14 ve 1.2.3", "evil**.com** son", "(1) [2] !", ""):
            self.assertIs(out._links(text), text)

    def test_a_reply_with_one_link_goes_out_with_a_mark(self):
        mark = out.LINK_MARK
        self.assertEqual(mark, "(bu satırda bağlantı var; PC'de bak)")
        self.assert_sent((
            ("bir\nBak https://x.com/a?b=1, sonra gel.\niki", f"bir\n{mark}\niki"),
            ("www.x.com 10.20.30.40\nx.com son\niki", f"{mark}\niki"),  # marks in a row are one
            ("- x.com\n- iki\n- y.com", f"{mark}\n- iki\n{mark}"), ("|x.com|b|\niki", f"{mark}\niki")))
        body, = self.sent("**Bitti**\nhttps://x.com")
        self.assertEqual((body["text"], marked(body)), (f"Bitti\n{mark}", [("bold", "Bitti")]))
        bodies = self.sent("Bak https://x.com", names=lambda key: ("a.md",))
        self.assertEqual([body["text"] for body in bodies], [f"{mark}\nDosya: a[.]md"])

    def test_neg_no_sign_or_word_is_left_beside_the_mark(self):
        """The forms of CDX F1, F2, F3, F4, F5, F9 and CLREV F1, and three that no finding named."""
        for text in ("https://x.com/path?value=~_~", "www.rs", "www.py", "WWW.md", "| bak https://x.com/path|PRIVATE son",
                     "[bak](https://x.com/a\\)PRIVATE)", "[bak](<https://x.com/a>PRIVATE>)", "https://x.com/path[a](y.com)PRIVATE",
                     "[a](x.com)y.com", "self.foo() x", "`os.path.join()` x",
                     "a.py www.rs", "https://x.com/a b.py PRIVATE", "[a.py](https://x.com \"PRIVATE\")"):
            self.assert_sent(((text, out.LINK_MARK),))

    def test_a_file_name_is_shown_without_a_link(self):
        mark = out.LINK_MARK
        self.assert_sent((
            ("a.py ve x.md", "a (.py) ve x (.md)"), ("`talk_tg-out.py`, bitti", "talk_tg-out (.py), bitti"),
            ("a.py'yi aç", "a (.py)'yi aç"), ("(a.PY).", "(a (.PY))."), ("a.py ve x.com", mark), ("a.com", mark),
            ("a.b.py", mark), ("jarvis/a.py", mark), ("a.py/b", mark), ("a@b.py", mark), ("a.py'1", mark), ("**a.py**", mark),
            ("ÖZET.MD", mark), ("a.py:80", mark), ("a" * 61 + ".py", mark)))
        body, = self.sent("**Bitti** a.py")
        self.assertEqual((body["text"], marked(body)), ("Bitti a (.py)", [("bold", "Bitti")]))
        self.assertLessEqual(len(out._ENDINGS), 40)
        self.assertLessEqual({"py", "md", "js", "ts", "sh", "rs"}, out._ENDINGS)
        self.assertFalse({"io", "com", "net", "org", "app", "dev", "zip", "mov", "ai", "co", "me"} & out._ENDINGS)

    def test_crlf_is_formatted(self):
        for end in ("\r\n", "\r", "\n"):
            body, = self.sent(f"**Bitti**{end}- bir{end}- *iki söz*{end}son")
            self.assertEqual((body["text"], marked(body)),
                             ("Bitti\n- bir\n- iki söz\nson", [("bold", "Bitti"), ("italic", "iki söz")]))

    def test_a_reply_of_real_size(self):
        text = "\n".join(f"{n}. **Adım {n}**: `a{n}.py` okundu.\n[kaynak {n}](https://zqhost.com/{n})"
                         for n in range(130))[:tb.REPLY_CAP]
        bodies = self.sent(text)
        shown = "\n".join(body["text"] for body in bodies)
        self.assertGreater(len(bodies), 1)
        self.assertNotIn("zqhost", shown)
        self.assertIn(f"100. Adım 100: a100 (.py) okundu.\n{out.LINK_MARK}\n101. ", shown)
        for odd in ("[](" * 2600, "[a](b.co)" * 880, "a.co " * 1600, "(" * 3990 + "a.co" + ")" * 3990):
            self.assertNotIn("a.co", out._links(odd))

    def test_neg_an_odd_line_end_with_a_refused_line_holds_the_reply(self):
        """PK4TGOUT2: nothing of today's copy changes: a chart makes it GUARD_LINE, and no fence frees a table."""
        block = "\n```\nzqkod\n```\n"
        for end in ODD:
            for text in (f"bak x.com{end}zq", f"{ONE}{end}{TWO}", f"{ONE}{block}{TWO}{end}zq"):
                with self.subTest(text=text):
                    self.assertEqual([body["text"] for body in self.sent(f"{text}\n{CHART}")], [out.GUARD_LINE])
                    self.assertEqual([body["text"] for body in self.sent(text)], [out.LINK_MARK])
            self.assertEqual(out._links(f"{ONE}{block}{TWO}\n\nson{end}zq"), f"{out.LINK_MARK}\n\nson{end}zq")
            self.assertEqual(out._links(f"{ONE}{end}```\nzqkod\n```\n{TWO}"), out.LINK_MARK)
        for fence in ("`\u200b``", "``\u2060`", "\u200b```", "```\u200b", "```p\xady"):  # no fence line is sure
            for gap in (f"\n{fence}\nzqkod\n```\n", f"\n```\nzqkod\n{fence}\n"):
                with self.subTest(gap=gap):
                    self.assertEqual(out._links(f"{ONE}{gap}{TWO}"), out.LINK_MARK)

    def test_neg_backticks_that_are_no_closed_fence_keep_two_tables_one(self):
        """PK4TGOUT2FIX F1: inline, unmatched, quoted, in a list, closed by another length or by a line with more on it."""
        for gap in ("zqkod ```v```", "zqkod ```", "\n```v```\nzqkod", "```\nzqkod", "> ```\nzqkod\n> ```", "- ```\nzqkod\n```",
                    "```\nzqkod\n````", "````\nzqkod\n```", "```\nk\n``` zqkod", "```\nk\n```\nzqkod ```v```",
                    "```\nk\n```\n```\nzqkod", "\nzqkod | 1\n```\nk\n```", "```\nk\n```\nzqkod | 1", "```p`y\nzqkod\n```",
                    "zqkod\n```\nk\n```"):
            for text in (f"{ONE}\n{gap}\n{TWO}", f"{TWO}\n{gap}\n{ONE}"):
                for form in (text, text.replace("\n", "\r\n")):
                    with self.subTest(text=form):
                        self.assertEqual(out._links(form), out.LINK_MARK)
                        self.assertEqual([body["text"] for body in self.sent(form, clean)], [out.LINK_MARK])
        self.assertTrue(out._apart("\n```\nk\n```\n"))
        for gap in ("k\n```\nk\n```\n", "\n```\nk\n```\nk", "```k```", "\n"):  # text on a line of a table, or no line
            self.assertFalse(out._apart(gap), gap)

    def test_neg_rows_without_a_header_row_are_no_second_table(self):
        """PK4TGOUT2FIX2 F1: after the block, before it, and next to a third table; what main held stays held."""
        rule, block = "| - | - |\n| zqrow |", "\n```\nzqkod\n```\n"
        for rows in (rule, f"\n{rule}", f"söz\n{rule}", f"| - | - |\n{rule}", f"| zqa |\n{rule}", f"| zqa | zqb | zqc |\n{rule}",
                     f"zqa\n{rule}", f"    | zqa | zqb |\n{rule}", f"| zqa | zqb |\n    {rule}", f"\t| zqa | zqb |\n{rule}",
                     "- | -\nzqrow | 1", "| :-: |\n| zqrow | 1 |", "|-|\n|zqrow|", f"\u3000| zqa | zqb |\n{rule}",
                     "| - | -\u200b |\n| zqrow |", "zqa\n| - |\n| zqrow | 1 |", "| zqa | zqb |\n| -\u200b | - |\n| zqrow |",
                     "zqrow | 5\n- | -\nzqa | 6 | 7", "zqrow | 5\n-- | --\nzqa | 6 | 7", "# zqrow | x\n- | -\nb | 1 | 2",
                     "> zqrow | x\n|-|-|\n| b |", "- zqrow | x\n|-|-|\n| b |", "1. zqrow | x\n|-|-|\n| b |",
                     f"{ONE}\n\n{rule}", f"{ONE}\n \n{rule}", f"{TWO}\n\n{rule}"):
            for text in (f"{TWO}{block}{rows}", f"{rows}{block}{TWO}", f"{TWO}{block}{rows}{block}{ONE}",
                         f"{ONE}{block}{rows}{block}{TWO}", f"{TWO}{block}{ONE}{block}{rows}", f"{rows}{block}{ONE}{block}{TWO}"):
                for form in ("\n" + text, ("\n" + text).replace("\n", "\r\n")):
                    with self.subTest(text=form):
                        body, = self.sent(form, clean)
                        self.assertIn(out.LINK_MARK, body["text"])
                        self.assertNotRegex(body["text"], "zqrow|zqkod|zq1|x.com")
        # such rows with no fence next to them, which the phone reads as a whole table, join the refused ones too
        self.assertEqual(out._links(f"| - | - |\n| - | - |\n| zqa | 1 |\n\n{ONE}{block}{TWO}"),
                         f"| - | - |\n| - | - |\n| zqa | 1 |\n\n{out.LINK_MARK}")
        # a whole table one blank line below such rows is a table of its own, as in main; the rows stay held
        self.assertEqual(out._links(f"{TWO}{block}{rule}\n\n{ONE}"), f"{out.LINK_MARK}\n\n{ONE}")
        self.assertEqual(out._links(f"{TWO}{block}{rule}\n\n{TWO}"), f"{out.LINK_MARK}\n\n{out.LINK_MARK}")

    def test_neg_only_spaces_and_tabs_make_a_line_blank(self):
        """PK4TGOUT2FIX2 F2: under the first table, and after or before a fence; text under such a line is its row."""
        for blank in BLANKS:
            for gap in (f"{blank}\nzqkod\n```\nk\n```", f"{blank}\n```\nzqkod\n```", f"```\nzqkod\n```{blank}",
                        f"{blank}```\nzqkod\n```", f"```\nzqkod\n{blank}```"):
                for one, two in ((ONE, TWO), (TWO, ONE)):
                    for end in ("\n", "\r\n"):
                        text = f"{one}\n{gap}\n{two}".replace("\n", end)
                        with self.subTest(text=ascii(text)):
                            self.assertEqual(out._links(text), out.LINK_MARK)
        for fence in ("    ```", "\t```", "  \t```"):  # code in Markdown, no fence
            for gap in (f"\n{fence}\nzqkod\n```", f"\n```\nzqkod\n{fence}"):
                self.assertEqual(out._links(f"{TWO}\n{gap}\n{ONE}"), out.LINK_MARK, gap)
        hidden = TWO.replace("| - |", "| -\u200b |")  # a table only without the hidden character
        self.assertEqual(out._links(f"{hidden}\n\u2060\nzqkod\n```\nk\n```\n{ONE}"), out.LINK_MARK)
        self.assertNotIn("zqkod", out._links(f"\u2060\n{TWO}\n```\nzqkod\n```\n{ONE}"))  # anywhere in the reply

    def test_neg_an_unseen_character_anywhere_joins_the_tables(self):
        """PK4TGOUT2FIX3: the reply is read as before row 72; without the character its tables stay apart."""
        parts = ("söz zqs\n\n", "| zqa | zqb |\n", "| - | - |\n", "| x.com |\n", "```\n", "zqkod\n", "```\n",
                 "| zqc | zqd |\n", "| - | - |\n", "| zq1 |\n", "\nson")
        plain = "".join(parts)
        self.assertEqual(out._links(plain), f"söz zqs\n\n{out.LINK_MARK}\n```\nzqkod\n```\n{''.join(parts[7:])}")
        self.assertIn("zq1", self.sent(plain, clean)[0]["text"])
        for char in UNSEEN:
            for n, part in enumerate(parts):
                for at in range(len(part)):
                    text = "".join((*parts[:n], part[:at], char, part[at:], *parts[n + 1:]))
                    for form in (text, text.replace("\n", "\r\n")):
                        with self.subTest(text=ascii(form)):
                            new = [body["text"] for body in self.sent(form, clean)]
                            if char != "\ufe0f":  # the guard keeps it: main itself reads another table with it
                                self.assertNotRegex("".join(new), r"zq[abcd1]|zqkod|x\.com")
                            if char == "\ufe0f" or n not in (2, 4, 6, 8):  # there rows 70 and 73 hold more than main
                                with mock.patch.object(out, "_read_tables", old_read_tables):
                                    self.assertEqual(new, [body["text"] for body in self.sent(form, clean)])

    def test_neg_a_header_row_only_as_written_sends_no_row(self):
        """CDX-PK4TGOUT2FIX2 F1, word for word: the row under the block is no header row for who does not see Z."""
        first, second = "| A | B |\n| - | - |\n| x.com | 1 |", "| zq |{}\n| - | - |\n| secret |"
        for char in UNSEEN:
            text = f"{first}{char}\n```\nk\n```\n{second.format(char)}"
            with self.subTest(text=ascii(text)):
                self.assertEqual([body["text"] for body in self.sent(text, clean)], [out.LINK_MARK])

    def test_what_a_header_row_is(self):
        for pair, headed in (("| a | b |\n| - | - |", True), ("a | b\n- | -", False), ("| a | b |\n- | -", False),
                             ("# a | b\n| - | - |", False), ("   | a |\n  |-|", True), ("| a | b |\n| c | d |", False),
                             ("| a | b |", False), ("| - | - |\n| - | - |", False), ("a\n| - |", False),
                             ("| a |\n| - | - |", False), ("    | a |\n| - |", False)):
            with self.subTest(pair=pair):
                self.assertIs(out._headed(pair.split("\n"), 0), headed)

    def test_a_real_second_table_stays_apart(self):
        """PK4TGOUT2FIX2: the blank lines, fences and header rows that Markdown knows still part two tables."""
        for blank in ("", "  ", "\t", " \t "):
            for gap in (f"{blank}\nzqkod\n```\nk\n```", f"```\nzqkod\n```{blank}", f"   ```\nzqkod\n  ```\n{blank}"):
                for two in (ONE, f"söz\n{ONE}", ONE.replace("| - | - |", "|:--|--:|"), "   " + ONE):
                    with self.subTest(gap=gap, two=two):
                        self.assertEqual(out._links(f"{TWO}\n{gap}\n{two}"), f"{out.LINK_MARK}\n{gap}\n{two}")

    def test_neg_a_fence_that_is_not_sure_elsewhere_keeps_two_tables_one(self):
        """PK4TGOUT2FIX: a block opened before the first table is code to its end on the PC; the phone sees the tables."""
        for front, back in (("````\n", ""), ("````\n", "\n\n```"), ("söz ``` k ```\n\n", ""), ("", "\n\n```\nk")):
            for one, two in ((ONE, TWO), (TWO, ONE)):
                for end in ("\n", "\r\n"):
                    text = f"{front}{one}\n```\nzqkod\n```\n{two}{back}".replace("\n", end)
                    with self.subTest(text=text):
                        for body in self.sent(text, clean):
                            self.assertNotRegex(body["text"], "zq|x.com")

    def test_neg_a_tilde_line_keeps_two_tables_one(self):
        """PK4TGOUT2FIX F2: the phone knows no tilde fence; with and without a character that the guard does not see."""
        for opens, ends in (("~~~\u200b", "~~~"), ("~~~", "\u2060~~~"), ("~\u200b~~", "~~~"), ("~~~", "~~~"), ("~~~~py", "~~~~"),
                            ("> ~~~\xad", "> ~~~")):
            for gap in (f"{opens}\n```\nzqkod\n```\n{ends}", f"{opens}\nk\n{ends}\n```\nzqkod\n```"):
                for end in ("\n", "\r\n"):
                    text = f"{ONE}\n{gap}\n{TWO}".replace("\n", end)
                    with self.subTest(text=text):
                        self.assertEqual(out._links(text), out.LINK_MARK)

    def test_neg_a_hidden_character_on_a_chart_fence_keeps_two_tables_one(self):
        """PK4TGOUT2FIX F3: the chart is a line of its own by then, so the reply as it arrived is asked, on each way out."""
        tables = f"{ONE}\n```\nzqkod\n```\n{TWO}"
        for chart in ("```chart \u200b\n{}\n```", "```chart\n{}\n```\u2060", "```\u200bchart\n{}\n```", "~~~chart\xad\n{}\n~~~",
                      "~~~chart\n{}\n~~~"):
            for text in (f"{chart}\n{tables}", f"{tables}\n\n{chart}"):
                if text.startswith("```chart\n{}\n```\u2060"):
                    continue  # that line closes nothing: the first table is the chart's own text
                with self.subTest(text=text):
                    for body in self.sent(text, clean):
                        self.assertNotRegex(body["text"], "zq|x.com")
                    self.assertNotRegex(out._swap(text, lambda *_: "resim"), "zq|x.com")
        self.assertIn("zqkod", self.sent(f"```chart\n{{}}\n```\n{tables}", clean)[0]["text"])  # a plain one frees them

    def test_neg_a_hidden_character_in_a_run_of_backticks_marks_the_reply(self):
        """PK4TGOUT2FIX F4: with and without it the code is not the same, so nobody knows which row is a table's."""
        rows = "| A | B |\n| -\u200b | - |\n| x.com | 1 |\n| zqrow | 2 |"
        for fence in ("`\u200b``", "``\u2060`", "`\xad`\ufeff`", "`\x7f```"):
            for text in (f"{fence}\n{rows}\n```", f"```\n{rows}\n{fence}", f"söz {fence}\n{rows}\n```", f"{fence}\n{rows}"):
                with self.subTest(text=text):
                    self.assertEqual(out._links(text), out.LINK_MARK)
        self.assertEqual(out._links("`a`\u200b`b` zq\n\nx.com"), f"`a`\u200b`b` zq\n\n{out.LINK_MARK}")  # no code block
        self.assertEqual(out._links("`\u200b``\nzq\n```"), "`\u200b``\nzq\n```")  # nothing refused

    def test_neg_a_block_that_cuts_a_table_frees_no_row(self):
        for text in ("| A | B |\n| - | - |\n| 1 | 2 |\n```| c\nk\n```\n| zq | x.com |",  # a cell on the fence line
                     "| A | B |\n| - | - |\n| 1 | ```\nk\n``` |\n| zq | x.com |"):  # the block opens in a row
            for form in (text, text.replace("\n", "\r\n")):
                with self.subTest(text=form):
                    self.assertEqual(out._links(form), out.LINK_MARK)

    def test_neg_a_card_line_between_two_tables_withholds_the_reply(self):
        text = f"{ONE}\n```\n{out._CARD_LINE} zq\n```\n{TWO}"
        self.assertEqual([body["text"] for body in self.sent(text)], [out.GUARD_LINE])

    def test_neg_the_new_copy_never_sends_what_the_old_one_held(self):
        rng, fewer, more = random.Random(20270101), 0, 0
        def words(text):
            requests = out._requests(text, "reply:r1", 4242, clean)
            return set(re.findall(r"zq\d+", "\n".join(request.body["text"] for request in requests)))
        for n in range(6500):
            text = made_up(rng)
            new = words(text)
            with mock.patch.object(out, "_read_tables", old_read_tables):
                old, allowed = words(text), words(without_clean_fences(text))
            fewer += bool(old - new)
            if not new - old:
                continue
            more += 1  # row 72 only: a table of a plain reply with no refused cell of its own, or what is around it
            lines = text.replace("\r\n", "\n").split("\n")
            with self.subTest(n=n, text=ascii(text)[:400]):
                self.assertFalse(set(text.replace("\r\n", "\n")) & set(ODD))
                self.assertFalse(set(text) & set(UNSEEN))
                self.assertEqual(out._visible(text), text.replace("\r\n", "\n"))
                self.assertNotIn(out._CARD_LINE, text)
                self.assertNotIn("~~~", text)
                self.assertLessEqual(new - old, allowed)
                for word in new - old:
                    at, = [i for i, line in enumerate(lines) if re.search(rf"{word}(?!\d)", line)]
                    rows = [at]
                    if "|" in lines[at] and "```" not in lines[at]:  # the rows that touch it, up to a fence line
                        for step in (-1, 1):
                            i = at + step
                            while 0 <= i < len(lines) and "|" in lines[i] and "```" not in lines[i]:
                                rows.append(i)
                                i += step
                    self.assertNotIn("x.com", " ".join(lines[i] for i in rows))
        self.assertGreater(fewer, 50)  # both changes of the text are in the made-up replies
        self.assertGreater(more, 50)

    def test_zero_width_delimiter_leaks_no_row(self):
        for zw in ("\u200b", "\u200d", "\u2060", "\ufeff", "\xad", "\x7f"):
            for rule in (f"| -{zw} | - |", f"| - | -{zw}- |", f"|{zw} - | - |"):
                for end in ("\n", "\r\n"):
                    text = f"bir\n| zqa | zqb |\n{rule}\n| x.com | zq |\n| zqT | zq |\n\nson".replace("\n", end)
                    self.assertEqual([body["text"] for body in self.sent(text)], [f"bir\n{out.LINK_MARK}\n\nson"])
        clean_table = "bir\n| zqa | zqb |\n| -\u200b | - |\n| zq1 | zq2 |\n\nson"
        self.assertNotIn(out.LINK_MARK, self.sent(clean_table)[0]["text"])

    def test_tables_around_a_fence_stay_apart(self):
        for gap in ("\n\n```\nzqkod\n```\n\n", "\n```\nzqkod\n```\n", "\n```\nzq | kod\n```\n",
                    "\n\nsöz:\n```py\nzqkod\n```\nsöz\n", "\n````\nzqkod\n````\n```\nk\n```\n"):
            for end in ("\n", "\r\n"):
                for text, shown in ((f"{ONE}{gap}{TWO}", f"{ONE}{gap}{out.LINK_MARK}"),
                                    (f"{TWO}{gap}{ONE}", f"{out.LINK_MARK}{gap}{ONE}")):
                    with self.subTest(text=text, end=end):
                        self.assertEqual(out._links(text.replace("\n", end)).replace("\r\n", "\n"), shown)
                        body, = self.sent(text.replace("\n", end))
                        self.assertEqual([body["text"].count(part) for part in ("zq1", "kod", "x.com", out.LINK_MARK)],
                                         [1, 1, 0, 1])

    def test_a_long_reply_is_read_in_one_pass(self):
        """One table scan of an ordinary reply, six at most whatever it holds: the work grows as the text does."""
        with mock.patch.object(out, "_tables", side_effect=out._tables) as scan:
            out._links(f"{ONE}\n```\nzqkod\n```\n{TWO}")
        self.assertEqual(scan.call_count, 1)
        for part in (f"{ONE}\n```\nzqkod\n```\n{TWO}\n\n", "| a | b |\n| -\u200b | - |\n| x.com | c |\n", "```\n| a\n",
                     "a\r| b |\x85| - |\n```\u200b\n", "| - | - |\n", "x.com \u200b"):
            text = (part * 8000)[:8000]
            with self.subTest(part=part):
                with mock.patch.object(out, "_tables", side_effect=out._tables) as scan:
                    out._links(text)
                self.assertLessEqual(scan.call_count, 6)
                self.assertLessEqual(sum(len(call.args[0]) for call in scan.call_args_list), 6 * len(text))
                took = []
                for _ in range(5):  # processor time, the best of five: the load of the machine is not in it
                    start = time.process_time()
                    out._links(text)
                    took.append(time.process_time() - start)
                self.assertLess(min(took), 0.2)


MESSAGE = 4000  # the characters of one Telegram message (jarvis.talk_outbound.CAPS)
BOOKS = ("a.xlsx", "B.XLSX", "c.xlsx", "d.md")
STATES = ("verified", "unverified", "", "verified")
NAMES_LINE = "\nDosya: a[.]xlsx, B[.]XLSX, c[.]xlsx, d[.]md"
STATE_LINE = ("\nDosya: a[.]xlsx (doğrulandı), B[.]XLSX (üretildi, doğrulanmadı), c[.]xlsx (bilinmiyor), d[.]md")


class StateLineTest(unittest.TestCase):
    """XLSXPHONE1: the check state of a written workbook stands on the "Dosya:" line; any doubt leaves the names."""

    def bodies(self, text="cevap", flt=clean, files=BOOKS, states=lambda _key, _names: STATES, **kw):
        log, client, _events = ports()
        out.step([reply(1, text)], log, client, Clock(), S, redact=flt, names=lambda _key: files, states=states, **kw)
        return [body for _method, body in client.calls]

    def texts(self, *args, **kw):
        return [body["text"] for body in self.bodies(*args, **kw)]

    def test_bad_state_falls_back_to_names_only(self):
        word = type("Word", (str,), {})("verified")
        pair = type("Pair", (tuple,), {})(STATES)
        for bad in (None, (), list(STATES), "vvvv", 5, {}, pair, STATES[:3], STATES + ("",), (None,) * 4, (1,) * 4,
                    ([],) * 4, (b"verified",) * 4, STATES[:3] + (word,), STATES[:3] + ("VERIFIED",),
                    STATES[:3] + ("verified ",), STATES[:3] + ("doğrulandı",), ("failed",) + STATES[1:]):
            with self.subTest(states=repr(bad)):
                self.assertEqual(self.texts(states=lambda _key, _names: bad), ["cevap" + NAMES_LINE])

        def boom(_key, _names):
            raise RuntimeError("states")
        for port in (None, boom, lambda: STATES, 5):
            with self.subTest(port=repr(port)):
                self.assertEqual(self.texts(states=port), ["cevap" + NAMES_LINE])

    def test_longer_line_never_adds_a_message(self):
        longest = MESSAGE - len(STATE_LINE)
        self.assertEqual(self.texts("x" * longest), ["x" * longest + STATE_LINE])
        self.assertEqual(self.texts("x" * (longest + 1)), ["x" * (longest + 1) + NAMES_LINE])
        full = MESSAGE - len(NAMES_LINE)
        for size in (longest - 1, longest + 2, full, full + 1, MESSAGE, MESSAGE + 1):
            with self.subTest(size=size):
                self.assertEqual(len(self.texts("x" * size)), len(self.texts("x" * size, files=())))

    def test_a_line_that_does_not_arrive_whole_is_dropped(self):
        real = out.plan_mirror
        for lost, want in (("doğrulandı", "cevap" + NAMES_LINE), ("Dosya", "cevap")):
            with self.subTest(lost=lost), mock.patch.object(
                    out, "plan_mirror", lambda entry: [dict(a, text=a["text"].replace(lost, "")) for a in real(entry)]):
                self.assertEqual(self.texts(), [want])

    def test_flagged_line_is_dropped(self):
        for word in ("doğrulandı", "üretildi", "bilinmiyor", "a[.]xlsx (", "a.xlsx ("):
            with self.subTest(flagged=word):
                self.assertEqual(self.texts(flt=flags(lambda text: word in text)), ["cevap" + NAMES_LINE])
        self.assertEqual(self.texts(flt=flags(lambda text: "Dosya" in text)), ["cevap"])

    def test_a_label_never_hides_what_the_names_line_alone_shows(self):
        for part in ("a.xlsx, B", "a[.]xlsx, B"):  # the labels stand between the two names
            with self.subTest(part=part):
                self.assertEqual(self.texts(flt=flags(lambda text: part in text)), ["cevap"])

    def test_formatted_text_passes_the_filter_beside_every_line(self):
        # "**ki** li" is "ki li" only once the markup is gone, so only the formatted scan can see the pair
        for tail in (NAMES_LINE, NAMES_LINE.replace("[.]", ".")):
            with self.subTest(tail=tail):
                self.assertEqual(self.texts("**ki** li", flt=flags(lambda text: "ki li" + tail in text)),
                                 ["**ki** li" + STATE_LINE])

    def test_a_state_line_that_spoils_the_markup_gives_way_to_the_names_line(self):
        body, = self.bodies("**ki** li", flt=flags(lambda text: "ki li" in text and "doğrulandı" in text))
        self.assertEqual((body["text"], marked(body)), ("ki li" + NAMES_LINE, [("bold", "ki")]))

    def test_state_is_on_the_file_line(self):
        self.assertEqual(self.texts(), ["cevap" + STATE_LINE])
        self.assertEqual(self.texts(flt=redact), ["cevap" + STATE_LINE])
        body, = self.bodies("**Bitti**")
        self.assertEqual((body["text"], marked(body)), ("Bitti" + STATE_LINE, [("bold", "Bitti")]))
        parts = self.texts("x" * (MESSAGE + 50))
        self.assertEqual([STATE_LINE in part for part in parts], [False, True])

    def test_a_reply_without_a_workbook_keeps_its_line(self):
        self.assertEqual(self.texts(files=("a.md", "b.xlsx.csv"), states=lambda *_a: ("verified", "unverified")),
                         ["cevap\nDosya: a[.]md, b[.]xlsx[.]csv"])

    def test_the_port_is_asked_with_the_key_and_the_same_names(self):
        seen = []
        self.texts(states=lambda key, names: seen.append((key, names)) or STATES)
        self.assertEqual([key for key, _names in seen], ["reply:r1"])
        self.assertIs(seen[0][1], BOOKS)

    def test_resend_shows_the_state_too(self):
        log, client, _events = ports()
        out.resend("reply:r1", [reply(1)], log, client, Clock(), S, redact=clean, names=lambda _key: BOOKS,
                   states=lambda _key, _names: STATES)
        self.assertEqual([body["text"] for _method, body in client.calls], ["cevap" + STATE_LINE])

    def test_the_files_still_follow_by_their_plain_names(self):
        docs = Docs()
        self.texts(documents=docs)
        self.assertEqual([name for name, _chat in docs.sent], list(BOOKS))

    def test_the_words_are_the_window_s(self):
        self.assertEqual(out._STATE_LABELS, view.STATE_LABELS)
        self.assertEqual(set(out._STATE_LABELS), set(face_port.CHIP_STATES))
        for name in BOOKS + ("x.xlsx.md", "xlsx", "a.xls", "a.XlSx"):
            with self.subTest(name=name):
                self.assertEqual(out._stated((name,), ("verified",)) != (name,), face_port.is_workbook(name))



RECORD = ("claude-opus-5-6", "high")
SIGN = "\nOpus 5.6 · yüksek"


class ModelLineTest(unittest.TestCase):
    """TGMODELLINE1: one last line says which model and effort wrote the reply; any doubt leaves the copy as it was."""

    def bodies(self, text="cevap", flt=clean, record=RECORD, kind="reply", **kw):
        log, client, _events = ports()
        kw.setdefault("models", lambda _key: record)
        out.step([reply(1, text, kind)], log, client, Clock(), S, redact=flt, **kw)
        return [body for _method, body in client.calls]

    def texts(self, *args, **kw):
        return [body["text"] for body in self.bodies(*args, **kw)]

    def test_neg_an_unknown_model_gives_no_line(self):
        word, pair = type("Word", (str,), {}), type("Pair", (tuple,), {})
        for bad in (None, "", (), RECORD[:1], RECORD + ("",), list(RECORD), pair(RECORD), 5, (None, "high"),
                    (word(RECORD[0]), "high"), (RECORD[0], word("high")), (RECORD[0], None), (RECORD[0], ["high"]),
                    ("", "high"), ("opus", "high"), ("claude-opus", "high"), ("claude-foo-5-6", "high"),
                    ("gpt-5.6-sol", "high"), ("Claude-opus-5-6", "high"), ("claude-opus-5-6 ", "high"),
                    ("claude-opus-5-6\n", "high"), ("claude-opus-5-6-gizli", "high"), ("claude-opus-5-6[2m]", "high"),
                    ("x claude-opus-5-6", "high"), ("claude-opus-٥", "high"), ("claude-opus-5-6", "HIGH"),
                    ("claude-opus-5-6", "yüksek"), ("claude-opus-5-6", "high "), ("claude-opus-5-6", "ultra")):
            with self.subTest(record=repr(bad)):
                self.assertEqual(brain_sign.sign(bad), "")
                self.assertEqual(self.texts(record=bad), ["cevap"])

        def boom(_key):
            raise RuntimeError("models")
        for port in (None, boom, lambda: RECORD, 5):
            with self.subTest(port=repr(port)):
                self.assertEqual(self.texts(models=port), ["cevap"])

    def test_neg_an_instant_answer_and_a_receipt_have_no_line(self):
        # no call wrote them, so they have no record: an instant answer, a receipt and the evening summary are replies
        self.assertEqual(self.texts("Saat 14:05", models=lambda key: {"reply:r2": RECORD}.get(key)), ["Saat 14:05"])
        # and what is no reply never has the line, even beside a port that answers for every key
        for kind in ("failed", "refused"):
            with self.subTest(kind=kind):
                self.assertEqual(self.texts(kind=kind), self.texts(kind=kind, models=None))
        log, client, _events = ports()
        lines = [reply(n) for n in range(1, 60)]
        out.step(lines, log, client, Clock(), S, redact=clean, models=lambda _key: RECORD,
                 cards=lambda: [("c1", "Kart", None)])
        sent = [body["text"] for _method, body in client.calls]
        self.assertIn("59 cevap PC'de bekliyor", sent)
        self.assertFalse([text for text in sent if "Opus" in text])

    def test_neg_a_card_has_no_line(self):
        def run(**kw):
            log, client, _events = ports()
            markup = {"inline_keyboard": [[{"text": "Onayla", "callback_data": "ok"}]]}
            out.step([], log, client, Clock(), S, redact=clean, cards=lambda: [("c1", "Kart", markup)], **kw)
            return client.calls
        self.assertEqual(run(models=lambda _key: RECORD), run())

    def test_neg_the_line_is_that_of_the_answer_and_not_of_the_setting(self):
        log, client, _events = ports()
        records, seen = {"reply:r1": ("claude-haiku-4-5-20251001", ""), "reply:r2": ("claude-fable-5-2", "max")}, []
        settings = dict(S, model="claude-opus-5-6", effort="high", family="opus")
        out.step([reply(1, "bir"), reply(2, "iki"), reply(3, "üç")], log, client, Clock(), settings, redact=clean,
                 models=lambda key: seen.append(key) or records.get(key))
        self.assertEqual([body["text"] for _method, body in client.calls],
                         ["bir\nHaiku 4.5", "iki\nFable 5.2 · en yüksek", "üç"])
        self.assertEqual(seen, ["reply:r1", "reply:r2", "reply:r3"])

    def test_neg_a_held_or_refused_copy_has_no_line(self):
        self.assertEqual(self.texts(flt=flags(lambda text: "cevap" in text)), [out.HELD_LINE])
        self.assertEqual(self.texts("cevap" + SIGN, flt=flags(lambda text: True)), [out.HELD_LINE])

    def test_the_line_passes_the_filter_beside_the_text(self):
        for text in ("cevap", "**ki** li"):
            with self.subTest(text=text):
                want = self.texts(text, models=None)
                self.assertEqual(self.texts(text, flt=flags(lambda t: SIGN in t)), want)
                self.assertEqual(self.texts(text, flt=flags(lambda t: "a.xlsx" in t and SIGN in t),
                                            names=lambda _key: BOOKS), self.texts(text, names=lambda _key: BOOKS,
                                                                                models=None))
        # the line must be clean beside every list of files the copy may end with, also the one that is not sent
        kw = {"names": lambda _key: BOOKS, "states": lambda _key, _names: STATES}
        self.assertEqual(self.texts(flt=flags(lambda t: t.endswith(NAMES_LINE + SIGN)), **kw), ["cevap" + STATE_LINE])
        # a pair that only the text without the line shows is still seen
        self.assertEqual(self.texts("**ki** li", flt=flags(lambda t: t.endswith("ki li"))), ["**ki** li" + SIGN])
        self.assertEqual(self.texts(flt=redact), ["cevap" + SIGN])

    def test_a_line_that_does_not_arrive_whole_is_dropped(self):
        real = out.plan_mirror
        for text in ("cevap", "**cevap**"):
            with self.subTest(text=text), mock.patch.object(
                    out, "plan_mirror", lambda entry: [dict(a, text=a["text"].replace("yüksek", "")) for a in real(entry)]):
                self.assertEqual(self.texts(text)[0].strip("*"), "cevap")

        def refuse(entry):
            if SIGN in entry["text"]:
                raise ValueError("plan")
            return real(entry)
        with mock.patch.object(out, "plan_mirror", refuse):
            self.assertEqual(self.texts(), ["cevap"])

    def test_a_long_answer_has_the_line_once_at_the_end(self):
        for text in ("x" * (MESSAGE + 50), "**Bitti** " + "x " * (MESSAGE - 500)):
            with self.subTest(text=text[:9]):
                parts = self.texts(text)
                self.assertGreater(len(parts), 1)
                self.assertEqual([part.count(SIGN) for part in parts], [0] * (len(parts) - 1) + [1])
                self.assertTrue(parts[-1].endswith(SIGN))

    def test_the_line_fits_into_the_message_limit(self):
        longest = MESSAGE - len(SIGN)
        self.assertEqual(self.texts("x" * longest), ["x" * longest + SIGN])
        self.assertEqual(self.texts("x" * (longest + 1)), ["x" * (longest + 1)])  # the line gives way, not the limit
        for size in (longest + 2, MESSAGE, MESSAGE + 1, 2 * MESSAGE - 5, 2 * MESSAGE):
            with self.subTest(size=size):
                parts = self.texts("x" * size)
                plain = self.texts("x" * size, models=None)
                self.assertEqual((len(parts), len(plain) > 1), (len(plain), size > MESSAGE))
                self.assertTrue(all(len(part) <= MESSAGE for part in parts))

    def test_the_line_stands_after_the_files_and_stays_with_the_text(self):
        docs, pics = Docs(), Pics()
        body, = self.bodies("**Bitti**", names=lambda _key: BOOKS, states=lambda _key, _names: STATES, documents=docs)
        self.assertEqual((body["text"], marked(body)), ("Bitti" + STATE_LINE + SIGN, [("bold", "Bitti")]))
        self.assertEqual([name for name, _chat in docs.sent], list(BOOKS))
        text = "Bak:\n```chart\n{}\n```\nson"
        self.assertEqual(self.texts(text, pictures=pics)[-1], self.texts(text, pictures=Pics(), models=None)[-1] + SIGN)

    def test_the_line_gives_way_before_the_files_and_the_markup(self):
        full = MESSAGE - len(STATE_LINE)
        kw = {"names": lambda _key: BOOKS, "states": lambda _key, _names: STATES}
        self.assertEqual(self.texts("x" * full, **kw), ["x" * full + STATE_LINE])
        body, = self.bodies("**ki** li", flt=flags(lambda text: "\nOpus" in text and "**" not in text))
        self.assertEqual((body["text"], marked(body)), ("ki li", [("bold", "ki")]))

    def test_resend_has_the_line_too(self):
        log, client, _events = ports()
        out.resend("reply:r1", [reply(1)], log, client, Clock(), S, redact=clean, models=lambda _key: RECORD)
        self.assertEqual([body["text"] for _method, body in client.calls], ["cevap" + SIGN])

    def test_the_words_are_the_window_s(self):
        header = (ROOT / "jarvis" / "face" / "qml" / "Header.qml").read_text(encoding="utf-8")
        body = header.partition("function effortName(effort) {")[2].partition("}")[0]
        words = dict(re.findall(r'effort === "([a-z]+)" \? "([^"]+)"', body))
        self.assertEqual(set(words), set(view._BRAIN_EFFORTS))
        self.assertEqual({k: v[0].lower() + v[1:] for k, v in words.items()},
                         {k: v for k, v in brain_sign.EFFORT_WORDS.items() if k})
        for family in view._BRAIN_FAMILIES:
            for effort in view._BRAIN_EFFORTS:
                self.assertEqual(brain_sign.sign((f"claude-{family}-5[1m]", effort)),
                                 f"{display_model_name(f'claude-{family}-5')} · {brain_sign.EFFORT_WORDS[effort]}")


if __name__ == "__main__":
    unittest.main()
