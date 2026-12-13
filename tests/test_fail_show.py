"""FAILSHOW1: a failed brain turn's system row is one short Turkish word for its kept FAILCODE1 code.

The host is the real service_host.build over a temp root with a fake brain port, the in-process net
server (remote view) and port.LOCAL_DEVICE (local view); the phone copy runs the real talk_tg_out.step
over a fake client. No real brain, model, network, data/ or real talk/ folder.
"""
from __future__ import annotations

import itertools
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from jarvis import brain_port, talk_tg_out
from jarvis.face import local_service, net_server, port, service_config, service_host, wire
from jarvis.face.port import Command
from jarvis.talk_boundary import FAILED_TEXT
from jarvis.telegram_client import Ok
from tests import adversarial
from tests.test_face_host_feed import NOW, make_root
from tests.test_face_host_parity import Transcriber, _speaking_tts
from tests.test_face_local_service import until
from tests.test_face_net_server import TAIL, FakeConn, req
from tests.test_talk_tg_out import S, Clock, Log, clean, reply

COUNTERS = brain_port.Counters(0, 0.0, 0, 0)
# probe strings a failure may carry: exception text, a path, CLI output, the raw code word
PROBES = ("port fell over", "C:\\talk\\secret", "/usr/bin/claude", "Traceback", "stderr: exit 2", "runner_failed")
ANSWERS = {  # question -> what the fake brain port answers
    "q-busy": brain_port.Failure("busy", "stderr: exit 2 C:\\talk\\secret", COUNTERS),
    "q-timeout": brain_port.Failure("timeout", "Traceback /usr/bin/claude", COUNTERS),
    "q-exit": brain_port.Failure("exit", "stderr: exit 2", COUNTERS),
    "q-runner": brain_port.Failure("runner_failed", "runner_failed C:\\talk\\secret", COUNTERS),
    "q-internal": brain_port.Failure("internal", "port fell over", COUNTERS),
    "q-unknown": brain_port.Failure("no_such_code", "x", COUNTERS),  # FAILCODE1 folds it to internal
    "q-dora": brain_port.Failure("dora", "x", COUNTERS),
}
WORD = {"q-busy": "meşgul", "q-timeout": "zaman aşımı", "q-exit": "beyin hatası", "q-runner": "beyin hatası",
        "q-internal": "beyin hatası", "q-unknown": "beyin hatası", "q-raise": "beyin hatası"}
COMMAND_NAMES = ['attach_blob', 'attach_file', 'attach_screenshot', 'attachment_to_phone', 'card_tap',
                 'conveyor_control', 'detach', 'pair_code', 'recap', 'remaining_add', 'remaining_remove',
                 'resize', 'send_text', 'send_to_phone',
                 'set_mode', 'show_newest', 'show_older', 'speak_request', 'speak_stop', 'stop_job', 'talk_cancel',
                 'talk_start', 'talk_stop', 'topic_open', 'transcript_clear']
ROW_SLOTS = ("entry_id", "kind", "who", "label", "text", "time", "chips", "card_id", "buttons", "failed")


class ShowBrain:
    def ask(self, text, entry="", **_k):
        if text == "q-raise":
            raise RuntimeError("port fell over at C:\\talk\\secret Traceback /usr/bin/claude")
        return ANSWERS.get(text, brain_port.Reply("pong", False, COUNTERS))


