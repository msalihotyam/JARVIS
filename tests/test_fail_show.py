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
from jarvis.face import jobs_view, local_service, net_server, port, service_config, service_host, wire
from jarvis.face.port import Command
from jarvis.job_registry import Job, View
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
    "q-empty": brain_port.Failure("empty", "Traceback C:\\talk\\secret", COUNTERS),  # AUTOUP1BC quality codes
    "q-unreadable": brain_port.Failure("unreadable", "stderr: exit 2 /usr/bin/claude", COUNTERS),
    "q-oversized": brain_port.Failure("oversized", "port fell over", COUNTERS),  # not quality: no hint
}
WORD = {"q-busy": "meşgul", "q-timeout": "zaman aşımı\n" + local_service.RETRY_HINT, "q-exit": "beyin hatası",
        "q-runner": "beyin hatası", "q-internal": "beyin hatası", "q-unknown": "beyin hatası",
        "q-raise": "beyin hatası", "q-empty": "boş yanıt\n" + local_service.RETRY_HINT,
        "q-unreadable": "okunamadı\n" + local_service.RETRY_HINT, "q-oversized": "bilinmeyen hata"}
COMMAND_NAMES = ['alert_seen', 'attach_blob', 'attach_file', 'attach_screenshot', 'attachment_to_phone', 'brain_choice', 'card_tap',
                 'conveyor_control', 'detach', 'output_get', 'pair_code',
                 'phone_approve_off', 'phone_approve_on', 'recap', 'remaining_add', 'remaining_remove', 'remaining_start',
                 'resize', 'send_text', 'send_to_phone',
                 'set_mode', 'show_newest', 'show_older', 'speak_request', 'speak_stop', 'stop_job', 'talk_cancel',
                 'talk_start', 'talk_stop', 'topic_open', 'transcript_clear', 'view_close', 'view_open', 'work_go']
ROW_SLOTS = ("entry_id", "kind", "who", "label", "text", "time", "chips", "card_id", "buttons", "as_picture",
             "failed")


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
        self.assertEqual(set(failed), set(ROW_SLOTS) - {"as_picture"})  # ASIMAGE2: written only when true
        self.assertNotIn(b"fail_code", self.remote()[1])


# FAILVIS1RFIX2 acceptance (a): the BASE ddeae40 jobs-pane check, a copy with renamed entry point (read-only); an
# older peer decodes with exactly this, so the board this build emits must pass it. FAILSHOWTEST1 F2: the four
# shared constants are ddeae40's values as literals (PinTest pins them to the live port), so a widened port cannot
# widen this checker with it.
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
_TOPIC_CHARS = _ID_CHARS | {":"}
MAX_SIZE = 2**53
JOB_RUNNING_CAP = 200
_JOB_STATES = frozenset({"sürüyor", "zamanlanmış", "durduruluyor", "durduruldu", "durdurulamadı", "bitti", "başarısız", "Sonuç bilinmiyor"})
_JOB_KEYS = frozenset({"id", "kind", "title", "state", "stoppable", "parent"})


def _job_id_ok(value) -> bool:
    """The JOBREG1 id rule: [A-Za-z0-9][A-Za-z0-9_.:-]{0,63}."""
    return (type(value) is str and 0 < len(value) <= 64 and set(value) <= _TOPIC_CHARS
            and value[0] in _ID_CHARS - {"_", ".", "-"})


def _job_item_ok(item) -> bool:
    if type(item) is not dict or type(item.get("state")) is not str:
        return False
    keys = set(item)
    if keys != _JOB_KEYS and not (item["state"] == "durdurulamadı" and keys == _JOB_KEYS | {"reason"}):
        return False
    return (_job_id_ok(item["id"]) and type(item["kind"]) is str and 0 < len(item["kind"]) <= 32
            and type(item["title"]) is str and len(item["title"]) <= 120 and item["state"] in _JOB_STATES
            and type(item["stoppable"]) is bool and (item["parent"] is None or _job_id_ok(item["parent"]))
            and ("reason" not in item or (type(item["reason"]) is str and len(item["reason"]) <= 80)))


def base_is_canonical_jobs(value) -> bool:
    """FACEJOBS1: None (no job source) or JOBVIEW1 output as is: skipped, running, done."""
    if value is None:
        return True
    if type(value) is not dict or set(value) != {"skipped", "running", "done"}:
        return False
    skipped, running, done = value["skipped"], value["running"], value["done"]
    return (type(skipped) is int and 0 <= skipped <= MAX_SIZE and type(running) is list and len(running) <= JOB_RUNNING_CAP
            and type(done) is list and len(done) <= 20 and all(_job_item_ok(i) for i in running + done))


# what base ddeae40 jobs_view.build emits for one failed brain_turn and one good one (acceptance (b) fixture)
BASE_PANE = {"skipped": 0, "running": [], "done": [
    {"id": "t1", "kind": "brain_turn", "title": "q-timeout", "state": "başarısız", "stoppable": False, "parent": None},
    {"id": "t2", "kind": "brain_turn", "title": "hello", "state": "bitti", "stoppable": False, "parent": None}]}
