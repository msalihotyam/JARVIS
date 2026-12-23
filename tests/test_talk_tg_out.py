"""TALKDLV1: Telegram text out sends the phone copy of each reply at most once (fake ports only)."""

import ast
import types
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from jarvis import talk_boundary as tb
from jarvis import talk_tg_out as out
from jarvis import talk_tg_wire as wire
from jarvis.face import local_service
from jarvis.talk_redact import FIXED_LINE, redact
from jarvis.telegram_client import Failed, Ok, Refused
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
        self.assertEqual(imported, {"dataclasses", "jarvis", "jarvis.talk_mirror", "jarvis.telegram_out",
                                    "jarvis.tg_format"})
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse(names & {"print", "open", "logging", "logger", "log_text", "environ", "getenv", "socket"})
        for banned in ("token", "def heartbeat", "project_folders", "talk_redact", "telegram_client", "urllib",
                       "requests.", "http.client", "jarvis.db"):
            self.assertNotIn(banned, source.lower())


TABLE = "| **Ad:** | Salih |\n| **Bağlantı:** | javascript:alert(1) |"  # TGLINKMD1: "**Ad:**" passes, the scheme run is refused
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
            self.assert_as_written(f"**a**{end}~~~{end}b{end}~~~", f"**a**{end}```py{end}b{end}```")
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


if __name__ == "__main__":
    unittest.main()