class ShowHost(unittest.TestCase):
    """service_host.build with the phone on: the real talk_tg_out.step over a recording fake client."""

    def setUp(self):
        servers, ticks, self.sent, self.words_seen = [], itertools.count(1000, 10), [], []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")

        def phone_step(*a, **kw):
            self.words_seen.append(kw.get("words"))
            return talk_tg_out.step(*a, **kw)

        def call(method, body):
            if method == "sendMessage":
                self.sent.append((body.get("text"), json.dumps(body, ensure_ascii=False)))
            return Ok({})

        tg = dict.fromkeys(service_host.TELEGRAM_KEYS, object())
        tg.update(client=NS(call=call), chat_id=4242, redact=clean,
                  delivery_log=local_service.KeyedFile(Path(tmp.name) / "delivery.jsonl"))
        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": ShowBrain, "clock": lambda: float(next(ticks)),
                 "wall": lambda: NOW, "dictation": lambda _talk: Transcriber(), "tts": _speaking_tts,
                 "serve": serve, "telegram": lambda *_a: tg, "phone_step": phone_step, "phone_interval": 0.01}
        cfg = service_config.ServiceConfig(port=47123, telegram_enabled=True)
        self.host = service_host.build(make_root(self), cfg, parts)
        self.assertIsNone(self.host.start(say=lambda _l: None))
        self.addCleanup(self.host.stop, 5.0)
        self.servers = servers
        self.key = self.host._registry.pair(self.host._registry.issue_code(NOW), "phone", NOW).key
        self.svc = self.host._service._inner

    def http(self, raw):
        conn = FakeConn(raw)
        self.servers[0].handle_connection(conn, TAIL)
        head, _, body = conn.sent.partition(b"\r\n\r\n")
        return int(head.split(b" ")[1]), body

    def send(self, side, text):
        if side == "remote":
            status, _ = self.http(req("POST", "/command", wire.encode_command(Command("send_text", text=text)),
                                      self.key))
            self.assertEqual(status, 200)
        else:
            self.host._service.send({"name": "send_text", "text": text}, device=port.LOCAL_DEVICE)

    def replies(self, rows):
        """question text -> (its reply row text, failed) from a list of port.Row."""
        rows, out = list(rows), {}
        for i, row in enumerate(rows):
            if row.entry_id.startswith("reply:"):
                asked = next(r for r in rows[:i] if r.entry_id == "in:pc:" + row.entry_id[6:])
                out[asked.text] = (row.text, row.failed)
        return out

    def local(self):
        return self.replies(self.host._service.view(port.LOCAL_DEVICE).rows)

    def remote(self):
        status, body = self.http(req("GET", "/view?since=0", key=self.key))
        self.assertEqual(status, 200)
        return self.replies(wire.decode_view(body)[2].rows), body

    def wait(self, questions):
        self.assertTrue(until(lambda: set(questions) <= set(self.local())), self.local())
        self.assertTrue(until(lambda: len(self.sent) >= len(questions)), self.sent)

    def check_words(self, want):
        local, (remote, body) = self.local(), self.remote()
        adversarial.each(self, sorted(want), lambda q: self.assertEqual(local[q], (want[q], True)))
        adversarial.each(self, sorted(want), lambda q: self.assertEqual(remote[q], (want[q], True)))
        self.assertEqual(sorted(text for text, _raw in self.sent), sorted(want.values()))  # the phone: same word
        self.assertTrue(all(callable(w) for w in self.words_seen))
        shown = [row.text for row in self.host._service.view(port.LOCAL_DEVICE).rows]
        for probe in PROBES:  # negative: no exception text, path, CLI output or raw code anywhere
            self.assertFalse(any(probe in t for t in shown), probe)
            self.assertNotIn(probe.encode().replace(b"\\", b"\\\\"), body)
            self.assertFalse(any(probe in raw for _t, raw in self.sent), probe)