# FAILSHOWTEST1 F1: the full frame ddeae40's encoder writes for BASE_PANE in a fixed view (wire.py, port.py and
# jobs_view.py are byte-identical to ddeae40 at e998bc7), so an encoder drift shows even if both sides drift together
BASE_FRAME = ('{"boot":"boot","version":7,"view":{"focus_label":"","jobs":{"done":[{"id":"t1","kind":"brain_turn",'
              '"parent":null,"state":"başarısız","stoppable":false,"title":"q-timeout"},{"id":"t2","kind":"brain_turn",'
              '"parent":null,"state":"bitti","stoppable":false,"title":"hello"}],"running":[],"skipped":0},'
              '"link":"unknown","mode":"yazili","open_cards":[],"ring":"idle","rows":[],"window":"small"},'
              '"wire":1}').encode()


class Workers:
    """FAILSHOWTEST1 F3/F4: threads whose raise reaches the test thread, all awaited under one shared deadline."""

    def __init__(self):
        self.errors, self.left, self.cond = [], 0, threading.Condition()

    def start(self, fn, *args):
        def run():
            try:
                fn(*args)
            except BaseException as exc:  # recorded, then asserted empty on the test thread
                self.errors.append(f"{type(exc).__name__}: {exc}"[:80])
            finally:
                with self.cond:
                    self.left -= 1
                    self.cond.notify_all()
        with self.cond:
            self.left += 1
        threading.Thread(target=run, daemon=True).start()

    def done(self, timeout):
        """True when every started thread has ended within one shared timeout."""
        with self.cond:
            return self.cond.wait_for(lambda: self.left == 0, timeout)


class BoardPlainTest(ShowHost):
    """FAILVIS1RFIX2 (ÖN K233-1 option B): the board on both views stays plain "başarısız", wire unchanged;
    the failure word is on the window row and the phone copy only (WHAT-2 moved to WIRECAP1)."""

    def panes(self):
        return [self.host._service.view(port.LOCAL_DEVICE).jobs, wire.decode_view(self.remote()[1])[2].jobs]

    def boards(self):
        """[local, remote] question -> its brain_turn board state, from the done pane."""
        return [{i["title"]: i["state"] for i in (p or {}).get("done", ()) if i["kind"] == "brain_turn"}
                for p in self.panes()]

    def settle(self, questions):
        self.assertTrue(until(lambda: all(set(questions) <= set(b) for b in self.boards())), self.boards())

    def no_probe(self):
        shown = json.dumps(self.panes()[0], ensure_ascii=False)
        body = self.remote()[1]
        for probe in PROBES:  # no exception text, path or CLI output anywhere on either board
            self.assertNotIn(probe, shown)
            self.assertNotIn(probe.encode().replace(b"\\", b"\\\\"), body)
        for word in {*WORD.values(), *local_service.FAIL_WORDS.values(), local_service.RETRY_HINT, "bilinmeyen hata",
                     "Dora kapısı"}:  # no failure word or retry hint on any board
            self.assertNotIn(word, shown)
        adversarial.each(self, self.panes(), lambda p: self.assertTrue(base_is_canonical_jobs(p)))

    def test_a_board_is_plain_and_base_canonical_window_and_phone_keep_the_word(self):
        for i, q in enumerate(WORD):  # one at a time: self.sent[i] is the phone copy of the i-th question
            self.send("local", q)
            self.wait(list(WORD)[:i + 1])
        self.check_words(WORD)  # window (local + remote rows) and phone: the table word
        self.settle(WORD)
        adversarial.each(self, self.boards(), lambda b: self.assertEqual(b, dict.fromkeys(WORD, "başarısız")))
        self.no_probe()

    def test_a_good_turn_row_is_bitti(self):
        self.send("remote", "hello")
        self.wait(["hello"])
        self.settle(["hello"])
        self.assertEqual([b["hello"] for b in self.boards()], ["bitti", "bitti"])
        self.no_probe()

    def test_b_failed_brain_turn_encodes_byte_identical_to_base(self):
        self.send("local", "q-timeout")
        self.wait(["q-timeout"])
        view = self.host._service.view(port.LOCAL_DEVICE)
        done = (Job(id="t1", kind="brain_turn", title="q-timeout", state="failed", parent=None, stoppable=False,
                    started=0, ended=2),
                Job(id="t2", kind="brain_turn", title="hello", state="done", parent=None, stoppable=False,
                    started=0, ended=1))
        emitted = jobs_view.build(View((), done, (), True))
        frame = port.ViewModel(rows=(), ring="idle", focus_label="", mode="yazili", window="small", jobs=emitted)
        self.assertEqual(wire.encode_view("boot", 7, frame), BASE_FRAME)  # F1: fixed base bytes, not today's encoder

        def encode(jobs):
            fields = {s: getattr(view, s) for s in port.ViewModel.__slots__} | {"jobs": jobs}
            return wire.encode_view("boot", 7, port.ViewModel(**fields))
        self.assertEqual(emitted, BASE_PANE)
        self.assertEqual(encode(emitted), encode(BASE_PANE))  # the wire bytes are base's bytes
        self.assertIn(json.dumps(BASE_PANE["done"][0], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(),
                      encode(emitted))  # the plain state, in the wire's own key order and spacing
        self.assertTrue(base_is_canonical_jobs(wire.decode_view(encode(emitted))[2].jobs))

    def test_ck10_concurrent_sends_and_board_reads_stay_plain(self):
        pairs = (("remote", "q-timeout"), ("local", "q-busy"), ("remote", "q-raise"), ("local", "hello"))
        seen, stop, reader, senders = [], threading.Event(), Workers(), Workers()
        # TESTPOL1: one read ends before any sender starts and one starts after all end, so the reads span the sends
        first_read, senders_over, late_read = threading.Event(), threading.Event(), threading.Event()

        def read():
            while True:  # FAILSHOWTEST1 F3: reads once before the stop check, then waits on the stop event
                late = senders_over.is_set()  # taken before the read, so a read begun mid-send never counts as late
                jobs = self.host._service.view(port.LOCAL_DEVICE).jobs
                seen.append(base_is_canonical_jobs(jobs))
                seen.extend(i["state"] for i in (jobs or {}).get("done", ()))
                first_read.set()
                if late:
                    late_read.set()
                if stop.wait(0.001):
                    return
        reader.start(read)
        try:  # FAILVIS1RFIX F3: a failed wait/settle still stops and awaits the reader
            self.assertTrue(first_read.wait(10.0))  # TESTPOL1: a read finished before the first sender starts
            for pair in pairs:
                senders.start(self.send, *pair)
            self.assertTrue(senders.done(10.0))  # F4: one shared deadline for every sender
            self.assertEqual(senders.errors, [])  # F4: a sender raise fails here
            self.wait([q for _s, q in pairs])
            self.settle([q for _s, q in pairs])
            senders_over.set()
            self.assertTrue(late_read.wait(10.0))  # TESTPOL1: a read began after every send settled
        finally:
            stop.set()
            reader_done = reader.done(10.0)
        self.assertTrue(reader_done)
        self.assertEqual(reader.errors, [])  # F3: a reader raise fails here
        self.assertIn(True, seen)  # F3: the reader really read
        self.assertNotIn(False, seen)  # every read passes the base check
        self.assertLessEqual({s for s in seen if type(s) is str}, _JOB_STATES)
        for board in self.boards():
            self.assertEqual({q: board[q] for _s, q in pairs},
                             {"q-timeout": "başarısız", "q-busy": "başarısız", "q-raise": "başarısız", "hello": "bitti"})
        local = self.local()
        self.assertEqual((local["q-timeout"], local["q-busy"]), ((WORD["q-timeout"], True), (WORD["q-busy"], True)))
        self.no_probe()


class PinTest(unittest.TestCase):
    """FAILSHOWTEST1: the base checker's literals stay the live port values; Workers surfaces a thread raise."""

    def test_base_constants_are_the_live_port_values(self):
        self.assertEqual((port._TOPIC_CHARS, port._ID_CHARS, port.MAX_SIZE, port.JOB_RUNNING_CAP),
                         (_TOPIC_CHARS, _ID_CHARS, MAX_SIZE, JOB_RUNNING_CAP))

    def test_a_worker_raise_reaches_the_test_thread(self):
        workers, gate = Workers(), threading.Event()

        def boom():
            raise RuntimeError("reader fell over")
        workers.start(gate.wait, 10.0)
        workers.start(boom)
        self.assertFalse(workers.done(0.0))  # the gated thread is still running: the shared wait sees it
        gate.set()
        self.assertTrue(workers.done(10.0))
        self.assertEqual(workers.errors, ["RuntimeError: reader fell over"])


class FailWordTest(unittest.TestCase):
    def test_map_b(self):
        got = {code: local_service.fail_word(code) for code in brain_port.FAILURES}
        self.assertEqual({c: w for c, w in got.items() if w != "bilinmeyen hata"},
                         {"busy": "meşgul", "timeout": "zaman aşımı", "internal": "beyin hatası",
                          "exit": "beyin hatası", "runner_failed": "beyin hatası", "dora": "Dora kapısı",
                          "empty": "boş yanıt", "unreadable": "okunamadı",
                          "limit_turns": "çok adım sürdü, sonuç çıkmadı", "limit_budget": "tur bütçesi doldu"})
        self.assertEqual(sorted(c for c, w in got.items() if w == "bilinmeyen hata"),
                         ["bad_limit", "bad_packet", "cancelled", "metered_env", "oversized", "security_stop"])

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