class FailShowAcceptanceTest(ShowHost):
    def test_a1_each_code_shows_its_word_local_remote_and_phone(self):
        for i, q in enumerate(WORD):  # TURNQUEUE1R: at most QUEUE_DEPTH + 1 turns in flight, so one at a time
            self.send("local", q)
            self.wait(list(WORD)[:i + 1])
        self.check_words(WORD)

    def test_a1_remote_sends_show_the_same_word(self):
        want = {q: WORD[q] for q in ("q-busy", "q-timeout", "q-raise")}
        for q in want:
            self.send("remote", q)
        self.wait(want)
        self.check_words(want)

    def test_a2_absent_code_shows_unknown_word_window_and_phone_lookup(self):
        self.send("local", "q-timeout")
        self.wait(["q-timeout"])
        with self.svc._vlock:
            self.svc._fail_codes.clear()  # as after a restart: the code is memory-only
        self.send("local", "hello")  # a later turn re-renders the view
        self.wait(["q-timeout", "hello"])
        self.assertEqual(self.local()["q-timeout"], ("bilinmeyen hata", True))
        self.assertEqual(self.remote()[0]["q-timeout"], ("bilinmeyen hata", True))
        reply_id = next(r.entry_id for r in self.host._service.view(port.LOCAL_DEVICE).rows if r.failed)
        self.assertEqual(self.svc.fail_word_for(reply_id), "bilinmeyen hata")

    def test_a3_a_good_turn_is_unchanged(self):
        self.send("local", "hello")
        self.wait(["hello"])
        self.assertEqual(self.local()["hello"], ("pong", False))
        self.assertEqual(self.remote()[0]["hello"], ("pong", False))
        self.assertEqual([t for t, _raw in self.sent], ["pong"])
        rows = self.host._service.view(port.LOCAL_DEVICE).rows
        good = next(r for r in rows if r.entry_id.startswith("reply:"))
        self.assertEqual((good.who, good.kind, good.failed, good.text), ("JARVIS", "text", False, "pong"))

    def test_a4_dora_turn_still_shows_the_note(self):
        self.send("local", "q-dora")
        self.send("remote", "q-dora")
        note = local_service.DORA_NOTE
        self.assertTrue(until(lambda: sum(r.text == note for r in self.host._service.view(port.LOCAL_DEVICE).rows)
                              >= 2))
        for rows in (self.host._service.view(port.LOCAL_DEVICE).rows, wire.decode_view(self.remote()[1])[2].rows):
            self.assertFalse(any(r.failed for r in rows))
            self.assertFalse(any(r.text == "Dora kapısı" for r in rows))
            self.assertGreaterEqual(sum(r.text == note for r in rows), 2)

    def test_ck10_local_and_remote_sends_together_each_show_their_word(self):
        pairs = (("remote", "q-timeout"), ("local", "q-busy"), ("remote", "q-raise"), ("local", "hello"))  # 4 = one asked + QUEUE_DEPTH
        sends = [threading.Thread(target=self.send, args=pair) for pair in pairs]
        for t in sends:
            t.start()
        for t in sends:
            t.join(10)
        want = {q: WORD[q] for _s, q in pairs if q != "hello"}
        self.wait([q for _s, q in pairs])
        local, remote = self.local(), self.remote()[0]
        for q in want:
            self.assertEqual(local[q], (want[q], True))
            self.assertEqual(remote[q], (want[q], True))
        self.assertEqual(local["hello"], ("pong", False))
        self.assertEqual(sorted(t for t, _raw in self.sent), sorted([*want.values(), "pong"]))

    def test_neg_commands_and_wire_shape_unchanged(self):
        self.send("local", "q-timeout")
        self.send("local", "hello")
        self.wait(["q-timeout", "hello"])
        self.assertEqual(sorted(port.COMMANDS), COMMAND_NAMES)
        self.assertEqual(port.COMMANDS["send_text"], ("text",))
        self.assertEqual(port.Row.__slots__, ROW_SLOTS)
        rows = json.loads(wire.encode_view("boot", 1, self.host._service.view(port.LOCAL_DEVICE)))["view"]["rows"]
        failed, good = next(r for r in rows if r.get("failed")), next(r for r in rows if r["text"] == "pong")
        self.assertEqual(set(failed) - {"failed"}, set(good))  # no new wire field: the word is the row text
        self.assertEqual(set(failed), set(ROW_SLOTS))
        self.assertNotIn(b"fail_code", self.remote()[1])


class BoardWordTest(ShowHost):
    """FAILVIS1: the jobs board (local LOCAL_DEVICE view and remote wire view) shows the window and phone word."""

    def boards(self):
        """[local, remote] question -> its brain_turn board state, from the done pane."""
        panes = (self.host._service.view(port.LOCAL_DEVICE).jobs, wire.decode_view(self.remote()[1])[2].jobs)
        return [{i["title"]: i["state"] for i in (p or {}).get("done", ()) if i["kind"] == "brain_turn"}
                for p in panes]

    def settle(self, questions):
        self.assertTrue(until(lambda: all(set(questions) <= set(b) for b in self.boards())), self.boards())

    def no_probe(self):
        shown = json.dumps(self.host._service.view(port.LOCAL_DEVICE).jobs, ensure_ascii=False)
        body = self.remote()[1]
        for probe in PROBES:  # no exception text, path or CLI output anywhere on either board
            self.assertNotIn(probe, shown)
            self.assertNotIn(probe.encode().replace(b"\\", b"\\\\"), body)
        states = [s for board in self.boards() for s in board.values()]
        self.assertLessEqual(set(states), port._JOB_STATES)
        for code in (*brain_port.FAILURES, "no_such_code"):  # no raw code in a board state (titles are questions)
            self.assertFalse(any(code in s for s in states), code)

    def test_a1_board_word_equals_window_and_phone_word_each_code(self):
        for i, q in enumerate(WORD):  # one at a time: self.sent[i] is the phone copy of the i-th question
            self.send("local", q)
            self.wait(list(WORD)[:i + 1])
        self.check_words(WORD)
        self.settle(WORD)
        local, remote, phone = self.local(), self.remote()[0], [t for t, _raw in self.sent]
        boards = self.boards()

        def check(item):
            i, q = item
            self.assertEqual(boards[0][q], "başarısız · " + local[q][0])  # the board word is the window word
            self.assertEqual(boards[1][q], "başarısız · " + remote[q][0])
            self.assertEqual(boards[0][q], "başarısız · " + phone[i])  # and the phone word
            self.assertEqual(boards[0][q], "başarısız · " + WORD[q])
        adversarial.each(self, list(enumerate(WORD)), check)
        self.no_probe()

    def test_a2_lost_code_shows_unknown_on_board_and_window(self):
        self.send("local", "q-timeout")
        self.wait(["q-timeout"])
        brain = self.svc._fail_code_of.__self__
        with brain._lock:
            brain._codes.clear()  # as after a restart: the code is memory-only
        with self.svc._vlock:
            self.svc._fail_codes.clear()
        self.send("remote", "hello")
        self.wait(["q-timeout", "hello"])
        self.assertTrue(until(lambda: self.boards()[0].get("q-timeout") == "başarısız · bilinmeyen hata"))
        self.settle(["q-timeout", "hello"])
        for board in self.boards():
            self.assertEqual(board["q-timeout"], "başarısız · bilinmeyen hata")
            self.assertEqual(board["q-timeout"], "başarısız · " + self.local()["q-timeout"][0])
        self.no_probe()

    def test_a3_a_good_turn_row_is_unchanged(self):
        self.send("local", "hello")
        self.wait(["hello"])
        self.settle(["hello"])
        self.assertEqual([b["hello"] for b in self.boards()], ["bitti", "bitti"])

    def test_ck10_concurrent_sends_and_board_reads_each_show_their_word(self):
        pairs = (("remote", "q-timeout"), ("local", "q-busy"), ("remote", "q-raise"), ("local", "hello"))
        seen, stop = [], threading.Event()

        def read():
            while not stop.is_set():
                jobs = self.host._service.view(port.LOCAL_DEVICE).jobs or {}
                seen.extend(i["state"] for i in jobs.get("done", ()))
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:  # FAILVIS1RFIX F3: a failed wait/settle still stops and joins the reader
            sends = [threading.Thread(target=self.send, args=pair) for pair in pairs]
            for t in sends:
                t.start()
            for t in sends:
                t.join(10)
            self.wait([q for _s, q in pairs])
            self.settle([q for _s, q in pairs])
        finally:
            stop.set()
            reader.join(10)
        self.assertFalse(reader.is_alive())
        self.assertTrue(port.is_canonical_jobs(self.host._service.view(port.LOCAL_DEVICE).jobs))
        self.assertLessEqual(set(seen), port._JOB_STATES)  # every read is a canonical board state
        for board in self.boards():
            self.assertEqual({q: board[q] for _s, q in pairs},
                             {"q-timeout": "başarısız · zaman aşımı", "q-busy": "başarısız · meşgul",
                              "q-raise": "başarısız · beyin hatası", "hello": "bitti"})
        self.no_probe()


class FailWordTest(unittest.TestCase):
    def test_map_b(self):
        got = {code: local_service.fail_word(code) for code in brain_port.FAILURES}
        self.assertEqual({c: w for c, w in got.items() if w != "bilinmeyen hata"},
                         {"busy": "meşgul", "timeout": "zaman aşımı", "internal": "beyin hatası",
                          "exit": "beyin hatası", "runner_failed": "beyin hatası", "dora": "Dora kapısı"})
        self.assertEqual(sorted(c for c, w in got.items() if w == "bilinmeyen hata"),
                         ["bad_limit", "bad_packet", "cancelled", "empty", "metered_env", "oversized", "security_stop",
                          "unreadable"])

    def test_a2_unknown_or_malformed_code_is_the_unknown_word(self):
        class Sub(str):
            pass

        values = [None, 7, 10**400, b"busy", Sub("busy"), "", "BUSY", " busy", ["busy"], object(),
                  *adversarial.HOSTILE_TEXT, *adversarial.HOSTILE_PATH_PARTS]
        adversarial.each(self, values, lambda v: self.assertEqual(local_service.fail_word(v), "bilinmeyen hata"))

    def test_a2_malformed_reply_key_is_the_unknown_word(self):
        svc = NS(_fail_codes={"in:pc:a": "busy"})
        lookup = local_service.LocalService.fail_word_for
        self.assertEqual(lookup(svc, "reply:a"), "meşgul")
        values = [None, 7, b"reply:a", "in:pc:a", "reply:", "reply:b", "REPLY:a", *adversarial.HOSTILE_TEXT]
        adversarial.each(self, values, lambda v: self.assertEqual(lookup(svc, v), "bilinmeyen hata"))


class PhoneWordsTest(unittest.TestCase):
    def sent(self, lines, **kw):
        calls = []
        client = NS(call=lambda method, body: calls.append((method, dict(body))) or Ok({}))
        talk_tg_out.step(lines, Log(), client, Clock(), S, redact=clean, **kw)
        return calls

    def test_none_keeps_failed_text_and_a_good_reply_is_byte_for_byte(self):
        lines = [reply(1, "cevap"), reply(2, "ham hata", kind="failed")]
        base = self.sent(lines)
        self.assertEqual([b["text"] for _m, b in base], ["cevap", FAILED_TEXT])
        got = self.sent(lines, words=lambda key: "meşgul")
        self.assertEqual(got[0], base[0])  # the good reply: identical request
        self.assertEqual([b["text"] for _m, b in got], ["cevap", "meşgul"])

    def test_a_bad_lookup_keeps_failed_text(self):
        class Sub(str):
            pass

        def boom(_key):
            raise RuntimeError("port fell over C:\\talk\\secret")

        bad = [boom, lambda _k: None, lambda _k: "", lambda _k: "x" * 41, lambda _k: Sub("meşgul"),
               lambda _k: b"busy", "not callable"]

        def check(words):
            calls = self.sent([reply(1, "ham hata", kind="failed")], words=words)
            self.assertEqual([b["text"] for _m, b in calls], [FAILED_TEXT])
            self.assertNotIn("port fell over", json.dumps(calls))
        adversarial.each(self, bad, check)


if __name__ == "__main__":
    unittest.main()
