"""FACEBIND1: the window's local service runs the conversation core in one worker thread."""
from __future__ import annotations

import ast
import collections
import dataclasses
import itertools
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import dora_screen, talk_packet, talk_topics
from jarvis.brain_port import BrainPort, Counters, Failure, Reply
from jarvis.face import holo_view, pane_feed, pane_values, port, wire
from jarvis import conv_request
from jarvis.face import local_service as ls
from jarvis.face import voice_cmd as vc
from jarvis.face.local_service import Inbox, KeyedFile, LocalService
from jarvis.face.port import LOCAL_DEVICE, Command, Refusal, ViewModel, validate
from jarvis.job_registry import Job, build_view
from jarvis.talk_boundary import LogLine
from jarvis.talk_focus import Action, Decision, Focus, Intent, Proposal
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each

SOURCE = Path(ls.__file__)


def until(pred, rounds=2000):
    """Bounded poll: True as soon as pred() holds, False after rounds * 10 ms."""
    for _ in range(rounds):
        if pred():
            return True
        threading.Event().wait(0.01)
    return False


def text(value):
    return {"name": "send_text", "text": value}


class Tick:
    """Injected clock: whole seconds, one more per read."""

    def __init__(self, start=1):
        self._next, self._lock = start, threading.Lock()

    def now(self):
        with self._lock:
            self._next += 1
            return self._next


class Brain:
    """Raw brain: records each question; may block on a gate or fail."""

    def __init__(self, gate=None, answer=lambda q: "ok:" + q):
        self.asked, self.gate, self.answer = [], gate, answer

    def ask(self, question, entry=""):
        self.asked.append(question)
        if self.gate is not None:
            self.gate.wait(30)
        return self.answer(question)


class Port:
    """Stand-in for a built BrainPort: Reply, or Failure when told to fail."""

    def __init__(self, fail=False, gate=None):
        self.asked, self.fail, self.gate = [], fail, gate

    def ask(self, packet):
        self.asked.append(packet)
        if self.gate is not None:
            self.gate.wait(30)
        counters = Counters(1, 0.0, 0, 0)
        return Failure("exit", "x", counters) if self.fail else Reply("ok:" + packet, False, counters)


class Case(unittest.TestCase):
    def tmp(self):
        handle = tempfile.TemporaryDirectory()
        self.addCleanup(handle.cleanup)
        return Path(handle.name)

    def service(self, brain=None, inbox=None, log=None, clock=None, **kw):
        log = log if log is not None else KeyedFile(self.tmp() / "log.jsonl")
        svc = LocalService(inbox or Inbox(), log, brain or Brain(), clock or Tick(), **kw)
        self.addCleanup(svc.stop)
        return svc

    def default(self, root, port, start=1):
        svc = LocalService.default(root, port, clock=itertools.count(start).__next__)
        if type(svc) is LocalService:
            self.addCleanup(svc.stop)
        return svc

    def unblock(self, gate):
        self.addCleanup(gate.set)  # runs before the stop cleanups registered earlier

    @staticmethod
    def texts(svc):
        return [row.text for row in svc.view().rows]


def file_keys(path):
    path = Path(path)
    raws = path.read_text("ascii").splitlines() if path.exists() else []
    return collections.Counter(json.loads(raw)["key"] for raw in raws)


class SendTests(Case):
    def test_send_text_is_one_inbox_item_with_a_boot_counter_id(self):
        gate = threading.Event()
        inbox = Inbox()
        svc = self.service(Brain(gate), inbox=inbox, boot="b00t")
        self.unblock(gate)
        receipt = svc.send(text("secret words"))  # FACECILA4D K74: the receipt names the turn
        self.assertEqual(receipt, Command("send_text", text="secret words", entry_id=receipt.entry_id))
        self.assertRegex(receipt.entry_id, r"^in:pc:[A-Za-z0-9_.-]+$")
        items = inbox.take(10)
        self.assertEqual(items, [{"id": "b00t-000000001", "kind": "text", "text": "secret words"}])
        self.assertNotIn("secret", items[0]["id"])

    def test_a_brain_without_states_still_chips_its_files(self):
        """XLSXLABEL1: a brain that names files but knows no states (or answers nothing) draws chips with none."""
        class Files(Brain):
            def outputs_for(self, key):
                return ("a.xlsx", "b.md") if key.startswith("reply:") else ()

        class Silent(Files):
            def output_states(self, key, names):
                return ()

        for brain in (Files(), Silent()):
            with self.subTest(brain=type(brain).__name__):
                svc = self.service(brain)
                svc.send(text("x"))
                self.assertTrue(until(lambda: "ok:x" in self.texts(svc)))
                row = next(r for r in svc.view().rows if r.text == "ok:x")
                self.assertEqual([(c.name, c.state) for c in row.chips], [("a.xlsx", ""), ("b.md", "")])

    def test_concurrent_sends_are_neither_lost_nor_duplicated(self):
        tmp = self.tmp()
        brain = Brain()
        svc = self.service(brain, log=KeyedFile(tmp / "log.jsonl"))
        got, lock = {}, threading.Lock()

        def sender(n):
            for i in range(25):
                result = svc.send(text(f"t{n}-{i}"))
                with lock:
                    got[f"t{n}-{i}"] = result

        threads = [threading.Thread(target=sender, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        # TURNQUEUE1RFIX: QUEUE_DEPTH turns wait behind the asked one; an overflow send is refused "busy", never lost
        accepted = sorted(q for q, r in got.items() if type(r) is Command)
        busy = [r for r in got.values() if type(r) is not Command]
        self.assertEqual(len(got), 100)
        self.assertEqual(len(accepted) + len(busy), 100)
        self.assertTrue(all(r == Refusal("busy") for r in busy), busy[:3])
        self.assertTrue(until(lambda: sum(k.startswith("reply:") for k in file_keys(tmp / "log.jsonl")) == len(accepted)))
        keys = file_keys(tmp / "log.jsonl")
        self.assertEqual(set(keys.values()), {1})  # one line per key: one "in" line per id
        turn_ids = [got[q].entry_id for q in accepted]
        self.assertEqual(len(set(turn_ids)), len(accepted))  # no duplicated turn id
        self.assertEqual({k for k in keys if k.startswith("in:pc:")}, set(turn_ids))  # no lost turn id
        self.assertEqual(sorted(brain.asked), accepted)

    def test_set_mode_and_resize_are_local_everything_else_is_not_available(self):
        svc = self.service()
        self.assertEqual(svc.send({"name": "set_mode", "mode": "sesli"}).mode, "sesli")
        self.assertEqual(svc.view().mode, "sesli")
        self.assertEqual(svc.send({"name": "resize", "size": "large"}).size, "large")
        self.assertEqual(svc.view().window, "large")
        others = [{"name": "talk_start"}, {"name": "talk_stop"}, {"name": "attach_file", "path": "C:\\x.txt"}]
        for command in others:
            self.assertEqual(svc.send(command), Refusal("not_available"), command)
        # ATTINTAKE1R: a screenshot now goes through a blob upload; the command itself says so
        self.assertEqual(svc.send({"name": "attach_screenshot"}), Refusal("use_blob"))
        tap = svc.send({"name": "card_tap", "card_id": "card-1", "choice": "approve"})
        self.assertIs(type(tap), Refusal)
        self.assertEqual(svc.counters()["refusals"], 5)

    def test_a_running_view_has_link_ok_and_a_stopped_one_refuses_send_text(self):
        svc = self.service()
        self.assertEqual(svc.view().link, "ok")
        receipt = svc.send(text("hi"))  # FACECILA4D K74: the receipt names the turn
        self.assertEqual(receipt, Command("send_text", text="hi", entry_id=receipt.entry_id))
        self.assertRegex(receipt.entry_id, r"^in:pc:[A-Za-z0-9_.-]+$")
        self.assertTrue(until(lambda: "ok:hi" in self.texts(svc)))
        self.assertEqual(svc.view().link, "ok")
        self.assertEqual(svc.stop(5), "stopped")
        self.assertEqual(svc.view().link, "unknown")
        self.assertEqual(validate(text("late"), svc.view()), Refusal("link"))
        self.assertEqual(svc.send(text("late")), Refusal("stopped"))

    def test_a_device_changes_no_local_answer_refusal_or_stop(self):  # NETDEVICE1: device is accepted, unused
        svc = self.service()
        for device in ("", "dev-a", "dev-b"):
            self.assertEqual(svc.send({"name": "set_mode", "mode": "sesli"}, device=device).mode, "sesli")
            self.assertEqual(svc.send({"name": "talk_start"}, device=device), Refusal("not_available"))
            self.assertEqual(svc.send({"name": "send_text", "text": ""}, device=device),
                             svc.send({"name": "send_text", "text": ""}))
        self.assertEqual(svc.counters()["refusals"], 9)  # 3 talk_start + 6 empty send_text, each counted once
        self.assertEqual(svc.stop(5), "stopped")
        self.assertEqual(svc.send(text("late"), device="dev-a"), Refusal("stopped"))


class Raising:
    """Inbox / clock whose named methods raise forever; the rest pass through."""

    def __init__(self, inner, *names):
        self._inner, self._names = inner, names

    def __getattr__(self, name):
        if name in self._names:
            def boom(*_):
                raise RuntimeError("secret port text")
            return boom
        return getattr(self._inner, name)


class UnknownLog:
    def read(self):
        return "unknown"

    def get(self, key):
        return "unknown"

    def append(self, key, line):
        return "unknown"


def raises(_):
    raise RuntimeError("secret brain text")


class WorkerTests(Case):
    def test_view_starts_as_an_empty_model(self):
        gate = threading.Event()
        svc = self.service(Brain(gate))
        self.unblock(gate)
        view = svc.view()
        self.assertIs(type(view), ViewModel)
        self.assertEqual((view.rows, view.ring, view.mode, view.window), ((), "idle", "yazili", "small"))

    def test_thinking_while_the_brain_is_asked_and_new_sends_queue_in_order(self):
        gate = threading.Event()
        brain = Brain(gate)
        svc = self.service(brain)
        self.unblock(gate)
        svc.send(text("one"))
        self.assertTrue(until(lambda: svc.view().ring == "thinking"))
        self.assertEqual(self.texts(svc), ["one"])
        self.assertIs(type(svc.send(text("two"))), Command)  # accepted while the brain is busy
        gate.set()
        self.assertTrue(until(lambda: self.texts(svc) == ["one", "ok:one", "two", "ok:two"]), self.texts(svc))
        self.assertTrue(until(lambda: svc.view().ring == "idle"))
        self.assertEqual(brain.asked, ["one", "two"])
        self.assertEqual([r.who for r in svc.view().rows], ["Salih", "JARVIS", "Salih", "JARVIS"])

    def test_a_step_exception_is_counted_and_the_loop_goes_on(self):
        svc = self.service()

        class Once:
            def __init__(self, inner):
                self.inner, self.raised = inner, False

            def step(self):
                if not self.raised:
                    self.raised = True
                    raise RuntimeError("secret step text")
                return self.inner.step()

            def model(self):
                return self.inner.model()

        svc._core = Once(svc._core)
        svc.send(text("hello"))
        self.assertTrue(until(lambda: "ok:hello" in self.texts(svc)))
        counts = svc.counters()
        self.assertEqual((counts["errors"], counts["last_error"]), (1, "RuntimeError"))

    def test_ports_that_fail_forever_keep_view_and_send_responsive(self):
        cases = {
            "inbox.take": dict(inbox=Raising(Inbox(), "take")),
            "inbox.put": dict(inbox=Raising(Inbox(), "put")),
            "log unknown": dict(log=UnknownLog()),
            "clock": dict(clock=Raising(Tick(), "now")),
            "brain refused": dict(brain=Brain(answer=lambda _: "")),
            "brain raises": dict(brain=Brain(answer=raises)),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                svc = self.service(**kw)
                for n in range(3):
                    self.assertIn(type(svc.send(text(f"x{n}"))), (Command, Refusal))
                    self.assertIs(type(svc.view()), ViewModel)
                self.assertTrue(until(lambda: svc.counters()["steps"] + svc.counters()["errors"] >= 2))
                self.assertIs(type(svc.view()), ViewModel)
                self.assertEqual(svc.stop(5), "stopped")
                self.assertNotIn("secret", json.dumps(svc.counters()))
                self.assertEqual(svc.send(text("late")), Refusal("stopped"))
        self.assertEqual(self.service(inbox=Raising(Inbox(), "put")).send(text("a")), Refusal("inbox_unavailable"))

    def test_a_failed_brain_shows_a_system_row_and_is_counted(self):
        svc = self.service(Brain(answer=raises))
        svc.send(text("hi"))
        self.assertTrue(until(lambda: len(svc.view().rows) == 2))
        self.assertEqual([r.who for r in svc.view().rows], ["Salih", "Sistem"])
        self.assertEqual(svc.counters()["brain_failures"], 1)
        self.assertEqual(svc.counters()["last_error"], "RuntimeError")

    def test_answers_the_boundary_refuses_are_brain_failures(self):
        for answer, failures in (("a\x00b", 1), ("x" * 8001, 1), ("x" * 8000, 0)):
            with self.subTest(size=len(answer)):
                svc = self.service(Brain(answer=lambda q, a=answer: a))
                svc.send(text("hi"))
                self.assertTrue(until(lambda: len(svc.view().rows) == 2))
                self.assertEqual(svc.counters()["brain_failures"], failures)

    def test_a_stop_during_the_put_waits_for_the_send_which_is_accepted(self):
        gate = threading.Event()
        seen = []

        class StopInPut(Inbox):
            svc = None

            def put(self, item):
                super().put(item)
                if self.svc is not None:
                    stopper = threading.Thread(target=self.svc.stop, kwargs={"timeout": 0.1})
                    stopper.start()
                    stopper.join(0.2)  # stop() waits for the send lock: its flag is not set yet
                    seen.append(self.svc._stop.is_set())

        inbox, brain = StopInPut(), Brain(gate)
        svc = self.service(brain, inbox=inbox, boot="b00t")
        self.unblock(gate)  # after service(): cleanups run LIFO, so the gate opens before stop
        svc.send(text("a"))
        self.assertTrue(until(lambda: brain.asked == ["a"]))  # the worker is busy: it cannot take "b"
        inbox.svc = svc
        receipt = svc.send(text("b"))  # FACECILA4D K74: the receipt names the turn
        self.assertEqual(receipt, Command("send_text", text="b", entry_id=receipt.entry_id))
        self.assertRegex(receipt.entry_id, r"^in:pc:[A-Za-z0-9_.-]+$")
        self.assertEqual(seen, [False])
        self.assertTrue(until(svc._stop.is_set))
        self.assertEqual([i["id"] for i in inbox.take(10)], ["b00t-000000001", "b00t-000000002"])
        self.assertEqual(svc.send(text("c")), Refusal("stopped"))

    def test_counters_hold_no_message_text(self):
        svc = self.service()
        svc.send(text("SECRET-xyz-123"))
        self.assertTrue(until(lambda: "ok:SECRET-xyz-123" in self.texts(svc)))
        self.assertNotIn("SECRET", json.dumps(svc.counters()))
        self.assertEqual(set(svc.counters()), {"steps", "errors", "refusals", "brain_failures", "last_error"})


class StopAndLockTests(Case):
    def test_stop_while_the_brain_blocks_is_still_running_and_a_second_service_is_refused(self):
        root, gate = self.tmp(), threading.Event()
        port = Port(gate=gate)
        svc = self.default(root, port)
        self.unblock(gate)
        self.assertIs(type(svc), LocalService)
        svc.send(text("slow"))
        self.assertTrue(until(lambda: port.asked == ["slow"]))
        self.assertEqual(svc.stop(timeout=0.1), "still_running")
        self.assertEqual(self.default(root, Port()), Refusal("busy"))
        self.assertIs(type(svc.view()), ViewModel)
        gate.set()
        self.assertEqual(svc.stop(timeout=10), "stopped")
        again = self.default(root, Port())
        self.assertIs(type(again), LocalService)
        self.assertEqual(again.stop(), "stopped")

    def test_a_dead_process_lock_is_taken_over(self):
        root = self.tmp()
        state = root / "talk" / "state"
        state.mkdir(parents=True)
        (state / ls.LOCK_NAME).write_text(json.dumps({"pid": 4000000, "boot": "dead-boot-with-a-long-tail"}))
        svc = self.default(root, Port())
        self.assertIs(type(svc), LocalService)
        self.assertEqual(svc.stop(), "stopped")
        self.assertEqual(json.loads((state / ls.LOCK_NAME).read_text()), {"pid": os.getpid(), "boot": svc._boot})

    def test_a_brain_port_failure_is_a_failed_reply_row(self):
        svc = self.default(self.tmp(), Port(fail=True))
        svc.send(text("x"))
        self.assertTrue(until(lambda: len(svc.view().rows) == 2))
        self.assertEqual([r.who for r in svc.view().rows], ["Salih", "Sistem"])


class HostileTests(Case):
    def test_hostile_command_text_is_data_or_a_refusal_never_an_exception(self):
        inbox = Inbox()
        svc = self.service(inbox=inbox)
        each(self, HOSTILE_TEXT + HOSTILE_JSON, lambda v: self.assertIn(type(svc.send(text(v))), (Command, Refusal)))
        self.assertEqual(svc.send(text("a\ud800b")), Refusal("text must be valid unicode"))
        self.assertIs(type(svc.send(text("A" * 100000))), Refusal)
        not_text = tuple(v for v in HOSTILE_NUMBERS if type(v) is not str)  # the set also holds numeric strings
        each(self, not_text, lambda v: self.assertIs(type(svc.send(text(v))), Refusal))
        each(self, HOSTILE_NUMBERS + (None, [], "send_text", 1, {"name": "send_text"}),
             lambda v: self.assertIs(type(svc.send(v)), Refusal))
        self.assertTrue(until(lambda: inbox.take(1000) == []))
        self.assertEqual(svc.counters()["errors"], 0)
        self.assertIs(type(svc.view()), ViewModel)


class RestartTests(Case):
    def test_a_restart_never_asks_twice_nor_writes_a_second_reply(self):
        root = self.tmp()
        log = root / "talk" / ls.LOG_NAME
        port1 = Port()
        svc1 = self.default(root, port1)
        svc1.send(text("first"))
        self.assertTrue(until(lambda: "ok:first" in self.texts(svc1)))
        self.assertEqual(svc1.stop(), "stopped")

        port2 = Port()
        svc2 = self.default(root, port2, start=1000)
        self.assertIs(type(svc2), LocalService)
        self.assertTrue(until(lambda: "ok:first" in self.texts(svc2)))
        svc2.send(text("second"))
        self.assertTrue(until(lambda: "ok:second" in self.texts(svc2)))
        self.assertEqual(port2.asked, ["second"])
        self.assertEqual(svc2.stop(), "stopped")

        inbox, brain3 = Inbox(), Brain()  # the first item delivered again, as after a crash before its ack
        inbox.put({"id": f"{svc1._boot}-000000001", "kind": "text", "text": "first"})
        svc3 = self.service(brain3, inbox=inbox, log=KeyedFile(log), clock=Tick(10**6))
        self.assertTrue(until(lambda: inbox.take(10) == []))
        self.assertEqual(brain3.asked, [])
        self.assertEqual(svc3.stop(), "stopped")
        self.assertEqual(port1.asked, ["first"])
        keys = file_keys(log)
        self.assertEqual(set(keys.values()), {1})
        self.assertEqual(sum(k.startswith("reply:") for k in keys), 2)


    def test_a_clock_that_restarts_below_the_log_still_shows_new_turns(self):
        root = self.tmp()
        svc1 = self.default(root, Port(), start=10**6)  # long uptime before the reboot
        for n in range(20):  # 40 rows: more than the window holds
            svc1.send(text(f"m{n}"))
            until(lambda n=n: f"ok:m{n}" in self.texts(svc1))  # TURNQUEUE1RFIX2: one turn at a time, never "busy"
        self.assertTrue(until(lambda: "ok:m19" in self.texts(svc1)))
        self.assertEqual(svc1.stop(), "stopped")

        svc2 = self.default(root, Port(), start=1)  # a monotonic clock restarts near 0 after a reboot
        svc2.send(text("late"))
        self.assertTrue(until(lambda: "ok:late" in self.texts(svc2)))
        self.assertEqual(self.texts(svc2)[-2:], ["late", "ok:late"])

    def test_a_malformed_huge_time_in_the_log_is_not_a_watermark(self):
        root = self.tmp()
        log = root / "talk" / ls.LOG_NAME
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps({"key": "reply:x", "kind": "reply", "text": "t", "time": 2**70}) + "\n", "ascii")
        svc = self.default(root, Port())
        svc.send(text("hi"))
        self.assertTrue(until(lambda: "ok:hi" in self.texts(svc)))

    def test_an_unreadable_log_at_start_refuses_and_releases_the_lock(self):
        root = self.tmp()
        svc1 = self.default(root, Port(), start=10**6)
        for n in range(20):  # a history larger than the window, far above a fresh clock
            svc1.send(text(f"m{n}"))
            until(lambda n=n: f"ok:m{n}" in self.texts(svc1))  # TURNQUEUE1RFIX2: one turn at a time, never "busy"
        self.assertTrue(until(lambda: "ok:m19" in self.texts(svc1)))
        self.assertEqual(svc1.stop(), "stopped")

        with mock.patch.object(KeyedFile, "read", side_effect=PermissionError):  # a sharing violation
            self.assertEqual(self.default(root, Port(), start=1), Refusal("log_unavailable"))
        svc2 = self.default(root, Port(), start=1)  # the lock was released: a retry starts
        self.assertIs(type(svc2), LocalService)
        svc2.send(text("late"))
        self.assertTrue(until(lambda: "ok:late" in self.texts(svc2)))
        self.assertEqual(self.texts(svc2)[-2:], ["late", "ok:late"])

    def write_log(self, root, *raws):
        log = root / "talk" / ls.LOG_NAME
        log.parent.mkdir(parents=True)
        log.write_text("".join(raw + "\n" for raw in raws), "ascii")
        return log

    def test_a_stored_time_up_to_the_cap_still_orders_new_turns_after_it(self):
        root = self.tmp()
        log = self.write_log(root, json.dumps({"key": "reply:x", "kind": "reply", "text": "t", "time": ls.MAX_AFTER_MS}))
        svc = self.default(root, Port(), start=1)
        self.assertIs(type(svc), LocalService)
        svc.send(text("hi"))
        self.assertTrue(until(lambda: "ok:hi" in self.texts(svc)))
        times = [json.loads(raw)["time"] for raw in log.read_text("ascii").splitlines()[1:]]
        self.assertEqual(len(times), 2)
        self.assertTrue(all(t > ls.MAX_AFTER_MS for t in times), times)

    def test_a_stored_time_past_the_cap_refuses_and_releases_the_lock(self):
        for time_ms in (ls.MAX_AFTER_MS + 1, 2**63 - 1):
            with self.subTest(time=time_ms):
                root = self.tmp()
                self.write_log(root, json.dumps({"key": "reply:x", "kind": "reply", "text": "t", "time": time_ms}))
                self.assertEqual(self.default(root, Port()), Refusal("log_time"))
                self.assertEqual(self.default(root, Port()), Refusal("log_time"))  # not "busy"

    def test_a_deeply_nested_record_is_skipped_not_the_whole_log(self):
        root = self.tmp()
        good = {"key": "reply:x", "kind": "reply", "text": "t", "time": 5}
        log = self.write_log(root, "[" * 10000, json.dumps(good))
        self.assertEqual(KeyedFile(log).get("reply:x"), good)
        svc = self.default(root, Port())
        self.assertIs(type(svc), LocalService)
        svc.send(text("hi"))
        self.assertTrue(until(lambda: "ok:hi" in self.texts(svc)))


class StaticTests(unittest.TestCase):
    def test_no_network_or_process_imports(self):
        banned = {"socket", "http", "urllib", "ssl", "subprocess"}
        found = set()
        for node in ast.walk(ast.parse(SOURCE.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                found.add((node.module or "").split(".")[0])
        self.assertTrue(found)
        self.assertFalse(found & banned, found & banned)


class CleanupOrderTests(unittest.TestCase):
    def test_every_gate_opens_after_the_service_it_blocks_is_made(self):
        # cleanups run LIFO: unblock() before service()/default() lets stop() run first and leak the worker
        def calls(node, names):
            return [c.lineno for c in ast.walk(node) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                    and isinstance(c.func.value, ast.Name) and c.func.value.id == "self" and c.func.attr in names]

        tree = ast.parse(Path(__file__).read_text("utf-8"))
        tests = [f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name.startswith("test_")]
        early = [f"{f.name}:{line}" for f in tests for line in calls(f, {"unblock"})
                 if not any(made < line for made in calls(f, {"service", "default"}))]
        self.assertTrue(any(calls(f, {"unblock"}) for f in tests))
        self.assertEqual(early, [])


RAISE = object()
SNAP_A = {"board": pane_values.board({"stale": True}), "remaining": None,
          "topics": pane_values.topics({"group": "g", "topics": [{"id": "t1", "title": "One"}]})}
SNAP_B = dict(SNAP_A, board=pane_values.board({"stale": False}))
DEFAULT_PANES = ({}, None, {"group": "", "topics": []})


class FakeFeed:
    """Stand-in for pane_feed.Feed: returns .snap, or raises when .snap is RAISE."""

    def __init__(self, snap):
        self.snap, self.calls = snap, 0

    def snapshot(self):
        self.calls += 1
        if self.snap is RAISE:
            raise RuntimeError("feed down")
        return self.snap


def bumps(views):
    """What net_server's version does: one bump per view unequal to the last presented one."""
    return sum(1 for last, view in zip(views, views[1:]) if view != last)


def panes(view):
    return view.board, view.remaining, view.topics


class FeedTests(Case):
    """FACEPANEHOOK1: pane values from the feed; the view changes only when they change."""

    def fed(self, snap, start=0.0):
        feed, clock = FakeFeed(snap), [start]
        svc = self.service(feed=feed, feed_clock=lambda: clock[0])

        def done():
            return svc.feed_counters()["changes"] + svc.feed_counters()["failures"] >= 1

        self.assertTrue(until(done))  # the worker's first poll ran to its end
        return svc, feed, clock

    @staticmethod
    def poll(svc, clock, step=ls.FEED_SECONDS):
        clock[0] += step
        svc._poll_feed()

    def test_the_same_snapshot_100_times_keeps_the_view_one_change_bumps_once(self):
        self.assertTrue(SNAP_A["topics"]["topics"])
        svc, feed, clock = self.fed(SNAP_A)
        self.assertEqual(panes(svc.view()), (SNAP_A["board"], None, SNAP_A["topics"]))
        views = [svc.view()]
        for _ in range(100):
            self.poll(svc, clock)
            views.append(svc.view())
        self.assertGreaterEqual(feed.calls, 101)
        self.assertEqual(0, bumps(views))
        feed.snap = {key: (dict(value) if type(value) is dict else value) for key, value in SNAP_A.items()}
        self.poll(svc, clock)  # equal content, new objects: still no bump
        views.append(svc.view())
        self.assertEqual(0, bumps(views))
        before = len(views)
        feed.snap = SNAP_B
        self.poll(svc, clock)
        self.assertTrue(until(lambda: svc.view().board == SNAP_B["board"]))
        views.append(svc.view())
        for _ in range(10):
            self.poll(svc, clock)
            views.append(svc.view())
        self.assertEqual(1, bumps(views[before - 1:]))

    def test_the_feed_is_read_at_most_every_feed_seconds(self):
        svc, feed, clock = self.fed(SNAP_A)
        calls = feed.calls
        clock[0] += ls.FEED_SECONDS - 0.5
        for _ in range(50):
            svc._poll_feed()
        self.assertEqual(calls, feed.calls)
        self.poll(svc, clock, 0.5)
        self.assertIn(feed.calls, (calls + 1, calls + 2))  # this poll, maybe the worker's too

    def assert_closed(self, svc, feed, reads=0):
        calls = feed.calls
        for _ in range(50):
            svc._poll_feed()
        self.assertLessEqual(feed.calls, calls + reads)

    def test_a_nan_clock_keeps_the_feed_gate_closed(self):
        svc, feed, _ = self.fed(SNAP_A, start=float("nan"))
        self.assert_closed(svc, feed)

    def test_an_infinite_clock_keeps_the_feed_gate_closed(self):
        for start in (float("inf"), float("-inf")):
            with self.subTest(start=start):
                svc, feed, _ = self.fed(SNAP_A, start=start)
                self.assert_closed(svc, feed)

    def test_a_none_clock_keeps_the_feed_gate_closed(self):
        svc, feed, _ = self.fed(SNAP_A, start=None)
        self.assert_closed(svc, feed)

    def test_a_clock_that_turns_nan_keeps_the_feed_gate_closed(self):
        svc, feed, clock = self.fed(SNAP_A)
        clock[0] = float("nan")
        self.assert_closed(svc, feed)

    def test_a_clock_that_turns_infinite_reads_the_feed_once_then_stays_closed(self):
        svc, feed, clock = self.fed(SNAP_A)
        clock[0] = float("inf")
        self.assert_closed(svc, feed, reads=1)

    def test_a_feed_that_always_raises_still_serves_views_with_default_panes(self):
        svc, feed, clock = self.fed(RAISE)
        for _ in range(5):
            self.poll(svc, clock)
        self.assertGreaterEqual(svc.feed_counters()["failures"], 6)
        self.assertEqual(0, svc.feed_counters()["changes"])
        self.assertIs(type(svc.view()), ViewModel)
        self.assertEqual(DEFAULT_PANES, panes(svc.view()))
        self.assertEqual({"steps", "errors", "refusals", "brain_failures", "last_error"}, set(svc.counters()))
        self.assertIs(type(svc.send(text("hi"))), Command)
        self.assertTrue(until(lambda: "hi" in self.texts(svc)))
        self.assertEqual(DEFAULT_PANES, panes(svc.view()))

    def test_raises_and_junk_after_a_good_snapshot_keep_the_last_good_one(self):
        svc, feed, clock = self.fed(SNAP_A)
        good = svc.view()
        junk = (RAISE, None, [], "x", 1.5, {}, {"board": {}}, dict(SNAP_A, extra=1), *HOSTILE_JSON[:5])
        for value in junk:
            failures = svc.feed_counters()["failures"]
            feed.snap = value
            self.poll(svc, clock)
            self.assertGreater(svc.feed_counters()["failures"], failures, repr(value))
            self.assertEqual(good, svc.view())
        feed.snap = SNAP_A
        self.poll(svc, clock)
        self.assertEqual(good, svc.view())

    def test_the_remote_origin_gets_the_same_pane_values_through_the_view_json(self):
        svc, feed, clock = self.fed(SNAP_B)
        local = svc.view()
        boot, version, remote = wire.decode_view(wire.encode_view(svc._boot, 7, local))
        self.assertEqual((svc._boot, 7), (boot, version))
        self.assertEqual(local, remote)
        self.assertEqual((SNAP_B["board"], None, SNAP_B["topics"]), panes(remote))

    def test_no_feed_keeps_default_panes(self):
        svc = self.service()
        self.assertEqual(DEFAULT_PANES, panes(svc.view()))
        self.assertEqual({"polls": 0, "changes": 0, "failures": 0}, svc.feed_counters())

    def test_default_builds_one_feed_under_its_own_root(self):
        root = self.tmp()
        with mock.patch.object(ls.board_src, "loader", wraps=ls.board_src.loader) as loader, \
                mock.patch.object(ls.pane_feed, "make", wraps=ls.pane_feed.make) as make:
            svc = self.default(root, Port())
        self.assertIs(type(svc), LocalService)
        self.assertEqual(1, make.call_count)
        self.assertEqual(root / "talk" / "state", make.call_args.args[2])
        self.assertEqual(root / "build" / "pano" / ls.BOARD_NAME, loader.call_args.args[0])
        self.assertEqual(root / "build" / "pano", loader.call_args.kwargs["pano_dir"])
        self.assertIs(type(svc._feed), pane_feed.Feed)
        self.assertTrue(until(lambda: svc.feed_counters()["polls"] >= 1))
        self.assertEqual(0, svc.feed_counters()["failures"])
        self.assertIsNone(svc.view().remaining)
        self.assertEqual({"group": "", "topics": []}, svc.view().topics)

    def test_default_takes_an_injected_feed(self):
        feed = FakeFeed(SNAP_A)
        svc = LocalService.default(self.tmp(), Port(), clock=itertools.count(1).__next__, feed=feed)
        self.addCleanup(svc.stop)
        self.assertIs(feed, svc._feed)
        self.assertTrue(until(lambda: svc.view().topics == SNAP_A["topics"]))


TITLES = ("Alpha konu", "Beta konu", "Gamma konu")
IDS = ("tid-a", "tid-b", "tid-c")


class Store:
    """Stand-in for talk_focus.FocusState: records proposals; raises or asks when told to."""

    def __init__(self, mode="switch"):
        self.focus, self.mode, self.proposals = Focus("p", TITLES[0]), mode, []

    def apply(self, proposal, projects):
        self.proposals.append((proposal, projects))
        if self.mode == "raise":
            raise RuntimeError(TITLES[1])
        if self.mode == "ask":
            return Decision(Action.ASK, self.focus, question="?")
        self.focus = Focus(self.focus.project, proposal.topic)
        return Decision(Action.SWITCH, self.focus)


class StoreFeed(FakeFeed):
    """Three topics; the current one is whatever the store holds."""

    def __init__(self, store):
        super().__init__(None)
        self.store = store

    def snapshot(self):
        self.calls += 1
        topics = [{"id": i, "title": t, "current": t == self.store.focus.topic} for i, t in zip(IDS, TITLES)]
        return dict(SNAP_A, topics=pane_values.topics({"group": "g", "topics": topics}))


def current(view):
    return [t["id"] for t in view.topics["topics"] if t["current"]]


def topic_open(topic_id):
    return {"name": "topic_open", "topic_id": topic_id}


class TopicOpenTests(Case):
    """FACETOPICSVC1: topic_open moves the injected focus store; recap has no producer."""

    def stored(self, focus):
        store = focus if focus is not None else Store()
        feed, clock = StoreFeed(store), [0.0]
        self.log = self.tmp() / "log.jsonl"
        svc = self.service(log=KeyedFile(self.log), feed=feed, feed_clock=lambda: clock[0], focus=focus)
        self.assertTrue(until(lambda: len((svc.view().topics or {}).get("topics", [])) == 3))
        return svc, store, feed, clock

    def test_a_known_topic_moves_the_focus_and_the_next_view_shows_it_current(self):
        svc, store, feed, clock = self.stored(Store())
        self.assertEqual((True, False), (svc.view().topic_switch, svc.view().recap))
        self.assertEqual([IDS[0]], current(svc.view()))
        calls = feed.calls
        self.assertEqual(Command("topic_open", topic_id=IDS[1]), svc.send(topic_open(IDS[1])))
        self.assertEqual([(Proposal(Intent.CHAT, topic=TITLES[1]), ())], store.proposals)
        self.assertEqual(TITLES[1], store.focus.topic)
        self.assertEqual([IDS[1]], current(svc.view()))
        self.assertTrue(until(lambda: feed.calls > calls))  # the reset gate let the worker poll
        FeedTests.poll(svc, clock)
        self.assertEqual([IDS[1]], current(svc.view()))

    def test_an_unknown_id_and_the_current_id_do_not_apply(self):
        svc, store, _, _ = self.stored(Store())
        before = svc.view()
        self.assertEqual(Refusal("unknown_topic"), svc.send(topic_open("tid-missing")))
        self.assertEqual(Command("topic_open", topic_id=IDS[0]), svc.send(topic_open(IDS[0])))
        self.assertIs(before, svc.view())
        self.assertEqual([], store.proposals)
        self.assertEqual(1, svc.counters()["refusals"])

    def test_a_raising_or_asking_store_refuses_and_the_service_keeps_serving(self):
        for mode in ("raise", "ask"):
            with self.subTest(mode=mode):
                svc, store, _, _ = self.stored(Store(mode))
                before = svc.view()
                self.assertEqual(Refusal("topic_switch_failed"), svc.send(topic_open(IDS[2])))
                self.assertIs(before, svc.view())
                self.assertEqual(TITLES[0], store.focus.topic)
                receipt = svc.send(text("hi"))  # FACECILA4D K74: the receipt names the turn
                self.assertEqual(Command("send_text", text="hi", entry_id=receipt.entry_id), receipt)
                self.assertRegex(receipt.entry_id, r"^in:pc:[A-Za-z0-9_.-]+$")
                self.assertTrue(until(lambda: "ok:hi" in " ".join(self.texts(svc))))

    def test_no_holder_or_a_holder_without_apply_has_no_topic_switch(self):
        class FocusOnly:
            focus = Focus("p", TITLES[0])

        class BadApply(FocusOnly):
            apply = "not callable"

        for holder in (None, FocusOnly(), BadApply()):
            with self.subTest(holder=type(holder).__name__):
                svc, _, _, _ = self.stored(holder)
                self.assertIs(False, svc.view().topic_switch)
                self.assertEqual(Refusal("not_available"), svc.send(topic_open(IDS[1])))

    def test_recap_is_not_available_with_or_without_a_store(self):
        for holder in (None, Store()):
            with self.subTest(store=holder is not None):
                svc, _, _, _ = self.stored(holder)
                self.assertIs(False, svc.view().recap)
                self.assertEqual(Refusal("not_available"), svc.send({"name": "recap"}))

    def test_no_title_or_id_in_counters_reprs_refusals_or_the_log(self):
        for mode in ("switch", "raise", "ask"):
            svc, _, _, _ = self.stored(Store(mode))
            seen = [svc.send(topic_open(i)) for i in (IDS[1], IDS[2], "tid-missing", IDS[0])]
            seen.append(svc.send({"name": "recap"}))
            text_out = repr([r for r in seen if type(r) is Refusal]) + repr(svc.counters())
            text_out += repr(svc.feed_counters()) + repr(svc)
            text_out += self.log.read_text("utf-8") if self.log.exists() else ""
            for secret in TITLES + IDS + ("tid-missing",):
                self.assertNotIn(secret, text_out)

    def test_default_hands_the_same_holder_to_the_topics_loader(self):
        for holder in (Store(), None):
            with self.subTest(store=holder is not None):
                root = self.tmp()
                with mock.patch.object(ls.talk_topics_src, "loader", wraps=ls.talk_topics_src.loader) as loader:
                    svc = LocalService.default(root, Port(), clock=itertools.count(1).__next__, focus=holder)
                self.addCleanup(svc.stop)
                self.assertIs(LocalService, type(svc))
                given = loader.call_args.args[0]
                if holder is None:
                    self.assertIs(ls._NoFocus, type(given))
                else:
                    self.assertIs(holder, given)
                self.assertIs(holder is not None, svc.view().topic_switch)


class Sent:
    """One attachment index record already sent to the phone."""

    def __init__(self, entry):
        self.name, self.bytes, self.kind = f"{entry}.txt", 12, "txt"
        self.attachment_id, self.origin, self.phone = "a" + entry.replace(":", "-"), "pc", "sent"


class SentIndex:
    """Attachment index stand-in: one sent chip on every PC turn row, no pending drafts."""

    def for_entry(self, entry):
        return (Sent(entry),)

    def pending(self, device):
        return ()


class PagedPhoneViewTests(Case):
    """PHONEVIEWTEST1: a paged device keeps phone_ready and the sent-row chips of the newest view."""

    # The worker republishes Core's own model on every pass; parked for the whole test (stop's wake
    # still ends it), no idle re-pass wipes the published turns. resize/show_older never wake it.
    @mock.patch.object(ls, "IDLE_SECONDS", 3600.0)
    def test_paged_view_matches_newest_phone_fields(self):
        for device in (ls.LOCAL_DEVICE, "0123456789abcdef"):  # Predator local window, Nitro remote window
            with self.subTest(device=device):
                svc = self.service(phone=lambda aid: None, phone_ready=lambda: True, attachments=SentIndex())
                self.assertTrue(until(lambda: svc.counters()["steps"] >= 1))  # its own publish is done
                self.assertEqual(0, svc.counters()["errors"])
                svc._publish({"turns": [{"id": f"t{i}", "kind": "text", "state": "reply", "text": f"soru {i}",
                                         "reply": f"cevap {i}"} for i in range(250)]})
                self.assertIs(type(svc.send({"name": "resize", "size": "large"})), Command)
                self.assertIs(type(svc.send({"name": "show_older"}, device)), Command)
                paged, newest = svc.view(device), svc.view(None)
                self.assertGreater(paged.newer, 0)
                self.assertIs(newest.phone_ready, True)
                self.assertIs(paged.phone_ready, newest.phone_ready)
                chips = {r.entry_id: r.chips for r in newest.rows if r.entry_id.startswith("in:pc:")}
                both = [r for r in paged.rows if r.entry_id in chips]
                self.assertTrue(both)
                for row in both:
                    self.assertEqual(chips[row.entry_id], row.chips)
                    self.assertEqual(("sent",), tuple(c.phone for c in row.chips))


class DoraGateTests(Case):  # N5DORAGATE1: _Taking._gate, _PortBrain and _entries on the service this file owns
    def test_dora_text_becomes_one_system_note_and_reaches_no_log_or_runner(self):
        word = dora_screen.load_deny()[2][0][0]
        calls = []

        def runner(argv, stdin, timeout):
            calls.append(stdin)
            return (0, b"ok", "s-1", False)

        port = BrainPort(runner, lambda *_: ("brain",), object(), {}, Tick().now, 30.0, 1000)  # (session, tools[, entry])
        root = self.tmp()
        svc = self.service(ls._PortBrain(port), log=KeyedFile(root / "log.jsonl"))
        svc.send(text(f"soru {word} hakkinda"))
        self.assertTrue(until(lambda: ls.DORA_NOTE in self.texts(svc)))
        rows = svc.view().rows
        self.assertEqual([r.text for r in rows], [ls.DORA_NOTE])
        self.assertEqual(calls, [])
        stored = b"".join(p.read_bytes() for p in root.rglob("*") if p.is_file())
        self.assertNotIn(word.encode(), stored)
        svc.send(text("clean question"))  # a clean turn still reaches the runner
        self.assertTrue(until(lambda: "ok" in self.texts(svc)))
        self.assertEqual(calls, [b"clean question"])


class VoiceJobs:
    """VOICECMD3: a job source stand-in; stop() records each call and stops nothing."""

    def __init__(self, *rows):
        self.rows, self.stops, self._lock = list(rows), [], threading.Lock()

    def jobs(self):
        return [Job(i, "speech", t, st, None, sp, 1, None if st in ("running", "stop_failed") else 2)
                for i, t, st, sp in self.rows]

    def stop(self, job_id):
        with self._lock:
            self.stops.append(job_id)
        return SimpleNamespace(items=())


def with_bad_row(snapshot):
    """build_view plus one running row whose title is no text, so the real jobs_view skips and counts it."""
    view = build_view(snapshot)
    return dataclasses.replace(view, running=(*view.running, dataclasses.replace(view.running[0], id="bad", title=None)))


VOICE_NOW = 1_800_000_000
VOICE_REMOTE = "a" * 16
VOICE_BOARD = pane_values.board({"updated": VOICE_NOW, "lanes_max": 2, "queue_rows": [{"title": "t", "id": "S1"}]})


class VoiceCmdTests(Case):
    """VOICECMD3: L0 commands act only through _stop_job / _conveyor_control / _topic_open (D1, D2)."""

    def voice(self, *rows, requests=True, **kw):
        jobs, root = VoiceJobs(*rows), self.tmp()
        writer = conv_request.Writer(root, token=None) if requests else None
        feed = kw.pop("feed", None) or FakeFeed({"board": VOICE_BOARD, "remaining": None,
                                                 "topics": pane_values.topics({"group": "g", "topics": []})})
        self.brain = Brain()
        svc = self.service(self.brain, feed=feed, feed_clock=lambda: 0.0, requests=writer,
                           wall=lambda: VOICE_NOW, jobs=jobs, **kw)
        self.assertTrue(until(lambda: svc.feed_counters()["changes"] + svc.feed_counters()["failures"] >= 1))
        return svc, jobs

    def say(self, svc, words, device=None):
        receipt = svc.send(text(words), device=device)
        self.assertIsInstance(receipt, Command)
        self.assertIsNone(receipt.entry_id, words)  # handled here: no turn, the window never waits
        rows = [r for r in svc.view(device or LOCAL_DEVICE).rows if str(r.entry_id).startswith("voice:")]
        return max(rows, key=lambda r: int(r.entry_id.partition(":")[2])).text  # the newest; a chat row may follow it

    def chat(self, svc, words, device=None):
        """The words reach the brain as one turn and no command answers them."""
        rows, asked = svc._voice_n, self.brain.asked.count(words)
        self.assertRegex(svc.send(text(words), device=device).entry_id, r"^in:pc:", words)
        self.assertEqual(svc._voice_n, rows, words)
        self.assertTrue(until(lambda: self.brain.asked.count(words) == asked + 1), words)

    def chat_asked(self, svc, words, question, device=None):
        """The words reach the brain as one turn and the open question is asked once more (VOICEUSE1)."""
        rows, asked = svc._voice_n, self.brain.asked.count(words)
        self.assertRegex(svc.send(text(words), device=device).entry_id, r"^in:pc:", words)
        self.assertEqual(svc._voice_n, rows + 1, words)
        said = [r for r in svc.view(device or LOCAL_DEVICE).rows if str(r.entry_id).startswith("voice:")]
        self.assertEqual(max(said, key=lambda r: int(r.entry_id.partition(":")[2])).text, question)
        self.assertTrue(until(lambda: self.brain.asked.count(words) == asked + 1), words)

    def reading(self, device):
        """A service with one spoken row, one running job and device's cancel waiting for its yes."""
        from tests import test_face_speak_port as speak_port, test_tts_barge as barge  # they import this module
        self._old = set(threading.enumerate())
        said = []
        fake = barge.BargeSpeaker(said)
        svc, jobs = self.voice(("j1", "A", "running", True), speaker=fake, said=said,
                               outbox=speak_port.outbox.Outbox(clock=lambda: 0.0), speak_wait=0.0)
        eid = speak_port.jarvis_row(svc)
        self.assertEqual(self.say(svc, "iptal", device=device), ls._VOICE_ASK_STOP)
        return (svc, jobs, fake, lambda: self.assertIsInstance(barge.ServiceBargeTests.ask(svc, eid, device), Command),
                lambda: speak_port.SpeakServiceTests.settle(self, svc))

    @staticmethod
    def asks(svc, device=LOCAL_DEVICE):
        return [r["action"] for r in svc.view(device).conveyor_requests]

    def test_chat_text_still_goes_to_inbox(self):
        gate, inbox = threading.Event(), Inbox()
        svc = self.service(Brain(gate), inbox=inbox, jobs=VoiceJobs(("j1", "A", "running", True)))
        self.unblock(gate)
        for words in ("merhaba nasılsın", "devam edelim", "evet"):
            receipt = svc.send(text(words))
            self.assertRegex(receipt.entry_id, r"^in:pc:[A-Za-z0-9_.-]+$")
        self.assertEqual([i["text"] for i in inbox.take(10)], ["merhaba nasılsın", "devam edelim", "evet"])

    def test_iptal_with_no_running_job_does_not_stop(self):
        svc, jobs = self.voice(("j1", "Gizli", "done", True))
        self.assertEqual(self.say(svc, "iptal"), vc.ASK_CANCEL.text)
        self.assertEqual(self.brain.asked, [])
        self.chat(svc, "evet durdur")  # nothing was asked: plain words
        self.assertEqual(jobs.stops, [])

    def test_iptal_with_two_jobs_asks_and_stops_none(self):
        svc, jobs = self.voice(("j1", "Gizli", "running", True), ("j2", "B", "running", True))
        line = self.say(svc, "İPTAL")
        self.assertEqual(line, vc.ASK_CANCEL.text)
        self.assertNotIn("Gizli", line)
        self.chat(svc, "evet durdur")
        self.assertEqual(jobs.stops, [])

    def test_neg_iptal_single_job_asks_first_and_stops_nothing_without_confirm(self):
        svc, jobs = self.voice(("j1", "Gizli", "running", True))
        line = self.say(svc, "iptal")
        self.assertEqual(line, ls._VOICE_ASK_STOP)  # D2: even one target asks first
        self.assertNotIn("Gizli", line)
        self.assertEqual((jobs.stops, self.brain.asked), ([], []))

    def test_iptal_single_job_confirmed_calls_stop_once(self):
        svc, jobs = self.voice(("j1", "A", "running", True), ("j2", "B", "done", True))
        self.say(svc, "iptal et")
        self.assertEqual(self.say(svc, "Evet durdur."), ls._VOICE_STOPPED)
        self.chat(svc, "evet durdur")  # a confirm runs once
        self.assertEqual(jobs.stops, ["j1"])

    def test_confirm_words_may_have_marks_on_both_sides(self):
        svc, jobs = self.voice(("j1", "A", "running", True))
        self.say(svc, "iptal")
        self.assertEqual(self.say(svc, "... evet durdur!"), ls._VOICE_STOPPED)
        self.assertEqual(jobs.stops, ["j1"])

    def test_confirm_race_stops_once(self):
        svc, jobs = self.voice(("j1", "A", "running", True))
        self.say(svc, "iptal")
        start, got, errors = threading.Barrier(2), [], []

        def confirm():
            try:
                start.wait(5)
                got.append(svc.send(text("evet durdur")))
            except Exception as error:  # noqa: BLE001 - a thread's failure must fail the test
                errors.append(error)
        threads = [threading.Thread(target=confirm) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual((errors, [t.is_alive() for t in threads]), ([], [False, False]))
        self.assertEqual(sorted(r.entry_id is None for r in got), [False, True])  # one confirm, one plain text
        self.assertEqual(jobs.stops, ["j1"])  # CK10: the pending pop is atomic

    def test_neg_confirm_word_for_other_pending_action_does_nothing(self):
        svc, jobs = self.voice(("j1", "A", "running", True))
        self.say(svc, "iptal")
        self.assertEqual(self.say(svc, "evet devam"), ls._VOICE_NO_PENDING)
        self.chat(svc, "evet durdur")  # the wrong word cleared it
        self.say(svc, "devam et")
        self.assertEqual(self.say(svc, "evet durdur"), ls._VOICE_NO_PENDING)
        self.assertEqual((jobs.stops, self.asks(svc)), ([], []))

    def test_neg_unrelated_message_clears_pending_confirm(self):
        svc, jobs = self.voice(("j1", "A", "running", True))
        self.say(svc, "iptal")
        self.chat(svc, "merhaba")
        self.chat(svc, "evet durdur")
        self.say(svc, "iptal")
        self.say(svc, "iptal", device=VOICE_REMOTE)  # another device's message keeps this one's pending
        self.assertEqual(self.say(svc, "evet durdur", device=VOICE_REMOTE), ls._VOICE_STOPPED)
        self.assertEqual(self.say(svc, "evet durdur"), ls._VOICE_STOPPED)
        self.assertEqual(jobs.stops, ["j1", "j1"])  # each device confirmed its own ask, once each

    def test_devam_without_confirm_does_not_resume(self):
        svc, _ = self.voice()
        self.assertEqual(self.say(svc, "devam"), ls._VOICE_ASK_RESUME)
        self.assertEqual(self.asks(svc), [])
        self.assertEqual(self.say(svc, "evet devam"), ls._VOICE_RESUMED)
        self.assertEqual(self.asks(svc), ["resume"])

    def test_unknown_outcome_job_never_restarted(self):
        svc, jobs = self.voice(("j1", "A", "unknown_outcome", False), ("j2", "B", "stop_failed", True))
        self.assertEqual(self.say(svc, "durum"), "Süren iş yok.")  # neither is an open state
        self.assertEqual(self.say(svc, "iptal"), vc.ASK_CANCEL.text)
        self.say(svc, "devam et")
        self.say(svc, "evet devam")
        self.assertEqual(jobs.stops, [])
        jobs.rows = [("j3", "C", "running", True)]
        self.assertIsInstance(svc.send({"name": "resize", "size": "small"}), Command)
        self.assertEqual(self.say(svc, "iptal"), ls._VOICE_ASK_STOP)
        jobs.rows = [("j3", "C", "unknown_outcome", False)]  # the outcome turns unknown before the yes
        self.assertIsInstance(svc.send({"name": "resize", "size": "large"}), Command)
        self.assertEqual(self.say(svc, "evet durdur"), ls._VOICE_GONE)
        self.assertEqual(jobs.stops, [])

    def test_duraklat_submits_conveyor_pause_not_n6(self):
        svc, _ = self.voice()
        self.assertEqual(self.say(svc, "duraklat"), ls._VOICE_PAUSED)
        self.assertEqual(self.say(svc, "beklet", device=VOICE_REMOTE), ls._VOICE_PAUSED)
        self.assertEqual((self.asks(svc), self.asks(svc, VOICE_REMOTE)), (["pause"], ["pause"]))
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        self.assertFalse([n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                          and "n6" in ast.dump(n)])  # D1: never N6's persistent PAUSE
        off, _ = self.voice(requests=False)
        self.assertEqual(self.say(off, "duraklat"), ls._VOICE_FAILED)  # the handler's refusal, never a fake ok

    def test_durum_replies_without_side_effect(self):
        svc, jobs = self.voice(("j1", "Gizli", "running", True), ("j2", "B", "done", True))
        line = self.say(svc, "Durum.")
        self.assertEqual(line, "1 iş sürüyor.")
        self.assertEqual((jobs.stops, self.asks(svc), self.brain.asked), ([], [], []))

    def test_yeni_konu_switches_focus(self):
        store = Store()
        svc, _ = self.voice(feed=StoreFeed(store), focus=store)
        self.assertTrue(until(lambda: len((svc.view().topics or {}).get("topics", [])) == 3))
        self.assertEqual(self.say(svc, "yeni konu"), vc.ASK_TOPIC.text)
        self.assertEqual(self.say(svc, "beta konu"), ls._VOICE_TOPIC)
        self.assertEqual(self.texts(svc)[-1], ls._VOICE_TOPIC)
        self.assertEqual(store.focus.topic, TITLES[1])
        self.say(svc, "konu değiştir")
        self.assertRegex(svc.send(text("Yepyeni")).entry_id, r"^in:pc:")  # no producer for a fresh title
        self.assertEqual(store.focus.topic, TITLES[1])

    def test_cancel_without_confirm_stops_nothing(self):
        for device in (LOCAL_DEVICE, VOICE_REMOTE):
            svc, jobs = self.voice(("j1", "Gizli", "running", True))
            for words in ("iptal", "iptal et", "durum", "iptal"):  # asking again is not a yes
                self.say(svc, words, device=device)
            for bare in ls._BARE_YES:  # V2VOICECONFIRM1FIX F5: a bare yes stops nothing and the question stays
                self.assertEqual(self.say(svc, bare, device=device), ls._VOICE_EXACT.format(bare, "evet durdur"), bare)
                self.assertNotIn(bare, self.brain.asked)
            self.assertEqual((jobs.stops, self.asks(svc, device)), ([], []))
            self.assertEqual(svc._voice_pending, {ls._voice_key(device): ("cancel", "j1")})

    def test_text_during_reading_is_never_a_command(self):
        for device in (LOCAL_DEVICE, VOICE_REMOTE):
            for words in ("evet durdur", "iptal", "duraklat", "durum"):
                svc, jobs, fake, read, settle = self.reading(device)  # a confirm is pending when the reading starts
                fake.gate, fake.entered = threading.Event(), threading.Event()
                self.addCleanup(fake.gate.set)  # voice() made the service above: opens before its stop()
                read()
                self.assertTrue(fake.entered.wait(10))
                rows = svc._voice_n
                # V2VOICECONFIRM1FIX, the one rule: with a question open no text of a reading runs or is lost
                self.assertIsNone(svc.send(text(words), device=device).entry_id, words)
                self.assertEqual((jobs.stops, self.asks(svc, device), svc._voice_n), ([], [], rows + 1), words)
                said = [r for r in svc.view(device).rows if str(r.entry_id).startswith("voice:")]
                self.assertEqual(max(said, key=lambda r: int(r.entry_id.partition(":")[2])).text,
                                 ls._VOICE_AGAIN.format("evet durdur"), words)
                self.assertEqual(svc.view(device).speech["state"], "stopped")  # it was the barge-in too
                fake.gate.set()
                settle()
                self.assertNotIn(words, self.brain.asked)  # the text is no chat turn either
                self.assertEqual(jobs.stops, [])  # the reading is over and nothing ran by itself
                self.assertEqual(self.say(svc, "evet durdur", device=device), ls._VOICE_STOPPED)  # kept, once
                self.assertEqual(jobs.stops, ["j1"])
                self.chat(svc, "evet durdur", device=device)  # and never twice
                self.assertEqual(jobs.stops, ["j1"])

    def test_command_ends_a_reading_in_its_done_state(self):
        for device in (LOCAL_DEVICE, VOICE_REMOTE):
            for words, line, stops in (("durum", "1 iş sürüyor.", []), ("duraklat", ls._VOICE_PAUSED, []),
                                       ("evet durdur", ls._VOICE_STOPPED, ["j1"])):
                svc, jobs, _, read, settle = self.reading(device)
                read()  # its last chunk is synthesized: the window still plays it
                self.assertTrue(until(lambda: svc.view(device).speech["state"] == "done"), words)
                self.assertEqual(self.say(svc, words, device=device), line)
                self.assertEqual(svc.view(device).speech["state"], "stopped", words)
                self.assertEqual(jobs.stops, stops)
                settle()

    def test_two_devices_confirm_race_stops_once(self):
        svc, jobs = self.voice(("j1", "A", "running", True))
        self.say(svc, "iptal")  # only the local window asked
        start, got, errors = threading.Barrier(2), [], []

        def confirm(device):
            try:
                start.wait(5)
                got.append(svc.send(text("evet durdur"), device=device))
            except Exception as error:  # noqa: BLE001 - a thread's failure must fail the test
                errors.append(error)
        threads = [threading.Thread(target=confirm, args=(d,)) for d in (LOCAL_DEVICE, VOICE_REMOTE)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual((errors, [t.is_alive() for t in threads]), ([], [False, False]))
        self.assertEqual([type(r) for r in got], [Command, Command])
        self.assertEqual(jobs.stops, ["j1"])
        self.assertEqual([r["text"] for r in svc._voice_rows[1:]], [ls._VOICE_STOPPED])  # the other's yes is plain text

    def test_neg_confirm_rechecks_the_job(self):
        for after in ((), (("j1", "A", "stop_failed", True),), (("j1", "A", "running", False),)):
            svc, jobs = self.voice(("j1", "A", "running", True))
            self.assertEqual(self.say(svc, "iptal"), ls._VOICE_ASK_STOP)
            jobs.rows = list(after)
            self.assertIsInstance(svc.send({"name": "resize", "size": "small"}), Command)
            self.assertEqual(self.say(svc, "evet durdur"), ls._VOICE_GONE, after)
            self.assertEqual(jobs.stops, [])

    def test_neg_refused_handler_is_never_reported_as_done(self):
        svc, jobs = self.voice(("j1", "A", "running", True), requests=False)
        self.say(svc, "devam")
        self.assertEqual(self.say(svc, "evet devam"), ls._VOICE_FAILED)
        self.say(svc, "iptal")
        with mock.patch.object(jobs, "stop", side_effect=RuntimeError("x")):
            self.assertEqual(self.say(svc, "evet durdur"), ls._VOICE_FAILED)
        store = Store()
        svc, _ = self.voice(feed=StoreFeed(store), focus=store)
        self.assertTrue(until(lambda: len((svc.view().topics or {}).get("topics", [])) == 3))
        self.say(svc, "yeni konu")
        with mock.patch.object(svc, "_topic_open", return_value=Refusal("not_available")):
            self.assertEqual(self.say(svc, "beta konu"), ls._VOICE_FAILED)

    def test_neg_stopped_service_acts_on_no_command(self):
        svc, _ = self.voice()
        svc._stop.set()  # stop() lands after send()'s own check
        with mock.patch.object(svc, "_conveyor_control") as control:
            self.assertEqual(svc._send_text(Command("send_text", text="duraklat")), Refusal("stopped"))
        control.assert_not_called()

    def test_neg_raising_route_is_chat(self):
        svc, _ = self.voice()
        with mock.patch.object(ls.router_tr, "route", side_effect=RuntimeError("x")):
            self.assertRegex(svc.send(text("durum")).entry_id, r"^in:pc:")

    def test_neg_untitled_topic_is_no_match(self):
        svc, _ = self.voice()
        self.say(svc, "yeni konu")
        listed = SimpleNamespace(topics={"topics": [{"id": "t1", "title": None}]}, jobs=None)
        with mock.patch.object(svc, "_view", listed):
            self.assertIsNone(svc._voice(Command("send_text", text="alfa konu"), LOCAL_DEVICE))

    def test_neg_unusable_device_is_the_local_window(self):
        for device in (None, "", 7):
            svc, jobs = self.voice(("j1", "A", "running", True))
            svc._voice(Command("send_text", text="iptal"), device)
            self.assertEqual(svc._voice_pending, {LOCAL_DEVICE: ("cancel", "j1")}, repr(device))
            self.assertEqual(jobs.stops, [])

    def test_voice_replies_are_capped(self):
        svc, _ = self.voice()
        for _ in range(ls._VOICE_ROWS + 2):
            self.say(svc, "durum")
        shown = [r.entry_id for r in svc.view().rows if str(r.entry_id).startswith("voice:")]
        self.assertEqual(shown, [f"voice:{n}" for n in range(3, ls._VOICE_ROWS + 3)])

    def test_evet_durdur_without_pending_reaches_inbox(self):
        for device in (LOCAL_DEVICE, VOICE_REMOTE):
            svc, jobs = self.voice(("j1", "A", "running", True))
            self.chat(svc, "evet durdur", device=device)
            self.chat(svc, "Evet devam.", device=device)
            self.assertEqual((jobs.stops, self.asks(svc, device), svc._voice_rows), ([], [], []))

    def test_command_word_after_new_topic_does_not_pause_conveyor(self):
        svc, jobs = self.voice(("j1", "A", "running", True))
        for words in ("duraklat", "iptal", "durum", "yeni konu"):
            self.assertEqual(self.say(svc, "yeni konu"), vc.ASK_TOPIC.text)
            self.chat(svc, words)  # a title no topic has
            self.assertEqual((self.asks(svc), jobs.stops, svc._voice_pending), ([], [], {}), words)
        self.assertEqual(self.say(svc, "duraklat"), ls._VOICE_PAUSED)  # the next message is a command again

    def test_older_send_cannot_install_pending_after_newer_message(self):
        svc, jobs = self.voice(("j1", "A", "running", True))
        entered, gate, route, errors = threading.Event(), threading.Event(), ls.router_tr.route, []
        self.addCleanup(gate.set)  # voice() made the service above: opens before its stop()

        def slow(words):
            if words == "iptal":
                entered.set()
                gate.wait(30)
            return route(words)

        def send(words):
            try:
                svc.send(text(words))
            except Exception as error:  # noqa: BLE001 - a thread's failure must fail the test
                errors.append(error)
        older, newer = (threading.Thread(target=send, args=(w,)) for w in ("iptal", "merhaba"))
        with mock.patch.object(ls.router_tr, "route", side_effect=slow):
            older.start()
            self.assertTrue(entered.wait(10))
            newer.start()
            newer.join(0.3)  # without the voice lock the newer message overtakes the older one here
            gate.set()
            older.join(30)
            newer.join(30)
        self.assertEqual((errors, older.is_alive(), newer.is_alive()), ([], False, False))
        self.assertEqual(svc._voice_pending, {})
        self.chat(svc, "evet durdur")
        self.assertEqual(jobs.stops, [])

    @mock.patch.object(ls, "IDLE_SECONDS", 3600.0)  # no idle step rebuilds the view behind the test
    def test_job_changed_before_confirm_stops_nothing(self):
        for after, said in (((), ls._VOICE_GONE), ((("j1", "A", "done", True),), ls._VOICE_GONE),
                            ((("j1", "A", "unknown_outcome", False),), ls._VOICE_GONE),
                            ((("j1", "A", "unknown_outcome", True),), ls._VOICE_FAILED),  # jobs_view refuses the view
                            ((("j1", "A", "running", False),), ls._VOICE_GONE),
                            ((("j2", "A", "running", True),), ls._VOICE_GONE)):
            svc, jobs = self.voice(("j1", "A", "running", True))
            self.assertEqual(self.say(svc, "iptal"), ls._VOICE_ASK_STOP)
            jobs.rows = list(after)  # the last built view still shows j1 running
            self.assertEqual(self.say(svc, "evet durdur"), said, after)
            self.assertEqual(jobs.stops, [])

    @mock.patch.object(ls, "IDLE_SECONDS", 3600.0)
    def test_job_that_has_just_begun_is_counted(self):
        for words, line in (("durum", "2 iş sürüyor."), ("iptal", vc.ASK_CANCEL.text)):
            svc, jobs = self.voice(("j1", "A", "running", True))
            jobs.rows.append(("j2", "B", "running", True))  # begun after the last built view
            self.assertEqual(self.say(svc, words), line)
            self.chat(svc, "evet durdur")  # two targets: it asked which one, nothing is pending
            self.assertEqual(jobs.stops, [])

    def test_confirm_stops_the_job_it_has_just_read_when_the_view_lost_it(self):
        svc, jobs = self.voice(("j1", "A", "running", True))
        self.assertEqual(self.say(svc, "iptal"), ls._VOICE_ASK_STOP)
        with mock.patch.object(jobs, "jobs", side_effect=RuntimeError("x")):  # a rebuild while unreadable
            self.assertIsInstance(svc.send({"name": "resize", "size": "large"}), Command)
        self.say(svc, "evet durdur")
        self.assertEqual(jobs.stops, ["j1"])

    def test_neg_malformed_pane_row_is_skipped(self):
        svc, jobs = self.voice()
        good = {"id": "j1", "title": None, "state": ls._RUNNING_LABEL, "stoppable": True}
        for bad in ({"id": "j2"}, None, 7, {**good, "state": []}):
            with mock.patch.object(svc, "_voice_jobs", return_value={"skipped": 0, "running": [bad, good], "done": []}):
                self.assertEqual(self.say(svc, "durum"), "en az 1 iş sürüyor.", bad)
                self.assertEqual(self.say(svc, "iptal"), vc.ASK_CANCEL.text, bad)  # a target it cannot read: ask
            with mock.patch.object(svc, "_voice_jobs", return_value={"skipped": 0, "running": [good]}):
                self.assertEqual(self.say(svc, "iptal"), ls._VOICE_ASK_STOP)
            with mock.patch.object(svc, "_voice_jobs", return_value={"running": [bad]}):
                self.assertEqual(self.say(svc, "evet durdur"), ls._VOICE_GONE, bad)
        self.assertEqual(jobs.stops, [])

    def cut_pane(self, svc, jobs, status):
        """Jobs the pane left out: "durum" says at least, "iptal" asks and leaves nothing to confirm."""
        self.assertEqual(svc._voice_jobs()["skipped"], 1)
        self.assertEqual(self.say(svc, "durum"), status)
        self.assertEqual(self.say(svc, "iptal"), vc.ASK_CANCEL.text)
        self.chat(svc, "evet durdur")
        self.assertEqual(jobs.stops, [])

    def test_neg_201_running_jobs_are_never_a_total_of_200(self):
        svc, jobs = self.voice(*((f"j{n}", "A", "running", n == 0) for n in range(201)))  # one Durdur in the pane
        self.cut_pane(svc, jobs, "en az 200 iş sürüyor.")
        del jobs.rows[200]
        self.assertEqual(self.say(svc, "durum"), "200 iş sürüyor.")
        self.assertEqual(self.say(svc, "iptal"), ls._VOICE_ASK_STOP)

    def test_neg_25_finished_jobs_are_never_a_total(self):
        done = [(f"d{n}", "B", "done", True) for n in range(25)]  # the pane shows 20 of them
        svc, jobs = self.voice(*done)
        self.assertEqual(self.say(svc, "durum"), "Süren iş yok.")
        self.assertEqual(self.say(svc, "iptal"), vc.ASK_CANCEL.text)
        jobs.rows.append(("j1", "A", "running", True))
        self.assertEqual(self.say(svc, "durum"), "1 iş sürüyor.")
        self.assertEqual(self.say(svc, "iptal"), ls._VOICE_ASK_STOP)
        self.assertEqual(self.say(svc, "evet durdur"), ls._VOICE_STOPPED)
        self.assertEqual(jobs.stops, ["j1"])

    def test_neg_a_malformed_job_beside_one_running_job_is_not_the_only_one(self):
        svc, jobs = self.voice(("j1", "A", "running", True))
        with mock.patch.object(ls, "build_view", with_bad_row):
            self.cut_pane(svc, jobs, "en az 1 iş sürüyor.")

    def test_neg_a_pane_without_its_skipped_count_is_not_surely_full(self):
        svc, _ = self.voice()
        row = {"id": "j1", "title": "A", "state": ls._RUNNING_LABEL, "stoppable": True}
        with mock.patch.object(svc, "_voice_jobs", return_value={"running": [row], "done": []}):
            self.assertEqual(self.say(svc, "durum"), "en az 1 iş sürüyor.")
            self.assertEqual(self.say(svc, "iptal"), vc.ASK_CANCEL.text)

    def topics(self, *titles):
        """A service that lists these titles and has asked for the topic's name; opened() -> the ids opened so far."""
        listed = [{"id": f"t{n}", "title": title, "current": False} for n, title in enumerate(titles)]
        svc, _ = self.voice(feed=FakeFeed({"board": VOICE_BOARD, "remaining": None,
                                           "topics": pane_values.topics({"group": "g", "topics": listed})}))
        self.assertTrue(until(lambda: len((svc.view().topics or {}).get("topics", [])) == len(titles)))
        ids = []
        patcher = mock.patch.object(svc, "_topic_open", lambda command: ids.append(command.topic_id))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(self.say(svc, "yeni konu"), vc.ASK_TOPIC.text)
        return svc, ids

    def test_a_topic_is_found_by_its_name_with_marks_case_and_spaces(self):
        for title, words in (("Proje?", "Proje?"), ("Proje?", "proje"), ("Proje", "PROJE ?!"), ("Yeni  ev.", "yeni ev"),
                             (".NET", ".net"), ("...", "..."), ("Proje?", " Proje? ")):
            svc, ids = self.topics("Başka", title)
            self.assertEqual(self.say(svc, words), ls._VOICE_TOPIC, (title, words))
            self.assertEqual(ids, ["t1"], (title, words))

    def test_neg_a_mark_in_front_of_a_title_is_part_of_its_name(self):
        svc, ids = self.topics(".NET")
        self.chat(svc, "net")
        self.assertEqual(ids, [])

    def test_neg_topics_equal_but_for_a_mark_open_by_exact_spelling_only(self):
        for words, opened in (("Proje?", "t0"), ("Proje", "t1"), (" Proje? ", "t0")):
            svc, ids = self.topics("Proje?", "Proje")
            for vague in ("proje", "Proje!", "PROJE"):
                self.assertEqual(self.say(svc, vague), vc.ASK_TOPIC.text, vague)
                self.assertEqual(ids, [], vague)
            self.assertEqual(self.say(svc, words), ls._VOICE_TOPIC, words)  # the question was still open
            self.assertEqual(ids, [opened], words)

    def test_neg_twin_titles_and_bare_marks_open_nothing(self):
        for titles, words in ((("Proje", "Proje"), "Proje"), (("...",), "?")):
            svc, ids = self.topics(*titles)
            self.assertEqual(self.say(svc, words), vc.ASK_TOPIC.text, words)
            self.assertEqual(ids, [], words)

    def test_neg_unreadable_jobs_are_never_none(self):
        svc, jobs = self.voice(("j1", "A", "running", True))
        with mock.patch.object(jobs, "jobs", side_effect=RuntimeError("x")):
            self.chat(svc, "durum")  # never "no jobs"
            self.assertEqual(self.say(svc, "iptal"), vc.ASK_CANCEL.text)
            self.assertEqual(self.say(svc, "duraklat"), ls._VOICE_PAUSED)
        self.assertEqual(self.say(svc, "iptal"), ls._VOICE_ASK_STOP)
        with mock.patch.object(jobs, "jobs", side_effect=RuntimeError("x")):
            for _ in range(2):  # nothing is known about the job: not "gone", and the question stays open
                self.assertEqual(self.say(svc, "evet durdur"), ls._VOICE_FAILED)
        self.assertEqual(jobs.stops, [])
        self.assertEqual(self.say(svc, "evet durdur"), ls._VOICE_STOPPED)  # readable again: the kept question
        self.chat(svc, "evet durdur")
        self.assertEqual(jobs.stops, ["j1"])
        self.assertEqual(self.say(self.service(Brain()), "durum"), "Süren iş yok.")  # no job source at all

    def test_voice_rows_keep_time_order(self):
        svc, _ = self.voice()
        self.say(svc, "durum")  # before any turn
        for n, words in enumerate(("ilk", "ikinci"), 1):
            self.chat(svc, words)
            self.assertTrue(until(lambda: len(svc.view().rows) == 4 * n - 1))
            self.say(svc, "durum")
            self.say(svc, "duraklat")
        self.assertEqual([str(r.entry_id).split(":")[0] + (r.entry_id[6:] if r.entry_id.startswith("voice:") else "")
                          for r in svc.view().rows],
                         ["voice1", "in", "reply", "voice2", "voice3", "in", "reply", "voice4", "voice5"])

    def test_voice_rows_said_before_the_log_is_read_follow_the_old_turns(self):
        class LateLog(KeyedFile):
            down = True

            def read(self):
                if self.down:
                    raise OSError("not yet")
                return super().read()

        path, clock = self.tmp() / "log.jsonl", Tick()
        old = self.service(log=KeyedFile(path), clock=clock)
        for n, words in enumerate(("eski bir", "eski iki"), 1):
            self.assertIsInstance(old.send(text(words)), Command)
            self.assertTrue(until(lambda: len(self.texts(old)) == 2 * n))
        old.stop()
        log = LateLog(path)
        svc, _ = self.voice(log=log, clock=clock)
        self.assertTrue(until(lambda: svc.counters()["steps"] >= 1))  # a first step that could not read the log
        self.assertEqual(self.texts(svc), [])
        self.say(svc, "durum")
        self.say(svc, "iptal")
        log.down = False
        svc._wake.set()
        self.assertTrue(until(lambda: len(self.texts(svc)) == 6))
        self.chat(svc, "yeni")
        self.assertTrue(until(lambda: len(self.texts(svc)) == 8))
        self.assertEqual(self.texts(svc), ["eski bir", "ok:eski bir", "eski iki", "ok:eski iki",
                                           "Süren iş yok.", vc.ASK_CANCEL.text, "yeni", "ok:yeni"])

    def test_command_ends_a_reading_under_the_send_lock(self):
        svc, _ = self.voice()
        held = []
        with mock.patch.object(svc, "_barge", lambda: held.append(svc._send_lock.locked())):
            self.say(svc, "durum")
        self.assertEqual(held, [True])

    @mock.patch.object(ls, "IDLE_SECONDS", 3600.0)
    def test_voice_row_keeps_its_place_in_older_pages(self):
        svc, _ = self.voice()
        self.assertTrue(until(lambda: svc.counters()["steps"] >= 1))
        turns = [{"id": f"t{i}", "kind": "text", "state": "reply", "text": f"soru {i}", "reply": f"cevap {i}"}
                 for i in range(270)]
        svc._publish({"turns": turns[:120]})
        self.say(svc, "durum")
        svc._publish({"turns": turns})
        self.assertIsInstance(svc.send({"name": "resize", "size": "large"}), Command)
        for page in range(3):  # 541 entries: the pages end at 441, 341 and 241 (the voice row itself)
            shown = [r.text for r in svc.view(VOICE_REMOTE).rows]
            if page == 2:
                self.assertEqual(shown[(at := shown.index("Süren iş yok.")) - 1:at + 2],
                                 ["cevap 119", "Süren iş yok.", "soru 120"])
            self.assertIsInstance(svc.send({"name": "show_older"}, VOICE_REMOTE), Command)
        self.assertEqual(svc.view(VOICE_REMOTE).rows[-1].text, "cevap 119")
        for _ in range(ls._VOICE_ROWS):  # the held row must outlive the capped voice rows
            self.say(svc, "durum")
        self.assertEqual(svc.view(VOICE_REMOTE).rows[-1].text, "cevap 119")

    def test_voice_row_over_a_full_window_leaves_the_oldest_row_reachable(self):
        svc, _ = self.voice()
        self.assertTrue(until(lambda: svc.counters()["steps"] >= 1))
        self.assertIsInstance(svc.send({"name": "resize", "size": "large"}), Command)
        svc._publish({"turns": [{"id": f"t{i}", "kind": "text", "state": "reply", "text": f"soru {i}",
                                 "reply": f"cevap {i}"} for i in range(ls.WINDOW_ROWS["large"] // 2)]})
        self.say(svc, "durum")  # one row more than the window holds
        self.assertEqual(svc.view(VOICE_REMOTE).rows[0].text, "cevap 0")
        self.assertIsInstance(svc.send({"name": "show_older"}, VOICE_REMOTE), Command)
        self.assertEqual(svc.view(VOICE_REMOTE).rows[0].text, "soru 0")

    def test_neg_day_question_fault_is_a_fixed_line_not_a_turn(self):
        def fault(_wall):
            raise RuntimeError("gizli")
        for source in (fault, 7, "abc", lambda: "no argument"):  # raising, not callable, wrong arity
            with self.subTest(source=repr(source)[:80]):
                svc, _ = self.voice(day_text=source)
                self.assertEqual(self.say(svc, "Bugün ne yaptın?"), ls._VOICE_FAILED)
                self.assertEqual(self.brain.asked, [])

    def test_neg_day_question_with_a_broken_clock_is_a_fixed_line(self):
        def fault():
            raise OSError("clock")
        for clock in (fault, None):
            with self.subTest(clock=repr(clock)[:80]):
                svc, _ = self.voice(day_text=lambda _wall: "Bugün 1 iş: 1 bitti")
                svc._wall = clock
                self.assertEqual(self.say(svc, "bugün ne yaptın"), ls._VOICE_FAILED)
                self.assertEqual(self.brain.asked, [])

    def test_neg_day_text_of_another_type_or_blank_is_never_shown(self):
        class Text(str):
            pass
        for got in (None, True, 5, b"x", ["x"], Text("x"), "", " \n\t"):
            with self.subTest(got=repr(got)):
                svc, _ = self.voice(day_text=lambda _wall, got=got: got)
                self.assertEqual(self.say(svc, "bugün ne yaptın"), ls._VOICE_FAILED)
                self.assertEqual(self.brain.asked, [])

    def test_neg_day_question_without_a_source_stays_chat(self):
        svc, _ = self.voice()
        self.chat(svc, "bugün ne yaptın")

    def test_neg_warm_words_without_a_brain_port_stay_chat(self):
        svc, _ = self.voice()  # E1WIRE2: no warm state, so no answer may claim a kept session
        self.chat(svc, "sıcak tut")
        self.chat(svc, "sıcak tutma")

    def test_neg_other_words_never_ask_for_the_day_text(self):
        asked = []
        svc, _ = self.voice(day_text=lambda wall: asked.append(wall) or "x")
        for words in ("dün ne yaptın", "bugün ne yaptın anlat bakalım", "bugün ne yapacaksın"):
            self.chat(svc, words)
        self.say(svc, "durum")
        self.assertEqual(asked, [])

    def test_day_question_is_asked_at_the_services_wall_time_each_time(self):
        asked = []
        svc, _ = self.voice(day_text=lambda wall: asked.append(wall) or f"Bugün {len(asked)} iş\n• rapor — bitti")
        self.assertEqual(self.say(svc, "Bugün ne yaptın?"), "Bugün 1 iş\n• rapor — bitti")
        self.assertEqual(self.say(svc, "günün özeti", device=VOICE_REMOTE), "Bugün 2 iş\n• rapor — bitti")
        self.assertEqual((asked, self.brain.asked), ([VOICE_NOW, VOICE_NOW], []))


class WorkJobs(VoiceJobs):
    """AC3WIRE1: the same stand-in source whose rows are work runs."""

    def jobs(self):
        return [dataclasses.replace(job, kind="work_run") for job in super().jobs()]


class Runs:
    """Stand-in for the host's WorkRuns: records correct(), each answer once (None after the last)."""

    def __init__(self, *answers, detail=(), gate=None):
        self.answers, self.rows, self.gate = list(answers), list(detail), gate
        self.calls, self.threads, self.reads = [], set(), 0

    def correct(self, job_id, ident, words):
        self.threads.add(threading.current_thread().name)
        self.calls.append((job_id, ident, words))
        if self.gate is not None:
            self.gate.wait(30)
        got = self.answers.pop(0) if self.answers else None
        if isinstance(got, Exception):
            raise got
        return got

    def detail(self):
        self.threads.add(threading.current_thread().name)
        self.reads += 1
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows


def detail_row(job="j1", **more):
    return {"id": job, "step": "yaz", "next": "dene", "blocked": "", "done": 1, "total": 3, "preview": "ilk satır",
            "at": "2026-12-22T10:00:00+00:00", "openable": False, **more}


ONE = ("j1", "Rapor", "running", True)
TWO = (ONE, ("j2", "Tablo", "running", True))


class CorrectionTests(Case):
    """AC3WIRE1: a typed correction goes to the one running work run, on the thread made for it."""

    say = VoiceCmdTests.say

    def setUp(self):
        self.enterContext(mock.patch.object(ls, "DETAIL_SECONDS", 0.01))

    def wired(self, runs, *rows, brain=None, **kw):
        self.brain, jobs = brain or Brain(), WorkJobs(*rows)
        return self.service(self.brain, jobs=jobs, runs=runs, **kw), jobs

    def shown(self, svc, words):
        self.assertTrue(until(lambda: words in self.texts(svc)), words)

    def calls(self, runs):
        return [(job, words) for job, _ident, words in runs.calls]

    def test_other_text_and_an_idle_service_stay_a_normal_turn(self):
        runs = Runs()
        svc, jobs = self.wired(runs, ONE)
        for words in ("merhaba", "bunu düzelt: başlık", "düzelt başlık", "düzelt\u200b: başlık"):
            self.assertRegex(svc.send(text(words)).entry_id, r"^in:pc:", words)
            self.assertTrue(until(lambda: self.brain.asked and self.brain.asked[-1] == words), words)
        jobs.rows[:] = [("j1", "Rapor", "done", True)]
        self.assertRegex(svc.send(text("düzelt: başlık")).entry_id, r"^in:pc:")  # nothing runs: words for the brain
        self.assertEqual(runs.calls, [])

    def test_a_correction_the_screen_refuses_never_reaches_the_run(self):
        for screen in (lambda _t: False, lambda _t: 1, mock.Mock(side_effect=RuntimeError("x"))):
            brain, runs = Brain(), Runs()
            brain.screen = screen
            svc, _jobs = self.wired(runs, ONE, brain=brain)
            self.assertEqual(self.say(svc, "düzelt: gizli"), ls.DORA_NOTE)
            svc.stop()
            self.assertEqual((runs.calls, brain.asked), ([], []))

    def test_a_correction_the_inbox_would_refuse_is_refused_at_once(self):
        runs = Runs()
        svc, _jobs = self.wired(runs, ONE)
        for words in ("düzelt:", "düzelt:   ", "çalışan işe: " + "ş" * 2049):
            self.assertEqual(svc.send(text(words)), Refusal("bad correction"), words[:40])
        self.assertEqual((runs.calls, self.brain.asked), ([], []))

    def test_unreadable_jobs_are_said_and_nothing_is_guessed(self):
        runs = Runs()
        svc, jobs = self.wired(runs, ONE)
        for broken in (mock.Mock(side_effect=RuntimeError("x")), lambda: None, lambda: [object()]):
            with mock.patch.object(jobs, "jobs", broken):
                self.assertEqual(self.say(svc, "düzelt: başlık"), ls._VOICE_FAILED)
        self.assertEqual((runs.calls, self.brain.asked), ([], []))

    def test_a_full_queue_is_busy_and_send_never_waits_for_the_run(self):
        gate = threading.Event()
        runs = Runs(gate=gate)
        self.brain = Brain()
        svc = self.service(self.brain, jobs=WorkJobs(ONE), runs=runs)
        self.unblock(gate)
        self.assertEqual(self.say(svc, "düzelt: 0"), ls._FIX_SENDING)
        self.assertTrue(until(lambda: runs.calls))  # correct() is blocked from here on
        for n in range(ls.CORRECTIONS_DEPTH):
            self.assertIsInstance(svc.send(text(f"düzelt: {n + 1}")), Command)
        self.assertEqual(svc.send(text("düzelt: fazla")), Refusal("busy"))
        gate.set()
        self.assertTrue(until(lambda: len(runs.calls) == ls.CORRECTIONS_DEPTH + 1))
        self.assertEqual(self.calls(runs), [("j1", str(n)) for n in range(ls.CORRECTIONS_DEPTH + 1)])
        self.assertEqual(runs.threads, {"face-work-runs"})

    def test_only_a_named_job_answers_the_question(self):
        runs = Runs()
        svc, jobs = self.wired(runs, *TWO)
        ask = ls._FIX_ASK.format("Rapor, Tablo")
        self.assertEqual(self.say(svc, "düzelt: başlık"), ask)
        for answer in (ask, ask, ls._FIX_NO_MATCH):  # VOICEUSE1: asked again twice, then dropped aloud
            self.assertEqual(self.say(svc, "ikisi de"), answer)
        self.assertRegex(svc.send(text("Tablo")).entry_id, r"^in:pc:")
        self.assertEqual((runs.calls, svc._voice_pending), ([], {}))
        self.assertEqual(self.say(svc, "düzelt: başlık"), ask)
        self.assertEqual(self.say(svc, "ikisi de"), ask)
        self.assertEqual(self.say(svc, "Tablo"), ls._FIX_SENDING)  # with the words said before the wrong answer
        self.assertTrue(until(lambda: runs.calls))
        jobs.rows[1] = ("j2", "Rapor", "running", True)
        ask = ls._FIX_ASK.format("Rapor (ilki), Rapor (ikincisi)")
        self.assertEqual(self.say(svc, "düzelt: başlık"), ask)
        self.assertEqual(self.say(svc, "Rapor"), ask)  # two jobs of that name: none is picked
        svc.stop()
        self.assertEqual(self.calls(runs), [("j2", "başlık")])

    def test_an_open_outcome_is_tried_once_more_with_the_same_id(self):
        io, short = SimpleNamespace(reason="io"), SimpleNamespace(reason="short write")
        for answers, row, tries in (((io,), ls._FIX_STORED, 2), ((io,) * 3, ls._FIX_UNSURE, 2), ((short,), ls._FIX_STORED, 2),
                                    ((short,) * 3, ls._FIX_UNSURE, 2)):
            runs = Runs(*answers)
            svc, _jobs = self.wired(runs, ONE)
            self.assertIsInstance(svc.send(text("düzelt: başlık")), Command)
            self.shown(svc, row)
            svc.stop()
            self.assertEqual((len(runs.calls), len(set(runs.calls))), (tries, 1))
            self.assertRegex(runs.calls[0][1], r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")

    def test_each_answer_of_the_run_has_its_own_row(self):
        gone, unsure = ls._FIX_GONE, ls._FIX_UNSURE
        for answer, row in ((None, ls._FIX_STORED), *((SimpleNamespace(reason=r), gone) for r in
                            ("closed", "not_owned", "not_running")), (SimpleNamespace(reason="full"), unsure),
                            (SimpleNamespace(reason="too many"), ls._FIX_FULL), (SimpleNamespace(reason="too large"), ls._FIX_FULL),
                            (RuntimeError("x"), unsure), (object(), unsure), (True, unsure)):
            runs = Runs(answer)
            svc, _jobs = self.wired(runs, ONE)
            self.assertIsInstance(svc.send(text("düzelt: başlık")), Command)
            self.shown(svc, row)
            svc.stop()
            self.assertEqual(len(runs.calls), 1, str(answer)[:40])

    def test_an_unreadable_detail_leaves_no_old_preview(self):
        for broken in (RuntimeError("x"), SimpleNamespace(reason="no_redactor"), (detail_row(),), None):
            runs = Runs(detail=[detail_row()])
            svc, _jobs = self.wired(runs, ONE)
            self.assertTrue(until(lambda: svc.view().job_detail == (detail_row(),)))
            runs.rows = broken
            self.assertTrue(until(lambda: svc.view().job_detail == ()), str(broken)[:40])
            svc.stop()

    def test_an_unchanged_detail_draws_nothing_new(self):
        runs = Runs(detail=[detail_row()])
        svc, _jobs = self.wired(runs, ONE)
        self.assertTrue(until(lambda: svc.view().job_detail))
        with mock.patch.object(svc, "_draw") as draw:
            seen = runs.reads
            self.assertTrue(until(lambda: runs.reads >= seen + 5))
            draw.assert_not_called()

    def test_without_a_usable_run_source_a_correction_is_plain_text(self):
        class Hostile:
            def __getattr__(self, name):
                raise RuntimeError(name)
        for runs in (None, Hostile(), object(), SimpleNamespace(detail=list), SimpleNamespace(correct=print)):
            svc, _jobs = self.wired(runs, ONE)
            self.assertRegex(svc.send(text("düzelt: başlık")).entry_id, r"^in:pc:")
            self.assertEqual(svc.view().job_detail, ())
            svc.stop()

    def test_stop_wakes_an_idle_thread_and_tells_of_a_blocked_one(self):
        gate = threading.Event()
        runs = Runs(gate=gate)
        with mock.patch.object(ls, "DETAIL_SECONDS", 600):
            idle, _jobs = self.wired(Runs(), ONE)
            self.assertTrue(until(lambda: idle._runs.reads))
            self.assertEqual(idle.stop(timeout=30), "stopped")
        self.brain = Brain()
        svc = self.service(self.brain, jobs=WorkJobs(ONE), runs=runs)
        self.unblock(gate)
        self.assertIsInstance(svc.send(text("düzelt: başlık")), Command)
        self.assertTrue(until(lambda: runs.calls))
        self.assertEqual(svc.stop(timeout=0.1), "still_running")
        gate.set()
        self.assertEqual(svc.stop(timeout=30), "stopped")

    def test_stop_with_a_full_queue_ends_and_hands_nothing_more_over(self):
        gate = threading.Event()
        runs = Runs(gate=gate)
        self.brain = Brain()
        svc = self.service(self.brain, jobs=WorkJobs(ONE), runs=runs)
        self.unblock(gate)
        self.assertIsInstance(svc.send(text("düzelt: 0")), Command)
        self.assertTrue(until(lambda: runs.calls))  # correct() is blocked from here on
        for n in range(ls.CORRECTIONS_DEPTH):
            self.assertIsInstance(svc.send(text(f"düzelt: {n + 1}")), Command)
        self.assertEqual(svc.stop(timeout=0.1), "still_running")
        gate.set()
        self.assertEqual(svc.stop(timeout=30), "stopped")
        self.assertEqual(self.calls(runs), [("j1", "0")])

    def test_an_open_question_of_another_kind_is_not_read_as_a_correction(self):
        runs = Runs()
        svc, _jobs = self.wired(runs, ONE)
        for ask, row in (("iptal", ls._VOICE_ASK_STOP), ("yeni konu", vc.ASK_TOPIC.text)):
            self.assertEqual(self.say(svc, ask), row)
            self.assertIsInstance(svc.send(text("Rapor")), Command, ask)
        self.assertEqual(runs.calls, [])

    def test_ck10_two_devices_at_once_each_store_their_correction_once(self):
        runs, start = Runs(), threading.Barrier(2)
        svc, _jobs = self.wired(runs, ONE)
        got = []

        def send(device, name):
            start.wait(30)
            got.extend(svc.send(text(f"düzelt: {name}{n}"), device=device) for n in range(4))
        threads = [threading.Thread(target=send, args=pair) for pair in ((LOCAL_DEVICE, "a"), (VOICE_REMOTE, "b"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertTrue(all(type(item) is Command for item in got) and len(got) == 8)
        self.assertTrue(until(lambda: len(runs.calls) == 8))
        self.assertEqual(sorted(words for _job, words in self.calls(runs)), [f"{d}{n}" for d in "ab" for n in range(4)])
        self.assertEqual(len({ident for _job, ident, _words in runs.calls}), 8)


LOCAL_NOW = 1_798_013_159.0  # 23 Dec 2026, 11:05 at +180 minutes
SAAT = "Saat 11:05."


class LocalTurnTests(Case):
    """E1LOCALWIRE1: every reason the service has not to answer a time or date question itself."""

    ENTRY = "in:pc:b-1"

    def local(self, words="saat kaç", *, lines=(), kind="text", stored=True, source="typed", before=None, **parts):
        state = {"_no_local": set(), "_voice_pending": {}, "_view": SimpleNamespace(open_cards=frozenset()),
                 "_attach": None, "_wall": lambda: LOCAL_NOW, "_tz": lambda _now: 180, "_turn_topics": lambda: None,
                 **parts}
        own = self.line(self.ENTRY, words, 9, kind)
        lines = None if lines is None else {line.key: line for line in (*lines, own)}
        return ls._Thinking._local(SimpleNamespace(_s=SimpleNamespace(**state)), words, self.ENTRY,
                                   own if stored else None, lines, (self.ENTRY, source), before)

    @staticmethod
    def line(key, words, at=1, kind=None):
        return LogLine(key=key, kind=kind or ("reply" if key.startswith("reply:") else "text"), text=words, time=at)

    def pair(self, n, reply, kind="reply", ask="soru"):
        return self.line(f"in:pc:q-{n}", ask, 2 * n), self.line(f"reply:q-{n}", reply, 2 * n + 1, kind)

    def test_each_doubt_alone_leaves_the_turn_to_the_brain(self):
        def boom(*_a):
            raise OSError("no")
        files = lambda value: SimpleNamespace(for_entry=lambda _entry: value)  # noqa: E731
        self.assertEqual(SAAT, self.local())
        self.assertEqual(SAAT, self.local(_attach=files(()), _no_local={"b-2"}))
        self.assertEqual("Bugün 23 Aralık 2026, Çarşamba.", self.local("bugün ayın kaçı", source="phone"))
        doubts = {
            "a brain without the history": {"lines": None}, "no stored line": {"stored": False},
            "a retry": {"kind": "retry"}, "a turn taken up after a restart": {"source": "recovered"},
            "a turn that runs": {"before": ("in:pc:b-0", "typed")}, "a marked turn": {"_no_local": {"b-1"}},
            "a voice question": {"_voice_pending": {"dev": object()}},
            "an open card": {"_view": SimpleNamespace(open_cards=frozenset({"card-1"}))},
            "unreadable attachments": {"_attach": SimpleNamespace(for_entry=boom)},
            "an attachment": {"_attach": files((object(),))}, "attachments of a wrong type": {"_attach": files(None)},
            "no clock": {"_wall": None}, "a failing clock": {"_wall": boom}, "a clock with no number": {
                "_wall": lambda: "11:05"}, "no offset": {"_tz": None}, "a failing offset": {"_tz": boom},
            "an odd offset": {"_tz": lambda _now: 180.0}, "failing topics": {"_turn_topics": boom},
            "an unknown topic": {"_turn_topics": lambda: lambda _key: None}}
        for name, change in doubts.items():
            with self.subTest(name):
                self.assertIsNone(self.local(**change))

    def test_offset_is_read_for_the_same_moment(self):
        seen = []
        self.assertEqual(SAAT, self.local(_tz=lambda now: seen.append(now) or 180))
        self.assertEqual([LOCAL_NOW], seen)

    def test_only_an_open_question_in_the_last_line_waits(self):
        for reply, waits in {"Hangisi?": True, "Tamam.\nHangisi? \n": True, "Hangisi? 🙂": True, "“Olur mu?”": True,
                             "Neden mi? Çünkü.\nBu kadar.": False, "Tamam.": False, "": False}.items():
            with self.subTest(reply):
                self.assertEqual(None if waits else SAAT, self.local(lines=self.pair(1, reply)))

    def test_the_newest_reply_decides(self):
        self.assertEqual(SAAT, self.local(lines=self.pair(1, "Hangisi?") + self.pair(2, "Tamam.")))
        self.assertIsNone(self.local(lines=self.pair(2, "Hangisi?") + self.pair(1, "Tamam.")))

    def test_a_brain_without_earlier_turns_ends_the_check_before_any_store_is_read(self):
        topics = mock.Mock(return_value=None)
        self.assertIsNone(self.local(lines=None, _turn_topics=topics))
        topics.assert_not_called()

    def test_a_failed_turn_or_a_reply_without_its_question_does_not_end_the_wait(self):
        failed = self.pair(2, "Yanıt alınamadı.", kind="system")
        self.assertIsNone(self.local(lines=self.pair(1, "Hangisi?") + failed))
        summary = self.line("reply:daysum-2026-12-23", "Gün özeti", 8)  # the day tick's own line: it has no question
        self.assertIsNone(self.local(lines=(*self.pair(1, "Hangisi?"), summary)))
        self.assertEqual(SAAT, self.local(lines=(*self.pair(1, "Tamam."), summary)))

    def test_only_the_same_conversation_counts(self):
        topics = {self.ENTRY: "a", "in:pc:q-1": "a", "in:pc:q-2": "b"}
        both = {"lines": self.pair(1, "Tamam.") + self.pair(2, "Hangisi?"), "_turn_topics": lambda: topics.get}
        self.assertEqual(SAAT, self.local(**both))  # the question waits in conversation b
        topics[self.ENTRY] = "b"
        self.assertIsNone(self.local(**both))

    def test_a_retried_reply_belongs_to_the_conversation_of_its_question(self):
        topics = {self.ENTRY: "a", "in:pc:q-1": "a", "in:pc:q-2": "b"}
        retry = (self.line("in:pc:q-3", "q-1", 6, "retry"), self.line("reply:q-3", "Hangisi?", 7))
        self.assertIsNone(self.local(lines=self.pair(1, "Tamam.") + retry, _turn_topics=lambda: topics.get))

    def port(self):
        self.calls = []

        def runner(argv, stdin, timeout):
            self.calls.append(stdin)
            return 0, b"beyin", "s-1", False
        return ls._PortBrain(BrainPort(runner, lambda *_: ("brain",), object(), {}, Tick().now, 30.0, 1000))

    def ask(self, svc, words, reply, calls):
        entry = svc.send(text(words)).entry_id
        self.assertTrue(until(lambda: "reply:" + entry[6:] in svc._core.lines), words)
        self.assertEqual((reply, calls), (svc._core.lines["reply:" + entry[6:]].text, len(self.calls)), words)

    def test_the_turn_that_ends_a_voice_question_goes_to_the_brain_and_the_next_does_not(self):
        feed = FakeFeed({"board": VOICE_BOARD, "remaining": None,
                         "topics": pane_values.topics({"group": "g", "topics": []})})
        svc = self.service(self.port(), wall=lambda: LOCAL_NOW, tz=lambda _now: 180, feed=feed, feed_clock=lambda: 0.0,
                           jobs=VoiceJobs(("j1", "A", "running", True)), requests=conv_request.Writer(self.tmp(), token=None))
        self.assertTrue(until(lambda: svc.feed_counters()["changes"] >= 1))
        svc.send(text("iptal"))
        self.assertTrue(svc._voice_pending)
        self.ask(svc, "saat kaç", "beyin", 1)
        self.assertTrue(until(lambda: not svc._no_local, 300))  # the mark goes with its turn
        self.ask(svc, "saat kaç", SAAT, 1)

    def test_attachments_that_could_not_be_bound_go_to_the_brain(self):
        def boom(*_a):
            raise OSError("no")
        for name, bind in {"raises": boom, "refuses": lambda *_a: SimpleNamespace(reason="x"),
                           "none": lambda *_a: None}.items():
            with self.subTest(name):
                files = SimpleNamespace(pending=lambda _d: (), bind=bind, for_entry=lambda _e: ())
                svc = self.service(self.port(), wall=lambda: LOCAL_NOW, tz=lambda _now: 180, attachments=files)
                self.ask(svc, "saat kaç", "beyin", 1)
                self.assertTrue(until(lambda: not svc._no_local, 300))
                files.bind = lambda *_a: ()
                self.ask(svc, "saat kaç", SAAT, 1)

    def test_a_refused_send_leaves_no_mark(self):
        inbox = Inbox()
        files = SimpleNamespace(pending=lambda _d: (), bind=lambda *_a: None, for_entry=lambda _e: ())
        svc = self.service(self.port(), inbox=inbox, wall=lambda: LOCAL_NOW, tz=lambda _now: 180, attachments=files)
        with mock.patch.object(inbox, "put", side_effect=OSError("no")):
            self.assertIsInstance(svc.send(text("saat kaç")), Refusal)
        self.assertEqual(set(), svc._no_local)


class StartFake:
    """AC2WIRE1: a start object stand-in; it records each call and starts nothing."""

    def __init__(self, answer=None, can_start=True):
        self.answer, self.can_start, self.rows, self.calls = answer, can_start, (), []

    def bind(self, say, show_card, changed, row_text):
        self.say, self.show_card, self.changed, self.row_text = say, show_card, changed, row_text

    def _got(self, *call):
        self.calls.append(call)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def start(self, item_id, title):
        return self._got("start", item_id, title)

    def tap(self, card_id, choice):
        return self._got("tap", card_id, choice)

    def waiting(self):
        return self.rows


START_ID = "0123456789abcdef"
START_PANE = {"board": VOICE_BOARD, "topics": pane_values.topics({"group": "g", "topics": []}),
              "remaining": {"v": 1, "title": "Kalanlar", "updated": VOICE_NOW, "ids": [START_ID], "rows": [
                  {"part": "Beyin", "work": "Tarif defteri", "status": "sürüyor", "tone": "normal"}]}}


def start_card(n, state="PENDING", **more):
    return {"kind": "approval_card", "who": "jarvis", "card_id": f"card-{n}", "text": f"Plan {n}", "state": state,
            "secret": False, **more}


class StartOwnedTests(unittest.TestCase):
    def test_a_child_that_cannot_be_owned_is_not_started(self):
        with mock.patch.object(ls.owned_process, "launch_owned", return_value="child") as made:
            for owned, want in ((False, None), (1, None), (None, None), (True, "child")):
                with mock.patch.object(ls.owned_process, "ownership_is_available", return_value=owned):
                    self.assertEqual(ls.start_owned(["x"]), want, owned)
            self.assertEqual(made.call_count, 1)

    def test_a_start_that_raises_is_no_child(self):
        with mock.patch.object(ls.owned_process, "ownership_is_available", return_value=True), \
                mock.patch.object(ls.owned_process, "launch_owned", side_effect=OSError("no")):
            self.assertIsNone(ls.start_owned(["x"]))


class StartCommandTests(Case):
    """AC2WIRE1: Başlat, the plan card and the waiting jobs in the service, over a stand-in start object."""

    voice, say = VoiceCmdTests.voice, VoiceCmdTests.say

    def started(self, *rows, **kw):
        fake = StartFake(**kw)
        svc, _jobs = self.voice(*rows, feed=FakeFeed(START_PANE), starts=fake)
        return svc, fake

    def cards(self, svc):
        return [(r.entry_id, r.text) for r in svc.view().rows if str(r.entry_id).startswith("card:")]

    def refused(self, got, reason):
        self.assertIsInstance(got, Refusal)
        self.assertEqual(got.reason, reason)

    # -- AC7WIRE1: a typed message may answer the open dialog of a row -------------------------------------------

    def answering(self, got):
        """(svc, calls): a start object whose dialog gives got to every message."""
        svc, fake = self.started()
        calls = []
        def answer(text, word, screen):
            calls.append((text, word, screen))
            if isinstance(got, Exception):
                raise got
            return got
        fake.answer = answer
        return svc, calls

    def test_an_answer_of_the_dialog_is_said_and_reaches_no_chat(self):
        for got, text in (("taken", ls._ANSWER_TAKEN), ("wait", ls._ANSWER_WAIT), ("screened", ls.DORA_NOTE)):
            with self.subTest(got=got):
                svc, calls = self.answering(got)
                self.assertEqual(self.say(svc, "evet"), text)
                self.assertEqual((calls[0][0], calls[0][1], len(calls)), ("evet", True, 1))
                self.assertIs(calls[0][2]("merhaba"), svc._screened("merhaba"))

    def test_neg_a_message_that_is_not_for_the_dialog_goes_on(self):
        command = SimpleNamespace(text="Windows")
        for got in (None, "other", True, [], {}, RuntimeError("x")):
            with self.subTest(got=got):
                svc, calls = self.answering(got)
                self.assertIsNone(svc._start_answer(command, ls._voice_key(ls.LOCAL_DEVICE), False))
                self.assertEqual(len(calls), 1)

    def test_neg_a_message_of_another_device_never_answers(self):
        svc, calls = self.answering("taken")
        self.assertIsNone(svc._start_answer(SimpleNamespace(text="evet"), ls._voice_key(VOICE_REMOTE), True))
        self.assertEqual(calls, [])

    def test_neg_a_start_object_without_an_answer_blocks_no_message(self):
        svc, fake = self.started()
        for answer in (None, 3, "taken"):
            fake.answer = answer
            self.assertIsNone(svc._start_answer(SimpleNamespace(text="evet"), ls._voice_key(ls.LOCAL_DEVICE), True))

    def test_neg_a_row_text_the_screen_holds_starts_nothing(self):
        svc, fake = self.started()
        with mock.patch.object(svc, "_screened", return_value=False) as screen:
            self.refused(svc.send({"name": "remaining_start", "item_id": START_ID}), "screened")
        self.assertEqual((fake.calls, screen.call_args.args), ([], ("Tarif defteri",)))

    def test_neg_a_said_row_counts_as_shown_only_when_it_was_drawn(self):
        svc, fake = self.started()
        self.assertIs(fake.say("Soru"), True)
        with mock.patch.object(svc, "_draw", return_value=False):
            self.assertIs(fake.say("Soru"), False)
        svc._stop.set()
        self.assertIs(fake.say("Soru"), False)

    def test_neg_a_row_counts_as_shown_only_with_its_whole_text(self):
        svc, fake = self.started()
        for whole in ("x" * port.MAX_TEXT_CHARS, "a\n\tb", "a\u00a0b", "\U0001f468\u200d\U0001f469 \u2764\ufe0f"):
            with self.subTest(whole=whole[:9]):
                self.assertIs(fake.say(whole), True)
        for cut in ("x" * (port.MAX_TEXT_CHARS + 1), "a\u202eb", "a\u200bb", "a\x00b"):
            with self.subTest(cut=cut[:9]):
                self.assertIs(fake.say(cut), False)

    def test_neg_a_row_that_the_window_does_not_hold_was_not_shown(self):
        svc, fake = self.started()
        with mock.patch.object(svc, "view", return_value=Refusal("bad_device")):
            self.assertIs(fake.say("Soru"), False)
        old = svc.view()
        with mock.patch.object(svc, "view", return_value=old):  # a window held at older rows
            self.assertIs(fake.say("Soru"), False)
        svc.send({"name": "resize", "size": "ring"})
        self.assertIs(fake.say("Soru"), False)
        svc.send({"name": "resize", "size": "small"})
        self.assertIs(fake.say("Soru"), True)

    def test_neg_the_row_text_is_read_again_and_none_when_it_is_gone(self):
        svc, fake = self.started()
        svc._feed.reload_remaining = mock.Mock()
        self.assertEqual(fake.row_text(START_ID), "Tarif defteri")
        svc._feed.reload_remaining.assert_called_once_with()
        self.assertIsNone(fake.row_text("f" * 16))
        with mock.patch.object(svc, "_remaining_redraw", return_value=False):  # an unreadable file: no old text
            self.assertIsNone(fake.row_text(START_ID))
        svc._feed = None
        self.assertIsNone(fake.row_text(START_ID))

    # -- OWNWIN1: the window that the service paired for this PC is this PC ---------------------------------------

    OWN = "b" * 16

    def own_service(self, own=OWN, **kw):
        fake = StartFake(**kw)
        svc, _jobs = self.voice(feed=FakeFeed(START_PANE), starts=fake, own_device=own)
        svc.can_start = fake.can_start  # service_host sets it on the outer service
        return svc, fake

    def test_the_own_window_of_this_pc_sees_the_start_and_the_real_run_and_no_other_does(self):
        svc, fake = self.own_service()
        fake.rows = (("run-1", "Tarif defteri · sırada", VOICE_NOW),)
        fake.offers = lambda: {"run-1": "Soru?"}
        fake.changed()
        for device, mine in ((ls.LOCAL_DEVICE, True), (self.OWN, True), (VOICE_REMOTE, False), (None, False)):
            with self.subTest(device=device):
                vm = svc.view(device)
                self.assertEqual([(j["id"], j.get("go")) for j in vm.jobs["queued"]], [("run-1", "Soru?" if mine else None)])
                self.assertIs(vm.can_start, mine)

    def test_neg_a_service_that_cannot_start_says_so_to_its_own_window(self):
        for can in (False, None, 1, "yes"):
            with self.subTest(can=can):
                svc, _fake = self.own_service(can_start=can)
                self.assertEqual([svc.view(d).can_start for d in (ls.LOCAL_DEVICE, self.OWN)], [False, False])

    def test_the_own_window_answers_the_dialog_and_another_window_chats(self):
        svc, fake = self.own_service()
        calls = []
        fake.answer = lambda *call: calls.append(call[:2]) or "taken"
        self.assertEqual(self.say(svc, "evet", self.OWN), ls._ANSWER_TAKEN)
        self.assertEqual(calls, [("evet", True)])
        VoiceCmdTests.chat(self, svc, "evet", VOICE_REMOTE)
        self.assertEqual(len(calls), 1)

    def test_neg_the_open_dialog_waits_for_this_pc_only(self):
        svc, fake = self.own_service()
        self.assertIs(svc._dialog_open(self.OWN), False)  # no dialog yet
        fake._talk = SimpleNamespace(stage="ask")
        self.assertEqual([svc._dialog_open(key) for key in (ls.LOCAL_DEVICE, self.OWN, VOICE_REMOTE, None)],
                         [True, True, False, False])

    def test_neg_an_odd_own_id_makes_nobody_this_pc(self):
        class Text(str):
            pass
        for odd in (None, "", "x", 7, "B" * 16, "b" * 15, "b" * 17, Text(self.OWN), ["b"], True):
            with self.subTest(odd=repr(odd)):
                svc, _fake = self.own_service(odd)
                self.assertEqual([svc._is_own(d) for d in (ls.LOCAL_DEVICE, odd, self.OWN, None, "")], [True] + [False] * 4)
        svc, _fake = self.own_service()
        self.assertEqual([svc._is_own(d) for d in (self.OWN, Text(self.OWN), None, ["b"])], [True, False, False, False])

    def test_neg_a_question_the_own_window_does_not_show_was_not_asked(self):
        svc, fake = self.own_service()
        self.assertIs(fake.say("Soru"), True)
        whole = svc.view
        for hidden in (ls.LOCAL_DEVICE, self.OWN):
            with self.subTest(hidden=hidden), mock.patch.object(
                    svc, "view", lambda d: None if d == hidden else whole(d)):
                self.assertIs(fake.say("Soru"), False)

    def test_another_device_starts_and_taps_nothing(self):
        svc, fake = self.started()
        self.assertTrue(fake.show_card(start_card(1)))
        for command in ({"name": "remaining_start", "item_id": START_ID},
                        {"name": "card_tap", "card_id": "card-1", "choice": "approve"}):
            for device in (VOICE_REMOTE, "x", 7):
                self.refused(svc.send(command, device=device), "local_only")
        self.assertEqual(fake.calls, [])
        self.assertEqual(svc.view().open_cards, frozenset({"card-1"}))

    def test_start_gives_the_row_title_and_an_unknown_row_is_refused(self):
        svc, fake = self.started()
        self.refused(svc.send({"name": "remaining_start", "item_id": "f" * 16}), "unknown_item")
        self.assertEqual(fake.calls, [])
        self.assertIsInstance(svc.send({"name": "remaining_start", "item_id": START_ID}), Command)
        self.assertEqual(fake.calls, [("start", START_ID, "Tarif defteri")])

    def test_a_row_that_left_the_pane_after_the_check_is_refused(self):
        svc, fake = self.started()
        for pane in (None, {}, {"remaining": None}, {"remaining": {"ids": ["f" * 16], "rows": [{"work": "x"}]}}):
            svc._pane = pane  # the feed changed between validate and the start
            self.refused(svc._start_or_tap(Command(name="remaining_start", item_id=START_ID)), "unknown_item")
        self.assertEqual(fake.calls, [])

    def test_a_refused_or_broken_start_is_a_refusal_with_its_reason(self):
        for answer, reason in ((Refusal("no_brief"), "no_brief"), (RuntimeError("boom"), "not_available"),
                               (object(), "not_available")):
            svc, fake = self.started(answer=answer)
            self.assertTrue(fake.show_card(start_card(1)))
            self.refused(svc.send({"name": "remaining_start", "item_id": START_ID}), reason)
            self.refused(svc.send({"name": "card_tap", "card_id": "card-1", "choice": "approve"}), reason)
            self.assertEqual(len(fake.calls), 2)

    def test_each_refused_start_or_tap_says_its_sentence(self):
        for word, sentence in (*ls._START_TEXTS.items(), ("brand_new", ls._START_TEXTS["not_available"])):
            svc, fake = self.started(answer=Refusal(word))
            self.assertTrue(fake.show_card(start_card(1)))
            for sent in ({"name": "remaining_start", "item_id": START_ID}, {"name": "card_tap", "card_id": "card-1", "choice": "approve"}):
                before = [r.text for r in svc.view().rows].count(sentence)
                self.refused(svc.send(sent), word)
                self.assertEqual([r.text for r in svc.view().rows].count(sentence), before + 1, word)

    def test_stop_of_a_waiting_job_cancels_only_that_one(self):
        for answer, reason in ((None, None), (Refusal("not_waiting"), "unknown_job"), (RuntimeError("x"), "unknown_job")):
            svc, fake = self.started(answer=answer)
            fake.cancel = lambda run_id, fake=fake: fake._got("cancel", run_id)
            fake.rows = tuple((run, "Tarif defteri · sırada", VOICE_NOW) for run in ("run-1", "run-2"))
            fake.changed()
            got = svc.send({"name": "stop_job", "job_id": "run-2"})
            self.assertIsInstance(got, Command) if reason is None else self.refused(got, reason)
            self.assertEqual(fake.calls, [("cancel", "run-2")])

    def test_neg_a_job_that_started_in_the_moment_of_the_stop_is_stopped_once(self):  # JOBFAULTS1 C
        for job_id, reason in (("j1", None), (None, "unknown_job"), (7, "unknown_job"), ("j9", "unknown_job"), (RuntimeError("x"), "unknown_job")):
            with self.subTest(job_id=job_id):
                fake = StartFake(answer=Refusal("not_waiting"))
                svc, jobs = self.voice(("j1", "Tarif defteri", "running", True), feed=FakeFeed(START_PANE), starts=fake)
                fake.cancel = lambda run_id, fake=fake: fake._got("cancel", run_id)

                def running(run_id, fake=fake, job_id=job_id):
                    fake.calls.append(("running", run_id))
                    if isinstance(job_id, Exception):
                        raise job_id
                    return job_id
                fake.running = running
                fake.rows = (("run-2", "Tarif defteri · sırada", VOICE_NOW),)
                fake.changed()
                got = svc.send({"name": "stop_job", "job_id": "run-2"})
                self.assertIsInstance(got, Command) if reason is None else self.refused(got, reason)
                self.assertEqual(fake.calls, [("cancel", "run-2"), ("running", "run-2")])
                self.assertEqual(jobs.stops, ["j1"] if reason is None else [])  # never both, never neither
        svc, fake = self.started()  # and a cancel that took it out of the queue asks for no running job
        fake.cancel = lambda run_id, fake=fake: fake._got("cancel", run_id)
        fake.running = lambda run_id: self.fail("it never started")
        fake.rows = (("run-2", "Tarif defteri · sırada", VOICE_NOW),)
        fake.changed()
        self.assertIsInstance(svc.send({"name": "stop_job", "job_id": "run-2"}), Command)

    def test_neg_a_stop_after_the_waiting_row_became_a_run_is_not_lost(self):  # JOBFAULTS1FIX F1
        """The window still names the waiting run: the pump started it and the view was built again before the stop looks."""
        cases = (("j1", None), ("run-2", "unknown_job"), ("j9", "unknown_job"), ("", "unknown_job"), (None, "unknown_job"),
                 (7, "unknown_job"), (["j1"], "unknown_job"), (RuntimeError("x"), "unknown_job"))
        for job_id, reason in cases:
            with self.subTest(job_id=job_id):
                fake = StartFake(answer=RuntimeError("it waits no more: no cancel"))
                svc, jobs = self.voice(("j1", "Tarif defteri", "running", True), feed=FakeFeed(START_PANE), starts=fake)
                fake.cancel = lambda run_id, fake=fake: fake._got("cancel", run_id)
                fake.running = mock.Mock(side_effect=job_id if isinstance(job_id, Exception) else None, return_value=job_id)
                fake.rows = (("run-2", "Tarif defteri · sırada", VOICE_NOW),)
                fake.changed()
                self.assertEqual([j["id"] for j in svc.view().jobs["queued"]], ["run-2"])
                fake.rows = ()  # the pump started it
                fake.changed()  # and the view is built again
                self.assertEqual(svc.view().jobs.get("queued", ()), ())
                got = svc.send({"name": "stop_job", "job_id": "run-2"})
                self.assertIsInstance(got, Command) if reason is None else self.refused(got, reason)
                self.assertEqual(jobs.stops, ["j1"] if reason is None else [])
                self.assertEqual((fake.calls, fake.running.mock_calls), ([], [mock.call("run-2")]))  # one look, one retry

    def test_neg_a_stop_of_an_id_nobody_knows_is_still_refused(self):  # JOBFAULTS1FIX F1
        svc, _fake = self.started(("j1", "Tarif defteri", "running", True))  # a start object without "running"
        self.refused(svc.send({"name": "stop_job", "job_id": "run-2"}), "unknown_job")
        svc, jobs = self.voice(("j1", "Tarif defteri", "running", True))  # no start object at all
        self.refused(svc.send({"name": "stop_job", "job_id": "run-2"}), "unknown_job")
        self.assertEqual(jobs.stops, [])

    def test_neg_the_fresh_jobs_are_read_under_the_lock_and_the_stop_runs_without_it(self):  # JOBFAULTS1FIX F2
        for queued in (True, False):
            with self.subTest(queued=queued):
                fake = StartFake(answer=Refusal("not_waiting"))
                svc, jobs = self.voice(("j1", "Tarif defteri", "running", True), feed=FakeFeed(START_PANE), starts=fake)
                fake.cancel = lambda run_id, fake=fake: fake._got("cancel", run_id)
                fake.running = lambda run_id: "j1"
                fake.rows = (("run-2", "Tarif defteri · sırada", VOICE_NOW),) if queued else ()
                fake.changed()

                def held(svc=svc):
                    """Whether another thread finds the lock taken."""
                    got = []

                    def look():
                        got.append(svc._vlock.acquire(blocking=False))
                        if got[0]:
                            svc._vlock.release()
                    thread = threading.Thread(target=look)
                    thread.start()
                    thread.join()
                    return not got[0]
                seen, pane, stop = [], svc._job_pane, jobs.stop

                def job_pane(seen=seen, held=held, pane=pane):
                    seen.append(("pane", held()))
                    return pane()

                def stopping(job_id, seen=seen, held=held, stop=stop):
                    seen.append(("stop", held()))
                    return stop(job_id)
                with mock.patch.object(svc, "_job_pane", job_pane), mock.patch.object(jobs, "stop", stopping):
                    self.assertIsInstance(svc.send({"name": "stop_job", "job_id": "run-2"}), Command)
                self.assertEqual(seen[:2], [("pane", True), ("stop", False)])
                self.assertNotIn(("pane", False), seen)
                self.assertEqual(jobs.stops, ["j1"])

    def test_neg_a_stop_is_refused_when_the_jobs_of_now_cannot_be_read(self):  # HOSTPACK1, CDX-JOBFAULTS1FIX F2
        fake = StartFake(answer=Refusal("not_waiting"))
        svc, jobs = self.voice(("j1", "Tarif defteri", "running", True), feed=FakeFeed(START_PANE), starts=fake)
        fake.cancel = lambda run_id: fake._got("cancel", run_id)
        fake.running = lambda run_id: "j1"
        fake.rows = (("run-2", "Tarif defteri · sırada", VOICE_NOW),)
        fake.changed()
        self.assertEqual([j["id"] for j in svc.view().jobs["running"]], ["j1"])  # the last view still shows it
        with mock.patch.object(svc, "_job_pane", return_value=None):
            self.refused(svc.send({"name": "stop_job", "job_id": "run-2"}), "unknown_job")
        self.assertEqual(jobs.stops, [])
        self.assertIsInstance(svc.send({"name": "stop_job", "job_id": "run-2"}), Command)  # readable again
        self.assertEqual(jobs.stops, ["j1"])

    def test_a_waiting_job_without_a_cancel_is_not_stoppable(self):
        svc, fake = self.started()
        fake.rows = (("run-1", "Tarif defteri · sırada", VOICE_NOW),)
        fake.changed()
        self.assertIs(svc.view().jobs["queued"][0]["stoppable"], False)
        self.refused(svc.send({"name": "stop_job", "job_id": "run-1"}), "not_stoppable")
        self.assertEqual(fake.calls, [])

    def test_a_thing_that_cannot_start_is_no_start_object(self):
        class Raises:
            def __getattr__(self, name):
                raise RuntimeError(name)
        no_tap = StartFake()
        no_tap.tap = None
        for starts in (None, object(), Raises(), no_tap, StartFake(can_start=False), StartFake(can_start=1)):
            svc, _jobs = self.voice(feed=FakeFeed(START_PANE), starts=starts)
            self.assertIs(svc.can_start, False)
            self.refused(svc.send({"name": "remaining_start", "item_id": START_ID}), "not_available")

    def test_an_answered_card_never_opens_again(self):
        svc, fake = self.started()
        self.assertTrue(fake.show_card(start_card(1)))
        reply_to = svc._cards[0]["reply_to"]
        self.say(svc, "durum")  # a newer row: the card keeps the place it was asked at
        self.assertTrue(fake.show_card(start_card(1, "APPROVED", replaces="card-1", text="Onaylandı")))
        self.assertFalse(fake.show_card(start_card(1)))
        self.assertEqual(self.cards(svc), [("card:card-1", "Onaylandı")])
        self.assertEqual(svc.view().open_cards, frozenset())
        self.assertEqual(svc._cards[0]["reply_to"], reply_to)

    def test_twenty_cards_are_kept_and_an_open_one_is_never_dropped(self):
        svc, fake = self.started()
        for n in range(20):
            self.assertTrue(fake.show_card(start_card(n)))
        self.assertFalse(fake.show_card(start_card(20)))  # all are open questions
        self.assertEqual(len(svc.view().open_cards), 20)
        self.assertTrue(fake.show_card(start_card(7, "REJECTED", replaces="card-7")))
        self.assertTrue(fake.show_card(start_card(20)))
        self.assertEqual({r["card_id"] for r in svc._cards}, {f"card-{n}" for n in range(21)} - {"card-7"})

    def test_a_stopped_service_shows_no_card(self):
        svc, fake = self.started()
        svc.stop()
        self.assertFalse(fake.show_card(start_card(1)))
        self.assertEqual(svc._cards, [])

    def test_a_waiting_row_the_pane_cannot_hold_leaves_the_others(self):
        svc, fake = self.started(("j1", "A", "running", True))
        fake.rows = (("run-1", "Bozuk", "dün"), ("run-2", "Tarif defteri · kota okuması yok ya da eski", VOICE_NOW))
        fake.changed()
        jobs = svc.view().jobs
        self.assertEqual([r["id"] for r in jobs["running"]], ["j1"])
        self.assertEqual([(r["id"], r["state"]) for r in jobs["queued"]], [("run-2", "sırada")])

    def test_status_answer_calls_a_waiting_job_waiting(self):
        svc, fake = self.started()
        fake.rows = (("run-2", "Tarif defteri · kota okuması yok ya da eski", VOICE_NOW),)
        fake.changed()
        said = self.say(svc, "durum")
        self.assertIn("1 iş sırada", said)
        self.assertNotIn("sürüyor", said)

    def places(self, svc):
        """(card id, reply_to) of the cards on the screen; each reply_to is a row of the view before its card."""
        ids = [r.entry_id for r in svc.view().rows]
        for row in svc._cards:
            self.assertLess(ids.index(row["reply_to"]), ids.index(row["id"]))
        return [(r["card_id"], r["reply_to"]) for r in svc._cards]

    def test_neg_two_cards_never_share_reply_to(self):
        svc, fake = self.started()  # no turn yet: the core has no entry a card could point at
        for n in range(3):
            self.assertTrue(fake.show_card(start_card(n)))
        self.assertEqual(self.places(svc), [(f"card-{n}", f"card-line:card-{n}") for n in range(3)])
        self.assertEqual([line["key"] for line in svc._record.read()], [f"card-line:card-{n}" for n in range(3)])

    def test_neg_a_card_whose_line_is_not_in_the_record_is_not_shown(self):
        svc, fake = self.started()
        for kw in ({"return_value": "unknown"}, {"return_value": None}, {"return_value": "error"},
                   {"side_effect": OSError("no")}):
            with mock.patch.object(svc._record, "append", **kw):
                self.assertFalse(fake.show_card(start_card(1)), kw)
            self.assertEqual((svc._cards, svc._card_lines, self.texts(svc)), ([], {}, []))
        self.assertTrue(fake.show_card(start_card(1)))  # nothing was kept: the same card can be shown later

    def test_the_line_is_written_before_the_card_is_on_the_screen(self):
        svc, fake = self.started()
        seen, append = [], svc._record.append

        def first(key, line):
            seen.append(list(svc._cards))
            return append(key, line)
        with mock.patch.object(svc._record, "append", first):
            self.assertTrue(fake.show_card(start_card(1)))
            self.assertTrue(fake.show_card(start_card(1, "APPROVED", replaces="card-1")))
        self.assertEqual(seen, [[]])  # one line for one card, its answer needs none
        self.assertEqual(self.places(svc), [("card-1", "card-line:card-1")])

    def test_a_card_shown_again_after_a_restart_has_its_old_line(self):
        path = self.tmp() / "log.jsonl"
        for _ in range(2):
            fake = StartFake()
            svc, _jobs = self.voice(feed=FakeFeed(START_PANE), starts=fake, log=KeyedFile(path))
            self.assertTrue(fake.show_card(start_card(1)))
            self.assertEqual(self.places(svc), [("card-1", "card-line:card-1")])
            svc.stop()
        self.assertEqual(len(KeyedFile(path).read()), 1)

    def test_a_dropped_card_takes_its_line_along(self):
        svc, fake = self.started()
        for n in range(20):
            self.assertTrue(fake.show_card(start_card(n)))
        self.assertTrue(fake.show_card(start_card(7, "REJECTED", replaces="card-7")))
        self.assertTrue(fake.show_card(start_card(20)))
        self.assertEqual(set(svc._card_lines), {f"card-{n}" for n in range(21)} - {"card-7"})
        self.assertNotIn("card-line:card-7", [r.entry_id for r in svc.view().rows])

    @mock.patch.object(ls, "IDLE_SECONDS", 3600.0)
    def test_a_card_said_before_the_first_read_log_follows_its_old_turns(self):
        svc, fake = self.started()
        self.assertTrue(until(lambda: svc.counters()["steps"] >= 1))
        svc._unread = True  # as if the log could not be read yet
        self.assertTrue(fake.show_card(start_card(1)))
        svc._publish({"turns": [{"id": "t1", "kind": "text", "state": "reply", "text": "eski", "reply": "cevap"}]})
        self.assertEqual(self.texts(svc), ["eski", "cevap", ls._CARD_LINE, "Plan 1"])


class StopJobs(WorkJobs):
    """VOICEWIRE1: work runs whose stop() moves the row to `after`; None raises, "running" leaves it as it is."""

    def __init__(self, *rows, after="stopped", kind="work_run"):
        super().__init__(*rows)
        self.after, self.kind = after, kind

    def jobs(self):
        return [dataclasses.replace(job, kind=self.kind, ended=None if job.state == "stopping" else job.ended)
                for job in super().jobs()]

    def stop(self, job_id):
        got = super().stop(job_id)
        if self.after is None:
            raise RuntimeError("stop")
        self.rows[:] = [(i, t, self.after if i == job_id else st, sp) for i, t, st, sp in self.rows]
        return got


class ListFeed(FakeFeed):
    """A pane feed with a real remaining.json in its own temp folder."""

    def __init__(self, root, store=None):
        super().__init__(None)
        self.store = store
        self.state_dir, self.reloads = Path(root).resolve() / "talk" / "state", 0
        self.state_dir.mkdir(parents=True)

    def snapshot(self):
        self.calls += 1
        now = self.store.focus.topic if self.store else ""
        rows = [{"id": i, "title": t, "current": t == now} for i, t in zip(IDS, TITLES)] if self.store else []
        return {"board": VOICE_BOARD, "remaining": None, "topics": pane_values.topics({"group": "g", "topics": rows})}

    def reload_remaining(self):
        self.reloads += 1

    def listed(self):
        got = ls.face_proposals.talk_remaining.read_rows(self.state_dir)
        return [row["work"] for row in got[1]] if type(got) is tuple else []


class OpenStore(Store):
    """A store that can open a topic, as talk_topics.TopicStore does."""

    def __init__(self, mode="switch"):
        super().__init__(mode)
        self.opened = []

    def open(self, title):
        self.opened.append(title)
        if self.mode == "raise":
            raise RuntimeError(title)
        if self.mode == "refuse":
            return SimpleNamespace(reason="too_many_topics")
        self.focus = Focus(self.focus.project, title)
        return self.focus


GIZLI = ("gizli rapor", "gizli   rapor", "giz\u200bli rapor", "gizli \u2060 rapor", "çok gizli\u202e rapor",
         "gizli\u00a0rapor", "giz\u3164li rapor", "gizli\ufe0f rapor")
UNSEEN = ("\u200b", "\u202e", "\u2066\u200d", "\u3164\u00a0")  # a body of invisible characters only


class VoiceWireTests(Case):
    """VOICEWIRE1: a spoken start, correction and topic; nothing is written or stopped before its own yes."""

    say, chat, chat_asked = VoiceCmdTests.say, VoiceCmdTests.chat, VoiceCmdTests.chat_asked

    def wired(self, *rows, after="stopped", kind="work_run", feed=None, screen=None, **kw):
        self.brain, self.jobs = Brain(), StopJobs(*rows, after=after, kind=kind)
        self.feed = feed or ListFeed(self.tmp())
        if screen is not None:
            self.brain.screen = screen
        svc = self.service(self.brain, feed=self.feed, feed_clock=lambda: 0.0, wall=lambda: VOICE_NOW,
                           jobs=self.jobs, **kw)
        self.assertTrue(until(lambda: svc.feed_counters()["changes"] + svc.feed_counters()["failures"] >= 1))
        return svc

    def nothing_done(self, svc):
        self.assertEqual((self.jobs.stops, self.feed.listed(), svc._voice_pending), ([], [], {}))

    def asked_fix(self, svc, words="başlığı kısalt", name="Rapor", job="j1"):
        self.assertEqual(self.say(svc, "işi düzelt"), vc.ASK_CORRECT.text)
        self.assertEqual(self.say(svc, words), ls._FIX_CONFIRM.format(name, f"Düzeltme ({job}): {words}"))
        self.assertEqual((self.jobs.stops, self.feed.listed()), ([], []))

    # start

    def test_start_without_confirm_adds_nothing(self):
        svc = self.wired(ONE)
        self.assertEqual(self.say(svc, "yeni iş başlat"), vc.ASK_START.text)
        self.assertEqual(self.say(svc, "raporu yaz"), ls._START_ASK.format("raporu yaz"))
        for bare in ls._BARE_YES:  # V2VOICECONFIRM1FIX F5: not the confirm words; the question stays and is named
            self.assertEqual(self.say(svc, bare), ls._VOICE_EXACT.format(bare, "evet yaz"), bare)
            self.assertEqual((self.feed.listed(), svc._voice_pending[ls._voice_key(LOCAL_DEVICE)]), ([], ("start", "raporu yaz")))
        for other in ("evet durdur", "evet devam", "evet düzelt"):
            self.say(svc, "yeni iş başlat")
            self.say(svc, "raporu yaz")
            self.assertEqual(self.say(svc, other), ls._VOICE_NO_PENDING, other)
        self.nothing_done(svc)

    def test_confirmed_start_lands_in_kalanlar(self):
        svc = self.wired(ONE)
        self.say(svc, "yeni iş başlat")
        self.say(svc, "  raporu   yaz ")
        self.assertEqual(self.say(svc, "Evet yaz."), ls._START_LISTED)
        self.assertEqual((self.feed.listed(), self.feed.reloads), (["raporu yaz"], 1))
        self.assertEqual((self.jobs.stops, self.brain.asked), ([], []))  # listed, not started
        self.chat(svc, "evet yaz")  # one yes, one row
        self.assertEqual(self.feed.listed(), ["raporu yaz"])

    def test_start_text_that_does_not_fit_is_refused(self):
        svc = self.wired()
        for bad in ("a" * 161, "   ", "\u202e", "\u200b", "\x00"):
            self.assertEqual(self.say(svc, "yeni iş başlat"), vc.ASK_START.text)
            got = svc.send(text(bad))
            self.assertIsNone(getattr(got, "entry_id", None), ascii(bad))
            self.assertNotIn("start", [p[0] for p in svc._voice_pending.values()], ascii(bad))
            svc._voice_pending.clear()
        self.say(svc, "yeni iş başlat")
        self.assertEqual(self.say(svc, "a" * 161), ls._VOICE_BAD_TEXT)
        self.say(svc, "yeni iş başlat")
        self.assertEqual(self.say(svc, "ş" * 160), ls._START_ASK.format("ş" * 160))
        self.assertEqual(self.say(svc, "evet yaz"), ls._START_LISTED)
        self.say(svc, "yeni iş başlat")
        self.assertEqual(self.say(svc, "a\u200b b\x00c"), ls._START_ASK.format("a bc"))  # shown as it will be written
        self.assertEqual(self.say(svc, "evet yaz"), ls._START_LISTED)
        self.assertEqual(self.feed.listed(), ["ş" * 160, "a bc"])

    def test_a_command_said_to_an_open_question_is_not_its_text(self):
        self.assertEqual(vc.decide(ls.router_tr.route("günün özeti"), {}), vc.DaySummary())
        for ask in ("yeni iş başlat", "işi düzelt"):
            svc = self.wired(ONE)
            self.say(svc, ask)
            self.chat(svc, "günün özeti")  # the day summary as today, no yes to it is offered
            self.nothing_done(svc)

    def test_start_text_the_screen_refuses_is_not_offered(self):
        svc = self.wired(screen=lambda words: "gizli" not in words)
        self.say(svc, "yeni iş başlat")
        self.assertEqual(self.say(svc, "gizli rapor"), ls.DORA_NOTE)
        self.nothing_done(svc)

    def test_a_start_that_cannot_be_listed_says_so(self):
        svc = self.wired(feed=ListFeed(self.tmp()))
        for n in range(20):
            ls.face_proposals.add(self.feed.state_dir, f"iş {n}", VOICE_NOW)
        full = self.feed.listed()
        self.say(svc, "yeni iş başlat")
        self.say(svc, "bir fazla")
        self.assertEqual(self.say(svc, "evet yaz"), ls._VOICE_FAILED)
        self.assertEqual((len(full), self.feed.listed()), (20, full))
        self.feed.state_dir = None
        self.say(svc, "yeni iş başlat")
        self.say(svc, "bir fazla")
        self.assertEqual(self.say(svc, "evet yaz"), ls._VOICE_FAILED)

    def test_a_command_is_never_the_text_that_was_asked_for(self):
        svc = self.wired(ONE)
        for ask in ("yeni iş başlat", "işi düzelt"):
            self.say(svc, ask)
            self.assertEqual(self.say(svc, "yeni konu"), vc.ASK_TOPIC.text, ask)
            svc._voice_pending.clear()
        self.nothing_done(svc)

    def test_only_the_asked_device_can_confirm(self):
        svc = self.wired(ONE)
        self.say(svc, "yeni iş başlat", VOICE_REMOTE)
        self.say(svc, "raporu yaz", VOICE_REMOTE)
        self.chat(svc, "evet yaz")  # the local window was asked nothing
        self.assertEqual(self.feed.listed(), [])
        self.assertEqual(self.say(svc, "evet yaz", VOICE_REMOTE), ls._START_LISTED)
        self.assertEqual(self.feed.listed(), ["raporu yaz"])

    # correct

    def test_correct_without_confirm_neither_stops_nor_adds(self):
        svc = self.wired(ONE)
        self.asked_fix(svc)
        for bare in ("evet", "evet", "tamam"):  # V2VOICECONFIRM1FIX F5: however often, the correction stays and nothing runs
            self.assertEqual(self.say(svc, bare), ls._VOICE_EXACT.format(bare, "evet düzelt"), bare)
            self.assertEqual((self.jobs.stops, self.feed.listed(), len(svc._voice_pending)), ([], [], 1))
        for other in ("evet durdur", "evet devam", "evet yaz"):
            self.asked_fix(svc)
            self.assertEqual(self.say(svc, other), ls._VOICE_NO_PENDING, other)
        self.nothing_done(svc)

    def test_failed_stop_adds_no_correction(self):
        for after in (None, "running", "stop_failed", "done"):
            with self.subTest(after=after):
                svc = self.wired(ONE, after=after)
                self.asked_fix(svc)
                self.assertEqual(self.say(svc, "evet düzelt"), ls._FIX_NOT_STOPPED)
                self.assertEqual((self.jobs.stops, self.feed.listed()), (["j1"], []))
        svc = self.wired(ONE)
        self.asked_fix(svc)
        self.jobs.rows[:] = [("j1", "Rapor", "running", True)]
        with mock.patch.object(svc, "_stop_job", side_effect=lambda *_a, **_k: (
                self.jobs.rows.__setitem__(0, ("j1", "Rapor", "stopped", True)), Refusal("no"))[1]):
            self.assertEqual(self.say(svc, "evet düzelt"), ls._FIX_NOT_STOPPED)  # a refused stop is no stop of ours
        self.assertEqual(self.feed.listed(), [])

    def test_confirmed_correction_stops_first_and_lists_the_job_id(self):
        for after, words in (("stopped", "evet düzelt"), ("stopping", "Evet duzelt.")):
            with self.subTest(after=after):
                svc = self.wired(ONE, after=after)
                self.asked_fix(svc)
                self.assertEqual(self.say(svc, words), ls._FIX_LISTED)
                self.assertEqual((self.jobs.stops, self.feed.listed()), (["j1"], ["Düzeltme (j1): başlığı kısalt"]))
                self.assertEqual(self.brain.asked, [])
                self.chat(svc, words)  # one yes, one stop, one row
                self.assertEqual((len(self.jobs.stops), len(self.feed.listed())), (1, 1))

    def test_correction_without_a_place_to_write_stops_nothing(self):
        svc = self.wired(ONE)
        self.asked_fix(svc)
        folder, self.feed.state_dir = self.feed.state_dir, None
        self.assertEqual(self.say(svc, "evet düzelt"), ls._VOICE_FAILED)
        self.feed.state_dir = folder
        self.nothing_done(svc)

    def test_correction_refused_by_the_list_says_the_job_was_stopped(self):
        svc = self.wired(ONE)
        for n in range(20):
            ls.face_proposals.add(self.feed.state_dir, f"iş {n}", VOICE_NOW)
        self.say(svc, "işi düzelt")
        self.say(svc, "kısalt")
        self.assertEqual(self.say(svc, "evet düzelt"), ls._FIX_NOT_LISTED)
        self.assertEqual((self.jobs.stops, len(self.feed.listed())), (["j1"], 20))

    def test_only_a_running_work_run_is_corrected(self):
        for kind in ("speech", "dictation", "brain_turn"):
            svc = self.wired(ONE, kind=kind)
            self.say(svc, "işi düzelt")
            self.assertEqual(self.say(svc, "kısalt"), ls._FIX_NO_JOB, kind)
            self.nothing_done(svc)
        svc = self.wired(("j1", "Rapor", "done", True))
        self.say(svc, "işi düzelt")
        self.assertEqual(self.say(svc, "kısalt"), ls._FIX_NO_JOB)
        svc = self.wired(("j1", "Rapor", "running", False))
        self.say(svc, "işi düzelt")
        self.assertEqual(self.say(svc, "kısalt"), ls._FIX_LOST)
        self.nothing_done(svc)

    def test_a_correction_row_that_does_not_fit_is_refused_not_cut(self):
        svc = self.wired(ONE)
        room = 160 - len("Düzeltme (j1): ")
        self.say(svc, "işi düzelt")
        self.assertEqual(self.say(svc, "a" * (room + 1)), ls._VOICE_BAD_TEXT)
        self.nothing_done(svc)
        self.asked_fix(svc, "a" * room)
        self.assertEqual(self.say(svc, "evet düzelt"), ls._FIX_LISTED)
        self.assertEqual(self.feed.listed(), ["Düzeltme (j1): " + "a" * room])

    def test_a_correction_the_screen_refuses_is_not_offered(self):
        svc = self.wired(ONE, screen=lambda words: "gizli" not in words)
        self.say(svc, "işi düzelt")
        self.assertEqual(self.say(svc, "gizli rapor"), ls.DORA_NOTE)
        self.nothing_done(svc)

    def test_two_jobs_ask_which_one_and_the_name_answers(self):
        svc = self.wired(*TWO)
        ask = ls._FIX_ASK.format("Rapor, Tablo")
        self.say(svc, "işi düzelt")
        self.assertEqual(self.say(svc, "kısalt"), ask)
        for answer in (ask, ask, ls._FIX_NO_MATCH):  # no job has that name
            self.assertEqual(self.say(svc, "ikisi de"), answer)
        self.nothing_done(svc)
        self.say(svc, "işi düzelt")
        self.assertEqual(self.say(svc, "kısalt"), ask)
        self.assertEqual(self.say(svc, "ikisi de"), ask)
        self.assertEqual((self.jobs.stops, self.feed.listed(), self.brain.asked), ([], [], []))
        self.assertEqual(self.say(svc, "Tablo"), ls._FIX_CONFIRM.format("Tablo", "Düzeltme (j2): kısalt"))
        self.assertEqual(self.say(svc, "evet düzelt"), ls._FIX_LISTED)
        self.assertEqual((self.jobs.stops, self.feed.listed()), (["j2"], ["Düzeltme (j2): kısalt"]))

    def test_two_jobs_with_one_name_are_never_guessed(self):
        svc = self.wired(ONE, ("j2", "Rapor", "running", True))
        self.say(svc, "işi düzelt")
        ask = ls._FIX_ASK.format("Rapor (ilki), Rapor (ikincisi)")
        self.assertEqual(self.say(svc, "kısalt"), ask)
        for answer in (ask, ask, ls._FIX_NO_MATCH):
            self.assertEqual(self.say(svc, "Rapor"), answer)
            self.assertEqual((self.jobs.stops, self.feed.listed()), ([], []))
        self.nothing_done(svc)

    def test_a_job_that_is_gone_or_repeated_at_the_yes_is_not_stopped(self):
        running = {"id": "j1", "state": "çalışıyor", "stoppable": True}
        for words, asked, lost in (("evet düzelt", None, ls._FIX_LOST), ("evet durdur", "iptal", ls._VOICE_GONE)):
            for case in ("gone", "ended", "repeated"):
                with self.subTest(words=words, case=case):
                    svc = self.wired(ONE)
                    self.say(svc, asked) if asked else self.asked_fix(svc)
                    if case == "gone":
                        self.jobs.rows.clear()
                    elif case == "ended":
                        self.jobs.rows[:] = [("j1", "Rapor", "done", True)]
                    real = svc._voice_jobs()
                    pane = dict(real, running=[*real["running"], *real["running"]]) if case == "repeated" else real
                    self.assertTrue(case != "repeated" or pane["running"][0]["id"] == running["id"])
                    with mock.patch.object(svc, "_voice_jobs", return_value=pane):
                        self.assertEqual(self.say(svc, words), lost)
                    self.nothing_done(svc)

    def test_a_job_repeated_after_the_stop_adds_nothing(self):
        svc = self.wired(ONE)
        self.asked_fix(svc)
        real, seen = svc._voice_jobs, []

        def jobs():
            pane = real()
            seen.append(pane)
            return pane if len(seen) == 1 else dict(pane, done=[*pane["done"], *pane["done"]])
        with mock.patch.object(svc, "_voice_jobs", side_effect=jobs):
            self.assertEqual(self.say(svc, "evet düzelt"), ls._FIX_NOT_STOPPED)
        self.assertEqual((len(seen), self.jobs.stops, self.feed.listed()), (2, ["j1"], []))

    def test_unreadable_jobs_stop_nothing_and_keep_the_question(self):
        svc = self.wired(ONE)
        self.asked_fix(svc)
        with mock.patch.object(svc, "_voice_jobs", return_value=None):
            self.assertEqual(self.say(svc, "evet düzelt"), ls._VOICE_FAILED)
        self.assertEqual((self.jobs.stops, self.feed.listed()), ([], []))
        self.assertEqual(self.say(svc, "evet düzelt"), ls._FIX_LISTED)

    def test_two_yes_at_once_stop_and_list_once(self):
        svc = self.wired(ONE)
        self.asked_fix(svc)
        start, got, errors = threading.Barrier(2), [], []

        def confirm():
            try:
                start.wait(30)
                got.append(svc.send(text("evet düzelt")))
            except Exception as error:  # noqa: BLE001 - a thread's failure must fail the test
                errors.append(error)
        threads = [threading.Thread(target=confirm) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual((errors, len(got)), ([], 2))
        self.assertEqual((self.jobs.stops, self.feed.listed()), (["j1"], ["Düzeltme (j1): başlığı kısalt"]))

    # topics

    def topical(self, mode="switch", store=None):
        store = store or OpenStore(mode)
        svc = self.wired(ONE, feed=ListFeed(self.tmp(), store), focus=store)
        self.assertTrue(until(lambda: len((svc.view().topics or {}).get("topics", [])) == 3))
        return svc, store

    def test_change_topic_to_unlisted_title_refused(self):
        svc, store = self.topical()
        self.assertEqual(self.say(svc, "konu değiştir"), vc.ASK_CHANGE.text)
        self.assertEqual(self.say(svc, "Delta konu"), ls._VOICE_NO_TOPIC)
        self.assertEqual((store.opened, store.proposals, current(svc.view())), ([], [], ["tid-a"]))
        self.nothing_done(svc)
        self.say(svc, "konu değiştir")
        self.assertEqual(self.say(svc, "beta konu"), ls._VOICE_TOPIC)  # a listed one still opens
        self.assertEqual((store.opened, current(svc.view())), ([], ["tid-b"]))

    def test_new_topic_accepts_fresh_title(self):
        svc, store = self.topical()
        self.assertEqual(self.say(svc, "yeni konu"), vc.ASK_TOPIC.text)
        self.assertEqual(self.say(svc, " Delta konu "), ls._VOICE_TOPIC)
        self.assertEqual((store.opened, store.focus.topic), (["Delta konu"], "Delta konu"))
        self.assertEqual(current(svc.view()), [])  # no listed row is current any more
        self.nothing_done(svc)
        self.chat(svc, "Epsilon konu")  # one question, one title

    def test_a_title_the_store_refuses_leaves_the_topic(self):
        for mode in ("raise", "refuse"):
            with self.subTest(mode=mode):
                svc, store = self.topical(mode)
                self.say(svc, "yeni konu")
                self.assertEqual(self.say(svc, "Delta konu"), ls._VOICE_NOT_OPENED)
                self.assertEqual((store.opened, current(svc.view())), (["Delta konu"], ["tid-a"]))

    def test_marks_a_command_word_or_a_store_without_open_open_nothing(self):
        for ask in ("yeni konu", "konu değiştir"):
            svc, store = self.topical()
            self.say(svc, ask)
            self.chat(svc, "?!")
            self.say(svc, ask)
            self.chat(svc, "durum")
            self.assertEqual((store.opened, current(svc.view())), ([], ["tid-a"]), ask)
            svc, store = self.topical(store=Store())
            self.say(svc, ask)
            self.chat(svc, "Delta konu")
            self.assertEqual(store.proposals, [], ask)

    def test_an_unjudged_word_counts_as_a_command(self):
        self.assertEqual([ls._is_command(w) for w in ("Delta konu", "durum")], [False, True])
        with mock.patch.object(ls.router_tr, "route", side_effect=RuntimeError):
            self.assertTrue(ls._is_command("Delta konu"))

    def test_a_title_two_rows_share_asks_the_same_question_again(self):
        svc, store = self.topical()
        with mock.patch.dict(globals(), TITLES= ("Alpha konu", "Beta konu", "BETA konu")):
            svc._fed_at = ls._NEVER_FED
            svc._wake.set()
            self.assertTrue(until(lambda: svc.view().topics["topics"][2]["title"] == "BETA konu"))
            for words, ask in (("konu değiştir", vc.ASK_CHANGE), ("yeni konu", vc.ASK_TOPIC)):
                self.say(svc, words)
                self.assertEqual(self.say(svc, "beta konu"), ask.text)
                self.assertEqual(self.say(svc, "beta konu"), ask.text)  # still the same question
                self.chat(svc, "?!")
        self.assertEqual((store.opened, store.proposals), ([], []))

    def test_a_new_topic_never_resumes_the_old_session(self):
        svc, _store = self.topical()
        port = mock.Mock(spec=ls._PortBrain)
        port.screen.return_value = True
        with mock.patch.object(ls, "type", lambda v: ls._PortBrain if v is port else type(v), create=True), \
                mock.patch.object(svc, "_brain", port):
            self.say(svc, "yeni konu")
            self.say(svc, "Delta konu")
        port.drop_session.assert_called_once_with()

    def test_odd_input_never_raises_and_does_nothing(self):
        svc = self.wired(ONE)
        for ask, head in (("yeni iş başlat", ""), ("işi düzelt", "Düzeltme (j1): ")):
            for bad in HOSTILE_TEXT + UNSEEN:
                self.say(svc, ask)
                svc.send(text(bad))
                offered = [p[-1] for p in svc._voice_pending.values() if p[0] in ("start", "fix")]
                clean = ls.voice_job.start(ls._clean_text(bad))  # nothing readable is left: no yes is offered
                want = [head + clean.text] if type(clean) is ls.voice_job.Proposal else []
                self.assertIn(offered, ([], want), (ask, ascii(bad)))
                svc.send(text("evet"))
        self.nothing_done(svc)

    def refusing(self, *rows, **kw):
        """A service whose Dora screen refuses "gizli rapor" with one plain space; seen holds what it read."""
        seen = []
        return self.wired(*rows, screen=lambda w: seen.append(w) or "gizli rapor" not in w, **kw), seen

    def test_a_new_topic_title_is_screened_as_it_is_stored(self):
        real = talk_topics.open_store(self.tmp().resolve() / "topics.json")
        svc, seen = self.refusing(ONE, focus=real)
        before = (real.topics, real.focus)
        for bads, answer in ((GIZLI, ls.DORA_NOTE), (UNSEEN, ls._VOICE_NOT_OPENED)):
            for bad in bads:
                self.say(svc, "yeni konu")
                self.assertEqual(self.say(svc, bad), answer, ascii(bad))
                self.assertEqual((real.topics, real.focus), before, ascii(bad))
        self.say(svc, "yeni konu")
        self.assertEqual(self.say(svc, " açık \u200b\u3164\u00a0 rapor "), ls._VOICE_TOPIC)
        self.assertEqual((real.focus.topic, seen[-1]), ("açık rapor", "açık rapor"))

    def test_start_and_correction_are_screened_as_they_are_written(self):
        for ask, rows, pick, yes in (("yeni iş başlat", (ONE,), (), "evet yaz"),
                                     ("işi düzelt", (ONE,), (), "evet düzelt"),
                                     ("işi düzelt", TWO, ("Rapor",), "evet düzelt")):
            svc, seen = self.refusing(*rows)
            for bads, answer in ((GIZLI, ls.DORA_NOTE), (UNSEEN, ls._VOICE_BAD_TEXT)):
                for bad in bads:
                    self.say(svc, ask)
                    got = [self.say(svc, words) for words in (bad, *pick) if svc._voice_pending]
                    self.assertIn(answer, got, (ask, len(rows), ascii(bad)))
                    self.nothing_done(svc)
            self.say(svc, ask)
            for words in ("açık\u00a0 \u200b\u3164 rapor", *pick):
                shown = self.say(svc, words)
            row = ("" if ask == "yeni iş başlat" else "Düzeltme (j1): ") + seen[-1]
            self.assertIn(row, shown)
            self.say(svc, yes)
            self.assertEqual(self.feed.listed(), [row])

    def test_a_job_id_the_real_screen_refuses_stops_no_correction(self):
        job, real = "work_run-82f3e9c695dc6b8d-1fbf578384855400", lambda w: dora_screen.screen(w)[0]
        self.assertFalse(real(f"Düzeltme ({job}): başlığı kısalt"))
        svc = self.wired((job, "Rapor", "running", True), screen=real)
        self.asked_fix(svc, job=job)
        self.assertEqual(self.say(svc, "evet düzelt"), ls._FIX_LISTED)
        self.assertEqual(self.feed.listed(), [f"Düzeltme ({job}): başlığı kısalt"])

    def test_only_an_accepted_proposal_offers_a_correction(self):
        for got in (ls.voice_job.Refused("bad job"), ls.voice_job.Refused("x"), ls.voice_job.ASK_WHICH, None):
            svc = self.wired(ONE)
            self.say(svc, "işi düzelt")
            with mock.patch.object(ls.voice_job, "correct", return_value=got):
                self.assertEqual(self.say(svc, "başlığı kısalt"), ls._VOICE_BAD_TEXT, got)
            self.nothing_done(svc)


class ShownFeed(ListFeed):
    """A ListFeed whose pane shows its own remaining.json, as the real feed does: a written job can be pressed."""

    def snapshot(self):
        got = ls.face_proposals.talk_remaining.read_rows(self.state_dir)
        rows = list(got[1]) if type(got) is tuple else []
        pane = {"v": 1, "title": "Kalanlar", "updated": VOICE_NOW, "rows": rows,
                "ids": [ls.face_proposals.item_id(row) for row in rows]}
        return {**super().snapshot(), "remaining": pane if rows else None}


class VoiceStartUnitTests(Case):
    """VOICESTART1: one yes to exactly the sentence read back presses the start button once; nothing else does."""

    say, chat, wired = VoiceCmdTests.say, VoiceCmdTests.chat, VoiceWireTests.wired
    OWN = "b" * 16

    def started(self, answer=None, **kw):
        self.fake = StartFake(answer=answer, **kw)
        return self.wired(ONE, starts=self.fake, feed=ShownFeed(self.tmp()), own_device=self.OWN)

    def ask(self, svc, words="raporu yaz", device=None, text_=None):
        self.assertEqual(self.say(svc, "yeni iş başlat", device=device), vc.ASK_START.text)
        self.assertEqual(self.say(svc, words, device=device), (text_ or ls._START_ASK_GO).format(words))

    def press(self, words="raporu yaz"):
        return ("start", ls.face_proposals.item_id(ls.face_proposals.row_for(words)), words)

    def test_neg_no_yes_starts_nothing(self):
        svc = self.started()
        self.chat(svc, "evet yaz")  # no question waits
        self.ask(svc)
        for bare in ls._BARE_YES:  # not the confirm words: the question stays and is named
            self.assertEqual(self.say(svc, bare), ls._VOICE_EXACT.format(bare, "evet yaz"), bare)
        for other in ("evet durdur", "evet devam", "evet düzelt"):  # the yes of another question
            self.assertEqual(self.say(svc, other), ls._VOICE_NO_PENDING, other)
            self.ask(svc)
        for words in ("Evet, yaz lütfen.", "evet yaz mı?", "vazgeç", "raporu yaz"):  # a doubt or another sentence drops it
            svc.send(text(words))
            svc.send(text("evet yaz"))
            self.assertEqual((self.fake.calls, self.feed.listed()), ([], []), words)
            self.ask(svc)
        self.assertEqual((self.fake.calls, self.feed.listed()), ([], []))

    def test_neg_a_changed_text_starts_only_the_sentence_read_back_last(self):
        svc = self.started()
        self.ask(svc, "raporu yaz")
        self.ask(svc, "sunumu yaz")
        self.assertEqual(self.say(svc, "evet yaz"), ls._START_BEGUN)
        self.chat(svc, "evet yaz")  # and the older one has no yes left
        self.assertEqual((self.fake.calls, self.feed.listed()), ([self.press("sunumu yaz")], ["sunumu yaz"]))

    def test_neg_another_device_lists_and_presses_nothing(self):
        svc = self.started()
        self.ask(svc, device=VOICE_REMOTE, text_=ls._START_ASK)
        self.assertEqual(self.say(svc, "evet yaz", device=VOICE_REMOTE), ls._START_LISTED)
        self.assertEqual((self.fake.calls, self.feed.listed()), ([], ["raporu yaz"]))

    def test_neg_a_yes_of_one_window_answers_no_question_of_another(self):
        svc = self.started()
        self.ask(svc, device=self.OWN)
        self.chat(svc, "evet yaz", device=VOICE_REMOTE)
        self.chat(svc, "evet yaz")
        self.assertEqual((self.fake.calls, self.feed.listed()), ([], []))

    def test_neg_a_question_that_named_no_start_is_never_answered_with_one(self):
        svc = self.started()
        svc.can_start = False  # the button is off while it asks, and back before the yes
        self.ask(svc, text_=ls._START_ASK)
        svc.can_start = True
        self.assertEqual(self.say(svc, "evet yaz"), ls._START_LISTED)
        self.assertEqual((self.fake.calls, self.feed.listed()), ([], ["raporu yaz"]))

    def test_neg_a_button_gone_before_the_yes_lists_and_presses_nothing(self):
        for gone in (False, None, 1, "yes"):
            svc = self.started()
            self.ask(svc)
            svc.can_start = gone
            self.assertEqual(self.say(svc, "evet yaz"), ls._START_LISTED, gone)
            self.assertEqual((self.fake.calls, self.feed.listed()), ([], ["raporu yaz"]), gone)

    def test_neg_a_job_that_was_not_written_is_not_pressed(self):
        svc = self.started()
        self.ask(svc)
        with mock.patch.object(ls.face_proposals, "add", return_value=ls.face_proposals.Refused("full")):
            self.assertEqual(self.say(svc, "evet yaz"), ls._VOICE_FAILED)
        self.assertEqual((self.fake.calls, self.feed.listed()), ([], []))

    def test_neg_a_refused_press_says_its_own_words_and_keeps_the_row(self):
        for answer, reason in ((Refusal("dialog"), "dialog"), (RuntimeError("no"), "not_available")):
            svc = self.started(answer=answer)
            self.ask(svc)
            self.assertEqual(self.say(svc, "evet yaz"), ls._START_LISTED)
            self.assertIn(ls._START_TEXTS[reason], [r.text for r in svc.view(LOCAL_DEVICE).rows])
            self.assertEqual((self.fake.calls, self.feed.listed()), ([self.press()], ["raporu yaz"]))

    def test_it_uses_the_entry_of_the_start_button(self):
        for device in (None, self.OWN):  # both forms of this PC's own window
            svc = self.started()
            self.ask(svc, device=device)
            with mock.patch.object(svc, "_start_or_tap", wraps=svc._start_or_tap) as entry:
                self.assertEqual(self.say(svc, "evet yaz", device=device), ls._START_BEGUN)
                spoken = entry.call_args.args[0]
                self.assertIsInstance(svc.send({"name": "remaining_start", "item_id": self.press()[1]}), Command)
            self.assertEqual(entry.call_count, 2)
            self.assertEqual((spoken.name, spoken.item_id), ("remaining_start", self.press()[1]))
            self.assertEqual(entry.call_args.args[0].item_id, spoken.item_id)
            self.assertEqual(self.fake.calls, [self.press()] * 2)  # the same call as the button's own
            self.assertEqual((self.feed.listed(), self.jobs.stops), (["raporu yaz"], []))


class VoiceMeetTests(Case):
    """VOICEPICK1RL: the spoken yes, the plan card and the brain pick live in one service and never answer for each other."""

    say, chat, wired = VoiceCmdTests.say, VoiceCmdTests.chat, VoiceWireTests.wired

    def test_a_spoken_new_job_is_listed_and_never_started(self):
        fake = StartFake()
        svc = self.wired(ONE, starts=fake)
        self.assertIs(svc.can_start, True)
        self.say(svc, "yeni iş başlat")
        self.say(svc, "raporu yaz")
        self.assertEqual((self.feed.listed(), fake.calls), ([], []))
        self.assertEqual(self.say(svc, "evet yaz"), ls._START_LISTED)
        self.assertEqual((self.feed.listed(), fake.calls, self.brain.asked), (["raporu yaz"], [], []))

    def test_a_card_and_a_spoken_question_wait_for_their_own_yes(self):
        fake = StartFake()
        svc = self.wired(ONE, starts=fake)
        tap = {"name": "card_tap", "card_id": "card-1", "choice": "approve"}
        self.assertTrue(fake.show_card(start_card(1)))
        for yes in ("evet yaz", "evet düzelt", "evet durdur", "evet devam"):
            self.chat(svc, yes)  # only the card waits: a spoken yes is a plain turn and no tap
        self.assertEqual((fake.calls, svc.view().open_cards), ([], frozenset({"card-1"})))
        self.say(svc, "yeni iş başlat")
        self.say(svc, "raporu yaz")
        self.assertIsInstance(svc.send(tap), Command)  # the tap answers the card and leaves the spoken question
        self.assertEqual((fake.calls, self.feed.listed()), ([("tap", "card-1", "approve")], []))
        self.assertEqual(self.say(svc, "evet yaz"), ls._START_LISTED)
        self.say(svc, "işi düzelt")
        self.say(svc, "başlığı kısalt")
        self.assertIsInstance(svc.send(tap), Command)
        self.assertEqual((self.jobs.stops, self.feed.listed()), ([], ["raporu yaz"]))
        self.assertEqual(self.say(svc, "evet yaz"), ls._VOICE_NO_PENDING)  # the yes of a new job is none for a correction
        self.assertEqual((self.jobs.stops, self.feed.listed()), ([], ["raporu yaz"]))
        self.assertEqual(fake.calls, [("tap", "card-1", "approve")] * 2)
        self.assertEqual(svc.view().open_cards, frozenset({"card-1"}))

    def test_no_sentence_changes_the_brain_choice(self):
        saved = []
        svc = self.wired(ONE, brain_choice=lambda *a: saved.append(a) or a)
        for words in ("beyni opus yap", "modeli opus max yap", "brain_choice opus max", "opus max", "evet"):
            self.chat(svc, words)
        for ask, yes in (("yeni iş başlat", "evet yaz"), ("işi düzelt", "evet düzelt")):
            self.say(svc, ask)
            self.say(svc, "beyni opus max yap")  # the text of a row, no command
            self.say(svc, yes)
        self.assertEqual(self.feed.listed(), ["beyni opus max yap", "Düzeltme (j1): beyni opus max yap"])
        self.assertEqual(saved, [])
        self.assertIsInstance(svc.send({"name": "brain_choice", "family": "opus", "effort": "max"}), Command)
        self.assertEqual(saved, [("opus", "max")])  # only the command reaches the saver


class HoloFiles(Brain):
    """Every answer made the same files."""

    NAMES = ("a.md", "t.csv", "p.svg", "w.docx")

    def outputs_for(self, key):
        return self.NAMES if key.startswith("reply:") else ()


class HoloCardTests(Case):
    """E2WIRE1: the file of a shown answer as this window's card; every failure is a Refusal and no card."""

    def setUp(self):
        super().setUp()
        self.out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.out, ignore_errors=True)
        (self.out / "a.md").write_bytes("# Başlık\r\nmerhaba".encode())
        (self.out / "t.csv").write_bytes(b"\xef\xbb\xbfad,adet\nelma,3\n")
        (self.out / "p.svg").write_text("<svg/>", encoding="utf-8")
        (self.out / "w.docx").write_bytes(b"PK")
        self.calls = []

    def real(self, current, kind, name):
        self.calls.append((current, kind, name))
        return holo_view.open_view(current, kind, name, str(self.out))

    def card(self, opener):
        svc = self.service(HoloFiles(), holo_open=opener, out_root=str(self.out))
        svc.send(text("x"))
        self.assertTrue(until(lambda: "ok:x" in self.texts(svc)))
        self.entry = next(r for r in svc.view().rows if r.text == "ok:x").entry_id
        return svc

    def ask(self, svc, index=0, device=LOCAL_DEVICE):
        return svc.send({"name": "view_open", "entry_id": self.entry, "index": index}, device)

    def refused(self, reason, got, svc):
        self.assertEqual((Refusal(reason), None), (got, svc.view(LOCAL_DEVICE).holo))

    def test_neg_unknown_view_kind_still_refused(self):
        svc = self.card(self.real)
        self.refused("unknown_kind", self.ask(svc, 3), svc)
        self.assertEqual([(None, ".docx", "w.docx")], self.calls)

    def test_view_opens_from_answer(self):
        svc = self.card(self.real)
        self.assertIs(Command, type(self.ask(svc)))
        self.assertEqual({"kind": "text", "title": "a.md", "text": "# Başlık\nmerhaba"}, svc.view(LOCAL_DEVICE).holo)
        self.assertIs(Command, type(svc.send({"name": "view_close"})))
        self.assertIsNone(svc.view(LOCAL_DEVICE).holo)
        self.assertIs(Command, type(self.ask(svc, 1)))
        self.assertEqual({"kind": "table", "title": "t.csv", "text": "ad,adet\nelma,3\n"}, svc.view(LOCAL_DEVICE).holo)

    def test_neg_a_service_without_an_opener_has_no_card(self):
        svc = self.card(None)
        self.refused("not_available", self.ask(svc), svc)

    def test_neg_a_picture_is_never_shown_unchecked(self):
        svc = self.card(self.real)
        self.refused("picture_not_checked", self.ask(svc, 2), svc)

    def test_neg_a_raising_opener_or_a_missing_file_opens_nothing(self):
        def boom(*_a):
            raise RuntimeError("x")
        gone = str(self.out / "a.md")
        (self.out / "a.md").unlink()
        for opener, reason in ((boom, "unreadable"), (lambda *_a: None, "unreadable"),
                               (lambda *_a: SimpleNamespace(kind="text", path=gone), "not_available")):
            svc = self.card(opener)
            self.refused(reason, self.ask(svc), svc)

    def outside(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "a.md").write_text("outside", encoding="utf-8")
        return folder

    def test_neg_a_hard_link_to_a_file_outside_is_no_card(self):
        (self.out / "a.md").unlink()
        os.link(self.outside() / "a.md", self.out / "a.md")
        svc = self.card(self.real)
        self.refused("not_available", self.ask(svc), svc)
        self.assertEqual(1, len(self.calls))  # the opener let it through

    def test_neg_a_path_swapped_after_the_openers_check_is_no_card(self):
        import _winapi
        folder, moved = self.outside(), self.out.with_name(self.out.name + "-moved")
        self.addCleanup(shutil.rmtree, moved, ignore_errors=True)

        def hard_link():
            (self.out / "a.md").unlink()
            os.link(folder / "a.md", self.out / "a.md")

        def junction():
            self.out.rename(moved)
            _winapi.CreateJunction(str(folder), str(self.out))
            self.addCleanup(os.rmdir, self.out)
        for swap in (hard_link, junction):
            with self.subTest(swap.__name__):
                def opener(*asked, swap=swap):
                    got = self.real(*asked)
                    self.assertEqual("text", got.kind)
                    swap()
                    return got
                svc = self.card(opener)
                self.refused("not_available", self.ask(svc), svc)

    def test_neg_a_slow_open_never_puts_the_card_back(self):
        """F5: the slow one lost to a later open and close, or to a close alone; another device's close is not its."""
        for case, kept in (("open and close", False), ("open and forget", False), ("close", False), ("other device", True)):
            with self.subTest(case):
                inside, go, got = threading.Event(), threading.Event(), []

                def opener(current, kind, name):
                    if name == "a.md":
                        inside.set()
                        go.wait(10)
                    return self.real(current, kind, name)
                svc = self.card(opener)
                slow = threading.Thread(target=lambda: got.append(self.ask(svc)))
                slow.start()
                self.assertTrue(inside.wait(10))
                if case.startswith("open and"):
                    self.assertIs(Command, type(self.ask(svc, 1)))
                svc.forget(LOCAL_DEVICE) if "forget" in case else svc.send({"name": "view_close"}, "a" * 16 if kept else LOCAL_DEVICE)
                go.set()
                slow.join(20)
                self.assertEqual(kept, got != [Refusal("already_open")])
                self.assertEqual(kept, svc.view(LOCAL_DEVICE).holo is not None)

    def test_neg_a_path_that_is_not_text_is_not_opened(self):
        svc = self.card(lambda *_a: SimpleNamespace(kind="text", path=987654))
        with mock.patch("builtins.open", wraps=open) as opened:
            got = self.ask(svc)
        self.refused("unreadable", got, svc)
        self.assertEqual([], [c for c in opened.call_args_list if c.args[:1] == (987654,)])

    def test_neg_a_big_a_binary_and_an_empty_file_are_refused(self):
        cases = ((b"x" * (port.MAX_HOLO_CHARS + 1), "too_large"), (b"ab\xff\xfe", "not_text"), (b" \n\t", "empty"),
                 (b"", "empty"))
        for data, reason in cases:
            with self.subTest(reason):
                (self.out / "a.md").write_bytes(data)
                svc = self.card(self.real)
                self.refused(reason, self.ask(svc), svc)
        (self.out / "a.md").write_bytes(b"x" * port.MAX_HOLO_CHARS)
        svc = self.card(self.real)
        self.assertIs(Command, type(self.ask(svc)))

    def test_neg_a_second_card_is_refused_and_the_first_stays(self):
        svc = self.card(self.real)
        self.ask(svc)
        self.assertEqual(Refusal("already_open"), self.ask(svc, 1))
        self.assertEqual("a.md", svc.view(LOCAL_DEVICE).holo["title"])
        self.assertEqual(svc.view(LOCAL_DEVICE).holo, self.calls[-1][0])  # the opener was told of the open card

    def test_neg_two_opens_at_the_same_moment_leave_one_card(self):
        gate = threading.Barrier(2, timeout=10)

        def both(current, kind, name):  # both have read "no card open" before either writes
            gate.wait()
            return self.real(current, kind, name)
        svc, got = self.card(both), []
        threads = [threading.Thread(target=lambda i=i: got.append(self.ask(svc, i))) for i in (0, 1)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual([None, None], [current for current, _, _ in self.calls])
        self.assertEqual(1, got.count(Refusal("already_open")))
        won = next(g for g in got if type(g) is Command)
        self.assertEqual(HoloFiles.NAMES[won.index], svc.view(LOCAL_DEVICE).holo["title"])

    def test_neg_a_device_that_is_none_is_refused(self):
        svc = self.card(self.real)
        for name in ("view_open", "view_close"):
            ask = {"name": name, **({"entry_id": self.entry, "index": 0} if name == "view_open" else {})}
            for device in (5, "a b/../c", ["local"]):
                with self.subTest(name=name, device=device):
                    self.assertIs(Refusal, type(svc.send(ask, device)))
        self.assertEqual([], self.calls)
        self.assertIs(Command, type(self.ask(svc, 0, "")))  # no device is this PC
        self.assertEqual("a.md", svc.view(LOCAL_DEVICE).holo["title"])

    def test_the_card_is_only_in_the_window_that_opened_it(self):
        svc = self.card(self.real)
        self.ask(svc)
        self.assertIsNone(svc.view("a" * 16).holo)
        svc.send({"name": "view_close"}, "a" * 16)
        self.assertEqual("a.md", svc.view(LOCAL_DEVICE).holo["title"])

    def test_closing_with_no_card_open_is_no_error(self):
        svc = self.card(self.real)
        for _ in range(2):
            self.assertIs(Command, type(svc.send({"name": "view_close"})))
        self.assertIsNone(svc.view(LOCAL_DEVICE).holo)


class BrainChoiceTest(Case):
    """BRAINPICK3A: the brain pick goes to the host's saver; the view never changes."""

    PICK = Command("brain_choice", family="opus", effort="max")

    def ask_with(self, **kw):
        svc = self.service(**kw)
        before = svc.view()
        got = svc.send({"name": "brain_choice", "family": "opus", "effort": "max"}, device="0123456789abcdef")
        self.assertEqual(before, svc.view())
        return got

    def test_neg_no_saver_is_not_available(self):
        self.assertEqual(Refusal("not_available"), self.ask_with())

    def test_neg_a_raising_saver_is_save_failed(self):
        def boom(*_a):
            raise OSError("disk full")
        self.assertEqual(Refusal("save_failed"), self.ask_with(brain_choice=boom))

    def test_neg_a_saver_that_answers_no_pair_is_refused(self):
        for answer, reason in ((SimpleNamespace(reason="bad_effort"), "bad_effort"), (None, "save_failed")):
            with self.subTest(reason=reason):
                self.assertEqual(Refusal(reason), self.ask_with(brain_choice=lambda *_a, answer=answer: answer))

    def test_a_saved_pick_is_accepted_from_the_paired_window_id(self):
        saved = []
        got = self.ask_with(brain_choice=lambda *a: saved.append(a) or a)
        self.assertEqual((self.PICK, [("opus", "max")]), (got, saved))

    def test_neg_no_source_or_a_raising_one_is_no_pick(self):
        """BRAINPICK4: the window then draws no chip; nothing raises into it."""
        self.assertIsNone(self.service().brain_pick())
        for error in (OSError("disk"), ValueError("junk"), RecursionError()):
            with self.subTest(error=type(error).__name__):
                self.assertIsNone(self.service(brain_pick=mock.Mock(side_effect=error)).brain_pick())

    def test_the_pick_is_read_only_when_asked(self):
        """BRAINPICK4: neither the start nor a view reads it, so no timer of the window does."""
        got = {"family": "opus", "effort": "high", "menu": {"opus": ("low", "high")}}
        source = mock.Mock(return_value=got)
        svc = self.service(brain_pick=source)
        before = svc.view()
        self.assertEqual(before, svc.view())
        source.assert_not_called()
        self.assertEqual(got, svc.brain_pick())
        source.assert_called_once_with()
        self.assertEqual(before, svc.view())


def old_refeed_turns(lines, entry, screen, same=None):
    """LONGFAST1: _refeed_turns as it was before (oldest first, every text screened), kept as the reference."""
    turns = []
    for line in sorted(lines.values(), key=lambda x: (x.time, x.key)):
        if not line.key.startswith("in:pc:") or line.key == entry:
            continue
        ask = lines.get("in:pc:" + line.text) if line.kind == "retry" else line
        reply = lines.get("reply:" + line.key[6:])
        if ask is None or ask.kind != "text" or reply is None or reply.kind != "reply" or reply.text == ls.DORA_NOTE:
            continue
        if same is not None and same(ask.key) is not True:
            continue
        for role, said in (("user", ask.text), ("jarvis", reply.text)):
            if type(said) is str and said.strip() and said != ls.DORA_NOTE and screen(said) is True:
                turns.append({"focus": ls.REFEED_FOCUS, "role": role, "text": said})
    return turns


def old_trim(turns, utterance, budget):
    """LONGFAST1: the packet's old way: drawn whole, the oldest turn dropped, drawn again until it fits."""
    turns = [(t["role"], talk_packet._clean(t["text"])) for t in turns]
    while True:
        drawn = talk_packet._render("", "", [], turns, talk_packet._clean(utterance), [])
        if len(drawn) <= budget:
            return drawn
        if not turns:
            return "refused"
        turns = turns[1:]


DORA_WORD = dora_screen.load_deny()[2][0][0]


def log_of(rows):
    return {key: LogLine(key=key, kind=kind, text=text, time=n) for n, (key, kind, text) in enumerate(rows, 1)}


def talk_of(pairs):
    """[(question, answer)] as log rows: in:pc:1, reply:1, in:pc:2, ..."""
    return [row for n, (ask, said) in enumerate(pairs, 1)
            for row in ((f"in:pc:{n}", "text", ask), (f"reply:{n}", "reply", said))]


class LongTopicPacketTests(unittest.TestCase):
    """LONGFAST1 F1: a long topic is read from its newest turn back and the brain still gets the same packet."""

    BUDGET = 900
    NOW = "simdi ne yapalim"

    def setUp(self):
        self.screen = ls._PortBrain(BrainPort(lambda *a: (0, b"", "s", False), lambda *_: ("brain",), object(), {},
                                              Tick().now, 30.0, 1000)).screen

    def cases(self):
        short = talk_of([(f"soru {i}", f"cevap {i}") for i in range(3)])
        long = talk_of([(f"soru {i} " + "x" * (i % 37), f"cevap {i}\n" + "y" * (i % 53)) for i in range(50)])
        dora = talk_of([(f"soru {i}" + (f" {DORA_WORD}" if i % 5 == 0 else ""),
                         f"cevap {i}" + (f" {DORA_WORD}" if i % 7 == 0 else "")) for i in range(60)])
        retries = []
        for i in range(1, 41):
            retries += [(f"in:pc:{i}", "text", f"soru {i}"), (f"reply:{i}", "failed" if i % 3 == 0 else "reply", "c" * i)]
            if i % 3 == 0:
                retries += [(f"in:pc:{100 + i}", "retry", str(i)), (f"reply:{100 + i}", "reply", f"yeniden {i}")]
        odd = talk_of([("a\r\nb\x07" + "\t" * i, " \n" if i % 4 == 0 else "satir\r\n" * (i % 6 + 1)) for i in range(50)])
        odd += [("in:pc:900", "retry", "yok"), ("reply:900", "reply", "x"), ("in:pc:901", "refused", "r"),
                ("in:pc:902", "text", ls.DORA_NOTE), ("reply:902", "reply", ls.DORA_NOTE), ("note:903", "note", "n"),
                ("in:pc:904", "text", "cevapsiz")]
        yield "none", [], None
        yield "short", short, None
        yield "long", long, None
        yield "dora", dora, None
        yield "retry", retries, None
        yield "topics", long, lambda key: int(key[6:]) % 3 == 0
        yield "topic unknown", long, lambda key: None
        yield "tiny", talk_of([("a", "b")] * 60), None
        yield "odd", odd, None
        yield "one huge newest", long + [("in:pc:990", "text", "z" * 5000), ("reply:990", "reply", "son")], None
        yield "one huge oldest", talk_of([("z" * 5000, "ilk")] + [("s", "c")] * 4), None

    def both(self, rows, same, budget):
        lines = log_of(rows + [("in:pc:999", "text", self.NOW)])
        with mock.patch.object(ls, "REFEED_BUDGET_CHARS", budget):
            try:
                new = ls._refeed(lines, "in:pc:999", self.NOW, self.screen, same=same)
            except ls._BrainFailed as exc:
                self.assertEqual(exc.code, "bad_packet")
                new = "refused"
        old = old_refeed_turns(lines, "in:pc:999", self.screen, same)
        return new, old_trim(old, self.NOW, budget) if old else self.NOW, len(old)

    def test_neg_the_packet_is_the_same_as_before_in_every_case(self):
        cut = 0
        for name, rows, same in self.cases():
            for budget in (*range(self.BUDGET, self.BUDGET + 45), 60, 5200, 150_000):
                new, old, fed = self.both(rows, same, budget)
                self.assertTrue(new == old, f"{name} at {budget}: {len(new)} and {len(old)} characters")
                cut += fed > 0 and new.count("\nuser:\n") + new.count("\njarvis:\n") < fed
        self.assertGreater(cut, 100)  # the comparison did meet the cap, not only packets that hold everything

    def test_neg_a_screened_text_is_never_fed(self):
        for where in ("ask", "said"):
            for at in (0, 11):
                pairs = [[f"soru {i}", f"cevap {i}"] for i in range(12)]
                pairs[at][where == "said"] += " " + DORA_WORD
                packet = ls._refeed(log_of(talk_of(pairs) + [("in:pc:999", "text", self.NOW)]), "in:pc:999", self.NOW,
                                    self.screen)
                with self.subTest(where=where, at=at):
                    self.assertNotIn(DORA_WORD, packet)
                    self.assertIn(f"cevap {at}" if where == "ask" else f"soru {at}", packet)  # its other half stays
        rows = [("in:pc:1", "text", f"bir {DORA_WORD}"), ("reply:1", "failed", "x"), ("in:pc:2", "retry", "1"),
                ("reply:2", "reply", "iki"), ("in:pc:999", "text", self.NOW)]
        packet = ls._refeed(log_of(rows), "in:pc:999", self.NOW, self.screen)
        self.assertNotIn(DORA_WORD, packet)
        self.assertIn("iki", packet)

    def test_a_full_packet_ends_the_walk(self):
        lines = log_of(talk_of([(f"soru {i}", f"cevap {i}") for i in range(2000)]))
        seen = []
        with mock.patch.object(ls, "REFEED_BUDGET_CHARS", self.BUDGET):
            turns = ls._refeed_turns(lines, None, lambda said: seen.append(said) or True)
        self.assertLess(len(seen), 200)
        self.assertEqual(turns[-1]["text"], "cevap 1999")
        self.assertEqual(turns, old_refeed_turns(lines, None, lambda said: True)[-len(turns):])


class IdleRuleTests(Case):
    """LONGFAST1: a publish builds the view only when something it shows changed; no change waits for another one."""

    MODEL = {"turns": [{"id": "1", "kind": "text", "state": "reply", "text": "soru 1", "reply": "cevap 1"},
                       {"id": "2", "kind": "text", "state": "failed", "text": "soru 2",
                        "reply": None}]}
    ALERT = {"id": "a1", "tier": "A", "text": "Kapi acik", "step": "toast"}

    def setUp(self):
        self.enterContext(mock.patch.object(ls, "IDLE_SECONDS", 3600.0))  # the worker parks: only this test publishes
        self.model = self.MODEL
        self.phone, self.alert, self.sent = [True], [None], {}
        self.jobs, self.starts = VoiceJobs(("j1", "Rapor", "running", True)), StartFake()

    def parked(self, **kw):
        index = SimpleNamespace(for_entry=lambda entry: self.sent.get(entry, ()), pending=lambda device: ())
        svc = self.service(phone=lambda aid: None, phone_ready=lambda: self.phone[0], jobs=self.jobs, starts=self.starts,
                           attention=SimpleNamespace(shown=lambda: self.alert[0], seen=lambda _id: True, command=lambda: None),
                           **{"attachments": index, **kw})
        self.assertTrue(until(lambda: svc.counters()["steps"] >= 1))
        self.tick(svc)
        return svc

    def tick(self, svc, build=None):
        """One publish of an equal model (the core makes a new one each second); how often the view was built."""
        with mock.patch.object(ls, "present", side_effect=build or ls.present) as made:
            svc._publish(json.loads(json.dumps(self.model)))
        return made.call_count

    def test_neg_a_change_is_never_missed_by_the_idle_rule(self):
        now = [1000.0]
        svc = self.parked(warm=ls.WarmState(lambda: now[0]))
        svc._voice_rows = [{"id": "voice:1", "kind": "text", "after": "in:pc:1", "who": "system", "text": "Ses"}]
        svc._card_lines = {"card-1": {"id": "voice:2", "kind": "text", "after": "in:pc:1", "who": "system", "text": "Is"}}
        self.tick(svc)

        def turns(*more):
            self.model = {"turns": [*self.MODEL["turns"], *more]}

        def put(name, value):
            return lambda: setattr(svc, name, value)

        order = lambda: [row.entry_id for row in svc.view().rows]  # noqa: E731
        changes = (
            ("model", lambda: turns({"id": "3", "kind": "text", "state": "reply", "text": "soru 3", "reply": "c"}), order),
            ("fail code", lambda: svc._fail_codes.update({"in:pc:2": "timeout"}), lambda: self.texts(svc)),
            ("busy", put("_busy", True), lambda: svc.view().ring),
            ("waiting", lambda: svc._queued.update({"in:pc:8", "in:pc:9"}), lambda: svc.view().waiting),
            ("alert", lambda: self.alert.__setitem__(0, self.ALERT), lambda: svc.view().alert),
            ("alert step", lambda: self.alert.__setitem__(0, {**self.ALERT, "step": "ring"}), lambda: svc.view().alert),
            ("alert closed", lambda: self.alert.__setitem__(0, None), lambda: svc.view().alert),
            ("phone", lambda: self.phone.__setitem__(0, False), lambda: svc.view().phone_ready),
            ("phone again", lambda: self.phone.__setitem__(0, True), lambda: svc.view().phone_ready),
            ("sent file", lambda: self.sent.update({"in:pc:1": (Sent("in:pc:1"),)}),
             lambda: [len(row.chips) for row in svc.view().rows]),
            ("voice row moved in place", lambda: svc._voice_rows[0].update(after="in:pc:3"), order),
            ("card line moved in place", lambda: svc._card_lines["card-1"].update(after="in:pc:3"), order),
            ("card", put("_cards", [{**start_card(1), "id": "card:card-1", "after": "voice:2", "reply_to": "voice:2"}]), order),
            ("card state in place", lambda: svc._cards[0].update(state="DENIED"),
             lambda: [(row.text, row.label, row.buttons) for row in svc.view().rows]),
            ("job", lambda: self.jobs.rows.__setitem__(0, ("j1", "Rapor", "stop_failed", True)), lambda: svc.view().jobs),
            ("waiting job", lambda: setattr(self.starts, "rows", ((START_ID, "Sirada", 5),)), lambda: svc.view().jobs),
            ("mode", put("_mode", "sesli" if svc.view().mode == "yazili" else "yazili"), lambda: svc.view().mode),
            ("window", put("_window", "large"), lambda: svc.view().window),
            ("detail", put("_detail", (detail_row(),)), lambda: svc.view().job_detail),
            ("pane", put("_pane", START_PANE), lambda: panes(svc.view())),
            ("warm", lambda: svc._warm.on("Tarif"), lambda: svc.view().warm),  # E1WIRE2RL2
            ("warm minutes", lambda: now.__setitem__(0, now[0] + 120), lambda: svc.view().warm),
            ("warm off", svc._warm.off, lambda: svc.view().warm),
            ("link", svc._stop.set, lambda: svc.view().link),
        )
        for name, change, probe in changes:
            with self.subTest(name):
                self.assertEqual(self.tick(svc), 0)
                before = probe()
                change()
                self.assertEqual(self.tick(svc), 1)
                self.assertNotEqual(probe(), before)

    def test_a_change_during_a_build_is_seen_at_the_next_publish(self):
        svc, real = self.parked(), ls.present

        def slow(*args, **kw):
            made = real(*args, **kw)
            self.phone[0] = False  # after the build has read it
            return made

        self.model = {"turns": self.MODEL["turns"][:1]}
        self.assertEqual(self.tick(svc, slow), 1)
        self.assertEqual(self.tick(svc), 1)
        self.assertIs(svc.view().phone_ready, False)
        self.assertEqual(self.tick(svc), 0)

    def test_a_refused_build_is_tried_again(self):
        svc = self.parked()
        self.model = {"turns": self.MODEL["turns"][:1]}
        self.assertEqual(self.tick(svc, lambda *a, **k: Refusal("bad_view")), 1)
        self.assertEqual(self.tick(svc), 1)
        self.assertEqual(self.texts(svc)[:1], ["soru 1"])
        self.assertEqual(self.tick(svc), 0)

    def test_an_index_that_raises_or_is_absent_keeps_the_chat(self):
        broken = SimpleNamespace(for_entry=mock.Mock(side_effect=RuntimeError("x")), pending=lambda device: ())
        for index in (broken, None):
            svc = self.parked(attachments=index)
            self.model = {"turns": self.MODEL["turns"][:1]}
            self.tick(svc)
            self.assertIn("soru 1", [row.text for row in svc._view.rows])
            self.assertEqual(self.tick(svc), 0)
            self.model = self.MODEL

    def test_the_index_is_asked_for_the_users_rows_only(self):
        index = SimpleNamespace(for_entry=mock.Mock(return_value=()), pending=lambda device: ())
        svc = self.parked(attachments=index)
        self.assertEqual(self.tick(svc), 0)
        self.assertEqual({call.args[0] for call in index.for_entry.call_args_list}, {"in:pc:1", "in:pc:2"})

    def test_a_window_is_drawn_at_every_publish(self):
        drawn = []
        svc = self.parked(view=SimpleNamespace(show=drawn.append))
        del drawn[:]
        self.assertEqual([self.tick(svc), self.tick(svc)], [0, 0])
        self.assertEqual(len(drawn), 2)  # a window that missed a draw gets the next one


class TopicSnapshotTests(Case):
    """LONGFAST1: a pass over the log asks one snapshot; a store without one, or one that raises, is still safe."""

    def reader(self, store):
        svc = self.service()
        svc._focus = store
        return svc._turn_topics()

    def test_a_pass_asks_one_snapshot(self):
        store = SimpleNamespace(topic_of=mock.Mock(return_value="bir"), turn_topics=mock.Mock(return_value=lambda key: "iki"))
        read = self.reader(store)
        store.topic_of.reset_mock()
        store.turn_topics.reset_mock()
        read_all = [read(f"in:pc:{i}") for i in range(5)]
        self.assertEqual(read_all, ["iki"] * 5)
        store.topic_of.assert_not_called()
        store.turn_topics.assert_not_called()

    def test_a_store_without_a_snapshot_works_and_a_raising_one_knows_no_topic(self):
        only = SimpleNamespace(topic_of=lambda key: "bir")
        self.assertEqual(self.reader(only)("in:pc:1"), "bir")
        bad = SimpleNamespace(topic_of=lambda key: "bir", turn_topics=mock.Mock(side_effect=OSError("x")))
        self.assertIsNone(self.reader(bad)("in:pc:1"))


class PageStepTests(Case):
    """LONGFAST1 F2: a step is what the window shows, so every row stands on some page."""

    def walk(self, size, rows, voice=()):
        self.enterContext(mock.patch.object(ls, "IDLE_SECONDS", 3600.0))
        svc = self.service()
        self.assertTrue(until(lambda: svc.counters()["steps"] >= 1))
        svc._voice_rows = [{"id": f"voice:{i}", "kind": "text", "after": after, "who": "system", "text": f"ses {i}"}
                           for i, after in enumerate(voice)]
        svc._window = size
        svc._publish({"turns": [{"id": f"t{i}", "kind": "text", "state": "reply", "text": f"soru {i}", "reply": f"cevap {i}"}
                                for i in range(rows)]})
        every = {e["id"] for e in svc._all_entries()}
        shown = max(1, ls.WINDOW_ROWS[size])
        seen, last = set(), None
        while last != (last := svc._ends.get(LOCAL_DEVICE)) or not seen:
            seen |= {row.entry_id for row in svc.view(LOCAL_DEVICE).rows[-shown:]}
            svc._page(Command("show_older"), LOCAL_DEVICE)
        return svc, every, seen

    def test_every_row_is_on_a_page_with_voice_rows_at_a_border(self):
        for voice in ((), *([f"in:pc:t{at}"] * 6 for at in (228, 233, 234, 235, 236, 249))):
            with self.subTest(voice=voice[:1]):
                svc, every, seen = self.walk("small", 250, voice)
                self.assertEqual([e["id"] for e in svc._all_entries()].index("voice:0") if voice else 0,
                                 int(voice[0][7:]) * 2 + 1 if voice else 0)  # they stand inside the record
                self.assertEqual(sorted(every - seen), [])
                self.assertLess(len(svc.view(LOCAL_DEVICE).rows), len(every))
                svc._page(Command("show_newest"), LOCAL_DEVICE)  # one press back to today
                self.assertEqual(svc.view(LOCAL_DEVICE).newer, 0)

    def test_voice_rows_up_to_the_page_end_do_not_stop_the_way_back(self):
        svc, every, seen = self.walk("small", 15, ["in:pc:t14"] * 6)  # nothing but voice rows to stop short at
        self.assertEqual(sorted(every - seen), [])
        self.assertEqual(svc._ends[LOCAL_DEVICE], "in:pc:t14")

    def test_a_large_window_steps_by_page_rows_and_ends_before_voice_rows(self):
        for voice, end in (((), "reply:t199"), (["in:pc:t201"] * 6, "in:pc:t201")):
            with self.subTest(end=end):
                svc, every, seen = self.walk("large", 250, voice)
                self.assertEqual(sorted(every - seen), [])
                svc._page(Command("show_newest"), LOCAL_DEVICE)
                svc._page(Command("show_older"), LOCAL_DEVICE)
                self.assertEqual(svc._ends[LOCAL_DEVICE], end)  # its pages overlap: PAGE_ROWS back, then as before


A_ID, B_ID = "a" * 32, "b" * 32


def once(value, send_id=A_ID):
    return {"name": "send_text", "text": value, "send_id": send_id}


class GateInbox(Inbox):
    """An inbox whose put waits for the gate, so that a second press can come between the claim and the act."""

    def __init__(self, gate):
        super().__init__()
        self.gate, self.puts = gate, []

    def put(self, item):
        self.puts.append(item["text"])
        self.gate.wait(30)
        return super().put(item)


class SendOnceTests(Case):
    """NITROONCE1: one send id starts one turn per device; the memory of ids is bounded and in memory only."""

    def press(self, svc, many, value="soru", device="0123456789abcdef"):
        got, lock = [], threading.Lock()

        def one():
            result = svc.send(once(value), device=device)
            with lock:
                got.append(result)

        threads = [threading.Thread(target=one, daemon=True) for _ in range(many)]
        for thread in threads:
            thread.start()
        return threads, got

    def test_neg_the_same_id_never_starts_a_second_turn(self):
        for device in ("", LOCAL_DEVICE, "0123456789abcdef"):
            with self.subTest(device=device):
                brain = Brain()
                svc = self.service(brain)
                first = svc.send(once("soru"), device=device)
                self.assertRegex(first.entry_id, r"^in:pc:[A-Za-z0-9_.-]+$")
                self.assertTrue(until(lambda: "ok:soru" in self.texts(svc)))
                for _ in range(3):
                    self.assertEqual(svc.send(once("soru"), device=device), first)
                self.assertIs(type(svc.send(once("son", B_ID), device=device)), Command)
                self.assertTrue(until(lambda: "ok:son" in self.texts(svc)))
                self.assertEqual(brain.asked, ["soru", "son"])

    def test_neg_the_same_id_with_another_text_is_refused(self):
        brain = Brain()
        svc = self.service(brain)
        first = svc.send(once("soru"))
        for other in ("soru ", "Soru", "x"):
            self.assertEqual(svc.send(once(other)), Refusal("send_id_used"))
        self.assertEqual(svc.counters()["refusals"], 3)
        self.assertEqual(svc.send(once("soru")), first)  # the refusals changed nothing about the claim
        self.assertTrue(until(lambda: "ok:soru" in self.texts(svc)))
        self.assertEqual(brain.asked, ["soru"])

    def test_neg_two_presses_at_once_start_one_turn(self):
        gate = threading.Event()
        inbox, brain = GateInbox(gate), Brain()
        svc = self.service(brain, inbox=inbox)
        self.unblock(gate)
        with mock.patch.object(ls, "SEND_WAIT", 30):
            threads, got = self.press(svc, 6)
            self.assertTrue(until(lambda: inbox.puts))  # one is in the act, the others are behind the claim
            gate.set()
            for thread in threads:
                thread.join(30)
        self.assertEqual(len(got), 6)
        self.assertEqual({(type(r), r.entry_id) for r in got}, {(Command, got[0].entry_id)})
        self.assertEqual(inbox.puts, ["soru"])
        self.assertTrue(until(lambda: "ok:soru" in self.texts(svc)))
        self.assertEqual(brain.asked, ["soru"])

    def test_neg_a_press_while_the_first_is_still_acting_is_told_busy_and_starts_nothing(self):
        gate = threading.Event()
        inbox = GateInbox(gate)
        svc = self.service(inbox=inbox)
        self.unblock(gate)
        with mock.patch.object(ls, "SEND_WAIT", 0):
            threads, got = self.press(svc, 1)
            self.assertTrue(until(lambda: inbox.puts))
            self.assertEqual(svc.send(once("soru"), device="0123456789abcdef"), Refusal("busy"))
            gate.set()
            threads[0].join(30)
        self.assertEqual(svc.send(once("soru"), device="0123456789abcdef"), got[0])
        self.assertEqual(inbox.puts, ["soru"])

    def test_neg_another_device_cannot_use_the_id(self):
        brain = Brain()
        svc = self.service(brain)
        mine = svc.send(once("soru"), device="0123456789abcdef")
        other = svc.send(once("soru"), device="fedcba9876543210")  # its own claim: never the other one's answer
        here = svc.send(once("baska"), device=LOCAL_DEVICE)  # and no word that the id is in use elsewhere
        self.assertEqual([type(r) for r in (mine, other, here)], [Command] * 3)
        self.assertEqual(len({mine.entry_id, other.entry_id, here.entry_id}), 3)
        self.assertEqual(svc.send(once("soru"), device="0123456789abcdef"), mine)
        self.assertTrue(until(lambda: len(brain.asked) == 3))
        for bad in ("dev-a", "0123456789ABCDEF", "x" * 16, 7, ["0123456789abcdef"]):
            with self.subTest(bad=bad):
                self.assertEqual(svc.send(once("soru"), device=bad), Refusal("bad_device"))
        self.assertEqual(sorted(svc._claims), ["0123456789abcdef", "fedcba9876543210", LOCAL_DEVICE])
        self.assertEqual(sorted(brain.asked), ["baska", "soru", "soru"])

    def test_an_inbox_that_raises_after_it_took_the_text_keeps_the_claim(self):
        class Late(Inbox):
            puts = 0

            def put(self, item):
                self.puts += 1
                super().put(item)
                raise RuntimeError("secret port text")

        inbox = Late()
        svc = self.service(inbox=inbox)
        for _ in range(3):
            self.assertEqual(svc.send(once("soru")), Refusal("inbox_unavailable"))
        self.assertEqual(inbox.puts, 1)

    def test_an_act_that_raises_keeps_the_claim_and_the_second_press_is_told_so(self):
        svc = self.service()
        real, acts = svc._send_text, []

        def act(command, device):
            acts.append(command.text)
            real(command, device)
            raise RuntimeError("after the act")

        svc._send_text = act
        with self.assertRaises(RuntimeError):
            svc.send(once("soru"))
        with mock.patch.object(ls, "SEND_WAIT", 0):
            self.assertEqual(svc.send(once("soru")), Refusal("outcome_unknown"))
        self.assertEqual(acts, ["soru"])

    def test_a_refused_send_gives_its_id_back(self):
        svc = self.service()
        real = svc._send_text
        svc._send_text = lambda command, device: svc._refuse(Refusal("busy"))
        self.assertEqual(svc.send(once("soru")), Refusal("busy"))
        self.assertEqual(svc._claims, {LOCAL_DEVICE: {}})
        svc._send_text = real
        self.assertIs(type(svc.send(once("soru"))), Command)

    def test_the_memory_of_ids_is_bounded_per_device_and_forgets_only_an_answered_one(self):
        gate = threading.Event()
        inbox = GateInbox(gate)
        svc = self.service(inbox=inbox)
        self.unblock(gate)
        ids = ["%032x" % n for n in range(5)]
        with mock.patch.object(ls, "SEND_IDS", 2), mock.patch.object(ls, "SEND_WAIT", 0):
            svc._voice = lambda command, device: Command("send_text", text=command.text)  # answered at once
            for one in ids[:3]:
                self.assertIs(type(svc.send(once("x", one))), Command)
            self.assertEqual(list(svc._claims[LOCAL_DEVICE]), ids[1:3])  # the oldest answered one went
            self.assertIs(type(svc.send(once("x", ids[0]), device="0123456789abcdef")), Command)
            self.assertEqual(len(svc._claims[LOCAL_DEVICE]), 2)  # another device takes no place here
            for claim in svc._claims[LOCAL_DEVICE].values():
                claim.done.clear()
            self.assertEqual(svc.send(once("x", ids[3])), Refusal("busy"))  # none may be forgotten
            self.assertEqual(list(svc._claims[LOCAL_DEVICE]), ids[1:3])
            svc._claims[LOCAL_DEVICE][ids[2]].done.set()
            self.assertIs(type(svc.send(once("x", ids[3]))), Command)
            self.assertEqual(list(svc._claims[LOCAL_DEVICE]), [ids[1], ids[3]])  # the unanswered one stays
        self.assertEqual(ls.SEND_IDS, 64)

    def test_a_removed_device_takes_its_ids_with_it(self):
        svc = self.service()
        svc.send(once("soru"), device="0123456789abcdef")
        self.assertIn("0123456789abcdef", svc.devices())
        svc.forget("0123456789abcdef")
        self.assertNotIn("0123456789abcdef", svc.devices())
        self.assertEqual(svc._claims, {})

    def test_neg_a_removal_keeps_a_claim_that_is_still_being_answered(self):  # NITROONCE1FIX, CDX F3
        gate = threading.Event()
        inbox, brain = GateInbox(gate), Brain()
        svc = self.service(brain, inbox=inbox)
        self.unblock(gate)
        device = "0123456789abcdef"
        gate.set()
        self.assertIs(type(svc.send(once("eski", B_ID), device=device)), Command)
        gate.clear()
        with mock.patch.object(ls, "SEND_WAIT", 30):
            threads, got = self.press(svc, 1, device=device)
            self.assertTrue(until(lambda: inbox.puts[1:]))  # the first press is in the act
            svc.forget(device)  # the device is removed between the two presses
            self.assertEqual(list(svc._claims[device]), [A_ID])  # the answered one went, the running one stays
            more, again = self.press(svc, 1, device=device)
            gate.set()
            for thread in threads + more:
                thread.join(30)
        self.assertEqual((len(got), got), (1, again))
        self.assertEqual(inbox.puts, ["eski", "soru"])
        self.assertTrue(until(lambda: "ok:soru" in self.texts(svc)))
        self.assertEqual(brain.asked, ["eski", "soru"])

    def test_the_view_tells_each_device_only_the_ids_it_was_answered_for(self):  # NITROONCE1FIX, CDX F1
        svc = self.service()
        nitro, other = "0123456789abcdef", "fedcba9876543210"
        self.assertIsNone(svc.view().sent_ids)  # the common view tells none
        self.assertEqual((svc.view(nitro).sent_ids, svc.view(LOCAL_DEVICE).sent_ids), ((), ()))
        SENT_IDS = port.SENT_IDS
        ids = ["%032x" % n for n in range(SENT_IDS + 2)]
        for one in ids:
            self.assertIs(type(svc.send(once("x" + one[-2:], one), device=nitro)), Command)
            self.assertTrue(until(lambda: "ok:x" + one[-2:] in self.texts(svc)))
        self.assertIs(type(svc.send(once("yerel"))), Command)
        self.assertTrue(until(lambda: "ok:yerel" in self.texts(svc)))
        self.assertEqual(svc.view(nitro).sent_ids, tuple(ids[-SENT_IDS:]))  # bounded, the newest last
        self.assertEqual(svc.view(LOCAL_DEVICE).sent_ids, (A_ID,))
        self.assertEqual(svc.view(other).sent_ids, ())
        self.assertIsNone(svc.view().sent_ids)
        self.assertEqual(svc.send(once("baska", ids[-1]), device=nitro), Refusal("send_id_used"))
        self.assertEqual(svc.send(text("kimliksiz"), device=other).send_id, "")
        self.assertEqual((svc.view(nitro).sent_ids, svc.view(other).sent_ids), (tuple(ids[-SENT_IDS:]), ()))
        self.assertEqual(svc.view("dev-a"), Refusal("bad_device"))

    def test_neg_an_id_that_was_refused_or_is_not_answered_yet_is_not_told(self):  # NITROONCE1FIX, CDX F1
        gate = threading.Event()
        inbox = GateInbox(gate)
        svc = self.service(inbox=inbox)
        self.unblock(gate)
        real = svc._send_text
        svc._send_text = lambda command, device: svc._refuse(Refusal("busy"))
        self.assertEqual(svc.send(once("soru")), Refusal("busy"))
        self.assertEqual(svc.view(LOCAL_DEVICE).sent_ids, ())
        svc._send_text = real
        with mock.patch.object(ls, "SEND_WAIT", 30):
            threads, got = self.press(svc, 4, device=LOCAL_DEVICE)
            self.assertTrue(until(lambda: inbox.puts))
            for _ in range(50):  # a view read beside the running send (CK10): the id is not there before the answer
                self.assertEqual(svc.view(LOCAL_DEVICE).sent_ids, ())
            gate.set()
            for thread in threads:
                thread.join(30)
        self.assertEqual({type(r) for r in got}, {Command})
        self.assertEqual(svc.view(LOCAL_DEVICE).sent_ids, (A_ID,))
        self.assertEqual(inbox.puts, ["soru"])

    def test_a_send_without_an_id_is_handled_as_before(self):
        brain = Brain()
        svc = self.service(brain)
        got = [svc.send(text("soru")) for _ in range(2)]
        self.assertNotEqual(got[0].entry_id, got[1].entry_id)
        self.assertTrue(until(lambda: len(brain.asked) == 2))
        self.assertEqual(svc._claims, {})


class AsPictureTests(Case):
    """ASIMAGE2: the row of a reply says whether the message it answers asked for a picture."""

    ASK = "tabloyu resim olarak ver"

    @staticmethod
    def turn(ident, said, kind="text", state="reply", reply="cevap"):
        return {"id": ident, "kind": kind, "text": said, "state": state, "reply": reply}

    def flagged(self, *turns, held=()):
        return [e["id"] for e in ls._entries({"held": list(held), "turns": list(turns)}) if e.get("as_picture")]

    def test_the_flag_reaches_only_the_reply_to_that_message(self):
        svc = self.service()
        for said in ("merhaba", self.ASK, "tabloyu ver"):
            svc.send(text(said))
            self.assertTrue(until(lambda said=said: "ok:" + said in " ".join(self.texts(svc))))
        rows = svc.view().rows
        self.assertEqual([(r.who, r.as_picture) for r in rows],
                         [("Salih", False), ("JARVIS", False), ("Salih", False), ("JARVIS", True),
                          ("Salih", False), ("JARVIS", False)])

    def test_a_retry_answers_the_message_it_asks_again(self):
        self.assertEqual(self.flagged(self.turn("a", self.ASK, state="failed"), self.turn("b", "merhaba"),
                                      self.turn("c", "a", kind="retry"), self.turn("d", "b", kind="retry")),
                         ["reply:c"])   # "a" failed: a row of the system is never a picture

    def test_neg_a_question_that_is_not_known_decides_nothing(self):
        self.assertEqual(self.flagged(self.turn("c", "gone", kind="retry"), self.turn("d", self.ASK, kind="retry")), [])


class WarmStateTests(unittest.TestCase):
    """E1WIRE2: the one warm-session state of a service over an injected clock."""

    def setUp(self):
        self.now = 1000.0
        self.warm = ls.WarmState(lambda: self.now)

    def turn(self, chat="a", session="s1", keys=("k",), ok=True):
        number, _held, _closed = self.warm.begin(chat)
        return self.warm.finish(chat, number, ok, session if ok else "", keys)

    def test_neg_a_turn_is_outside_the_session_while_warm_is_off(self):
        self.assertEqual(self.warm.begin("a"), (0, "", False))
        self.assertFalse(self.warm.off())
        self.assertIsNone(self.warm.field())
        self.assertFalse(self.warm.is_open())

    def test_neg_an_unknown_topic_opens_nothing_and_its_turn_closes_warm(self):
        self.assertFalse(self.warm.on(None))
        self.assertFalse(self.warm.hold(None, 5))
        self.assertFalse(self.warm.is_open())
        self.assertTrue(self.warm.on("a"))
        self.assertEqual(self.warm.begin(None), (0, "", True))
        self.assertFalse(self.warm.is_open())

    def test_neg_a_refused_hold_changes_nothing(self):
        """E1WIRE2RL F3: minutes the state refuses neither open warm nor move or end what is open."""
        for minutes in (0, -1, True, "5", None, 2.5):
            for open_in in (None, "a", "b"):
                with self.subTest(minutes=minutes, open_in=open_in):
                    self.setUp()
                    if open_in is not None:
                        self.warm.on(open_in)
                        self.turn(open_in)
                    self.now += 60
                    before = self.warm._state
                    self.assertFalse(self.warm.hold("a", minutes))
                    self.assertEqual(self.warm._state, before)
                    self.assertEqual(self.warm.kept(), "" if open_in is None else "s1")

    def test_neg_the_minutes_told_end_when_the_session_really_ends(self):
        """E1WIRE2RL F4: the field's number, rounded up, is the moment the tick closes: silence or the safety time."""
        for held, answered, minutes in ((None, 0, 20), (1, 0, 20), (5, 0, 20), (25, 0, 30), (200, 0, 30),
                                        (None, 1500, 5), (25, 1500, 5), (None, 600, 20)):
            with self.subTest(held=held, answered=answered):
                self.setUp()
                self.warm.on("a")
                number, _held, _closed = self.warm.begin("a")
                self.now += answered
                self.warm.finish("a", number, True, "s1", ("k",))
                if held is not None and answered == 0:
                    self.assertTrue(self.warm.hold("a", held))
                self.assertEqual(self.warm.field(), {"on": True, "minutes": minutes})
                end = self.now + 60 * minutes
                self.now = end - 1
                self.assertFalse(self.warm.tick(False))
                self.now = end
                self.assertTrue(self.warm.tick(False))
                self.assertIsNone(self.warm.field())

    def test_neg_a_running_turn_names_no_record_to_keep(self):
        """E1WIRE2RL F8: its id may still be new, so the close waits for the end of the turn."""
        self.assertEqual(self.warm.kept(), "")
        self.warm.on("a")
        self.turn()
        self.assertEqual(self.warm.kept(), "s1")
        self.warm.begin("a")
        self.assertIsNone(self.warm.kept())
        self.warm.off()
        self.assertEqual(self.warm.kept(), "")

    def test_neg_a_local_answer_moves_only_its_own_open_session(self):
        """E1WIRE2RL F6: it starts the silence count of its topic, never another's, and wakes nothing that ended."""
        self.warm.local("a")
        self.assertFalse(self.warm.is_open())  # off stays off
        self.warm.on("a")
        self.turn()
        self.now += 600
        self.warm.local("a")
        self.assertEqual((self.warm.field(), self.warm.kept()), ({"on": True, "minutes": 20}, "s1"))
        self.now += 1200
        self.warm.local("a")
        self.assertTrue(self.warm.tick(False))  # the time was up before the answer: the session still ends
        self.assertFalse(self.warm.is_open())

    def test_neg_a_local_answer_in_another_topic_ends_the_open_session(self):
        """E1WIRE2RLFIX F3: as a brain turn there does; told once."""
        for other in ("b", None):
            with self.subTest(other=other):
                self.warm = ls.WarmState(lambda: self.now)
                self.warm.on("a")
                self.turn()
                self.assertIs(self.warm.local(other), True)
                self.assertEqual((self.warm.is_open(), self.warm.field(), self.warm.kept()), (False, None, ""))
                self.assertIs(self.warm.local(other), False)
                self.assertIs(self.warm.closing(), True)

    def test_neg_an_end_that_warm_was_opened_again_after_is_not_the_last(self):
        """E1WIRE2RLFIX F4: the thread that ended warm learns that its end is stale; only that thread, only once."""
        self.warm.on("a")
        self.assertIs(self.warm.closing(), True)  # nothing ended on this thread
        self.assertTrue(self.warm.leave("b"))
        self.assertIs(self.warm.closing(), True)
        self.warm.on("a")
        self.assertTrue(self.warm.leave("b"))
        self.warm.on("b")
        other = []
        thread = threading.Thread(target=lambda: other.append(self.warm.closing()))
        thread.start()
        thread.join()
        self.assertEqual((other, self.warm.closing(), self.warm.closing()), ([True], False, True))

    def test_neg_a_turn_of_another_topic_closes_warm(self):
        self.warm.on("a")
        self.turn()
        self.assertEqual(self.warm.begin("b"), (0, "", True))
        self.assertEqual(self.warm.begin("a"), (0, "", False))

    def test_neg_a_turn_beside_a_running_turn_is_outside_the_session(self):
        self.warm.on("a")
        self.assertEqual(self.warm.begin("a"), (1, "", False))
        self.assertEqual(self.warm.begin("a"), (0, "", False))
        self.assertTrue(self.warm.is_open())

    def test_neg_seen_is_only_for_the_session_that_was_sent_them(self):
        self.assertEqual(self.warm.seen(""), frozenset())
        self.warm.on("a")
        self.turn()
        self.assertEqual(self.warm.seen("s1"), {"k"})
        self.assertEqual(self.warm.seen("s2"), frozenset())
        self.assertEqual(self.warm.seen(""), frozenset())

    def test_neg_a_failed_or_old_turn_keeps_no_keys(self):
        self.warm.on("a")
        self.turn(ok=False)
        self.assertEqual(self.warm.seen(""), frozenset())
        self.warm.begin("a")
        self.assertFalse(self.warm.finish("a", 1, True, "s1", ("old",)))  # turn 2 is the running one
        self.assertEqual(self.warm.seen("s1"), frozenset())
        self.assertFalse(self.warm.finish("a", 2, True, "s1", ("new",)))
        self.assertEqual(self.warm.seen("s1"), {"new"})
        self.warm.begin("a")
        self.assertFalse(self.warm.finish("a", 3, False, "s2", ("lost",)))  # failed, though it names a session
        self.assertEqual(self.warm.seen("s2"), frozenset())

    def test_neg_the_first_tick_moves_nothing_and_a_clock_that_goes_back_closes(self):
        self.warm.on("a")
        self.assertFalse(self.warm.tick(True))  # no earlier step: nothing to stand still over
        self.assertEqual(self.warm.field(), {"on": True, "minutes": 20})
        self.now += 60
        self.assertFalse(self.warm.tick(True))
        self.assertEqual(self.warm.field(), {"on": True, "minutes": 20})  # the minute of the job did not count
        self.now -= 30
        self.assertTrue(self.warm.tick(True))
        self.assertFalse(self.warm.is_open())

    def test_warm_ends_once(self):
        self.warm.on("a")
        self.now += 1201
        self.assertEqual([self.warm.tick(False), self.warm.tick(False), self.warm.off()], [True, False, False])

    def test_neg_minutes_stay_inside_the_view_field(self):
        self.warm.on("a")
        for late, minutes in ((0, 20), (1, 20), (61, 19), (1199, 1), (5000, 0)):
            self.now = 1000.0 + late
            self.assertEqual(self.warm.field(), {"on": True, "minutes": minutes})
        self.now = 0.0  # a clock far behind
        self.assertEqual(self.warm.field(), {"on": True, "minutes": 30})

    def test_neg_no_ping_is_due_without_a_session(self):
        self.assertEqual(self.warm.due(), "")
        self.warm.on("a")
        self.now += 280
        self.assertEqual(self.warm.due(), "")
        self.turn()
        self.assertEqual(self.warm.due(), "")
        self.now += 270
        self.assertEqual(self.warm.due(), "s1")


class WarmPartsTests(unittest.TestCase):
    """E1WIRE2: the service's warm helpers on their fail-closed paths."""

    def service(self, **kw):
        self.errors, self.told, self.rows = [], [], []
        base = {"_warm": ls.WarmState(lambda: 1000.0), "_brain": object(), "_warm_tell": self.told.append,
                "_say_row": self.rows.append, "_count": lambda name, _exc: self.errors.append(name),
                "_turn_topics": lambda: object(), "_focus": SimpleNamespace(focus=SimpleNamespace(topic="Tarif")),
                "_warm_clean": None, "_job_runs": lambda: False}
        svc = SimpleNamespace(**{**base, **kw})
        for name in ("_warm_chat", "_warm_closed", "_warm_word", "_warm_clear"):
            setattr(svc, name, getattr(LocalService, name).__get__(svc))
        return svc

    def test_neg_an_unknown_topic_is_never_kept_warm(self):
        class Broken:
            @property
            def focus(self):
                raise RuntimeError("boom")
        odd = [Broken()] + [SimpleNamespace(focus=SimpleNamespace(topic=t)) for t in (None, 5, b"Tarif", ["Tarif"])]
        for focus in odd:
            for action in (vc.Warm("on"), vc.Warm("hold", 5)):
                svc = self.service(_focus=focus)
                self.assertIsNone(svc._warm_chat())
                self.assertEqual(svc._warm_word(action), ls._WARM_NO_TOPIC)
                self.assertFalse(svc._warm.is_open())
        self.assertEqual(self.service(_turn_topics=lambda: None)._warm_chat(), ls._ONE_CHAT)

    def test_neg_a_refused_word_says_so(self):
        svc = self.service()
        self.assertEqual(svc._warm_word(vc.Warm("off")), ls._WARM_IS_OFF)
        with mock.patch.object(svc._warm, "on", return_value=False):
            self.assertEqual(svc._warm_word(vc.Warm("on")), ls._VOICE_FAILED)
        self.assertEqual(svc._warm_word(vc.Warm("on")), ls._WARM_OPEN.format(20))
        self.assertEqual((svc._warm_word(vc.Warm("off")), self.rows, self.told),
                         (ls._WARM_CLOSED, [], [ls._WARM_CLOSED]))

    def test_neg_a_failed_row_still_tells_the_phone(self):
        def boom(_text):
            raise RuntimeError("boom")
        self.service(_say_row=boom)._warm_closed()
        self.assertEqual((self.told, self.errors), ([ls._WARM_CLOSED], ["errors"]))
        self.service(_warm_tell=boom)._warm_closed()
        self.assertEqual((self.rows, self.errors), ([ls._WARM_CLOSED], ["errors"]))
        self.service(_warm_tell=None)._warm_closed()
        self.assertEqual((self.rows, self.errors), ([ls._WARM_CLOSED], []))

    def test_neg_an_unreadable_job_list_is_no_running_job(self):
        def jobs(*states):
            return SimpleNamespace(_jobs=SimpleNamespace(jobs=lambda: [SimpleNamespace(state=s) for s in states]))
        self.assertFalse(LocalService._job_runs(SimpleNamespace(_jobs=None)))
        self.assertFalse(LocalService._job_runs(jobs("done", "queued")))
        self.assertTrue(LocalService._job_runs(jobs("done", "running")))

    def test_neg_only_a_real_answer_keeps_its_session(self):
        for got, session, kept in (("cevap", "s1", True), (ls.DORA_NOTE, "s1", False), (ls.STOP_WORD, "s1", False),
                                   (None, "s1", False), ("cevap", "", False),
                                   # E1WIRE2RL F11: an answer the boundary refuses is no answer of the session
                                   ("", "s1", False), (" \n", "s1", False), ("a\0b", "s1", False), (5, "s1", False),
                                   ("x" * ls.REPLY_CAP, "s1", True), ("x" * (ls.REPLY_CAP + 1), "s1", False)):
            with self.subTest(got=got, session=session):
                warm = ls.WarmState(lambda: 1000.0)
                warm.on("a")
                number, held, _closed = warm.begin("a")
                svc = self.service(_warm=warm, _brain=SimpleNamespace(session=lambda: session))
                ls._Thinking._warm_done(SimpleNamespace(_s=svc), [("a", number, held, {"in:pc:1"}, set())], got,
                                        "in:pc:2", None)
                self.assertEqual(self.errors, [])
                self.assertEqual(warm.seen("s1"), {"in:pc:1", "in:pc:2"} if kept else frozenset())
                self.assertTrue(warm.is_open())  # a failed turn costs the session, not his word
                self.assertEqual(warm.begin("a"), (2, "s1" if kept else "", False))

    def test_neg_a_turn_with_broken_keys_ends_and_keeps_no_session(self):
        """E1WIRE2RL F18: keys that are no list of keys never leave the turn running for good."""
        for keys in (None, 5, [["k"]]):
            with self.subTest(keys=keys):
                warm = ls.WarmState(lambda: 1000.0)
                warm.on("a")
                warm.finish("a", warm.begin("a")[0], True, "s1", ("k",))
                warm.finish("a", warm.begin("a")[0], True, "s1", keys)
                self.assertEqual(warm.kept(), "")  # not None: no turn runs any more, and no session is held
                warm.on("a")
                self.assertEqual(warm.begin("a")[1], "")

    def test_neg_a_session_that_ended_is_told_before_a_new_one_opens(self):
        """E1WIRE2RL F15: "sıcak tut" in another topic, or after the time was up, first closes the old session."""
        for name, chat, passed, closed in (("other topic", "b", 0, 1), ("time up", "a", 1200, 1),
                                           ("still open", "a", 60, 0)):
            for action in (vc.Warm("on"), vc.Warm("hold", 5)):
                with self.subTest(name, action=action):
                    now, cleaned = [1000.0], []
                    warm = ls.WarmState(lambda now=now: now[0])
                    warm.on(chat)
                    warm.finish(chat, warm.begin(chat)[0], True, "s1", ())
                    now[0] += passed
                    svc = self.service(_warm=warm, _warm_clean=lambda kept, to=cleaned: to.append(kept()))
                    with mock.patch.object(svc, "_warm_chat", lambda: "a"):
                        self.assertEqual(svc._warm_word(action), ls._WARM_OPEN.format(20))
                    self.assertEqual((self.rows, self.told), ([ls._WARM_CLOSED] * closed, [ls._WARM_CLOSED] * closed))
                    self.assertEqual(warm.kept(), "" if closed else "s1")
                    self.assertEqual(cleaned, [""] * closed)

    def test_neg_an_approved_work_is_no_running_job(self):
        """E1WIRE2RL: a work start never keeps the warm session alive; another running job beside it still does."""
        def runs(*kinds):
            jobs = [SimpleNamespace(state="running", kind=kind) for kind in kinds]
            return LocalService._job_runs(SimpleNamespace(_jobs=SimpleNamespace(jobs=lambda: jobs)))
        self.assertEqual([runs("work_run"), runs("work_run", "ask"), runs("ask")], [False, True, True])

    def test_neg_the_job_list_is_not_read_while_warm_is_off(self):
        """E1WIRE2RL: a worker step costs no file read for a mode that is off; while warm is on it reads once a step."""
        reads = []
        svc = self.service(_job_runs=lambda: reads.append(1) or False, _warm_shown=None, _vlock=threading.Lock(),
                           _rebuild=lambda: None, _draw=lambda _vm: None)
        LocalService._warm_tick(svc)
        self.assertEqual((reads, self.errors), ([], []))
        svc._warm.on("a")
        LocalService._warm_tick(svc)
        self.assertEqual((reads, self.errors), ([1], []))

    def test_neg_a_session_the_warm_state_does_not_know_is_dropped(self):
        """The port holds a session warm never opened, or another one than warm holds: nothing resumes it."""
        lines = {k: LogLine(k, kind, words, 1) for k, kind, words in (
            ("in:pc:1", "text", "Bir elma aldım"), ("reply:1", "reply", "Tamam."),
            ("in:pc:2", "text", "Kaç elma var"))}
        for held, ported, dropped in (("s1", "s1", 0), ("s1", "s2", 1), ("s1", "", 1), ("", "s2", 1)):
            with self.subTest(held=held, ported=ported):
                warm, drops = ls.WarmState(lambda: 1000.0), []
                warm.on("a")
                if held:
                    warm.finish("a", warm.begin("a")[0], True, held, ())
                svc = self.service(_warm=warm, _turn_topics=lambda: object(), _brain=SimpleNamespace(
                    session=lambda: ported, drop_session=lambda: drops.append(1), screen=lambda _text: True))
                turn = SimpleNamespace(_s=svc, _topic="Tarif")
                with mock.patch.object(ls, "_chat_id", lambda _topic: "a"):
                    packet = ls._Thinking._warm_packet(turn, lines, "in:pc:2", "Kaç elma var", (), None, None, [])
                self.assertEqual(len(drops), dropped)
                self.assertIs(type(packet), str if dropped else ls.Packets)
                self.assertIn("Bir elma aldım", packet if dropped else packet.full)

    def test_neg_only_turns_the_packet_holds_count_as_sent(self):
        """E1WIRE2RLFIX F2: a turn the size cap or the screen left out is not marked, so the session is offered it."""
        rows = (("in:pc:1", "text", "eski " + "a" * 300), ("reply:1", "reply", "Tamam bir."),
                ("in:pc:2", "text", "yasak soru"), ("reply:2", "reply", "yasak cevap"),
                ("in:pc:3", "text", "Bir elma alım"), ("reply:3", "reply", "Tamam."),
                ("in:pc:4", "text", "Kaç elma var"))
        lines = {k: LogLine(k, kind, words, n + 1) for n, (k, kind, words) in enumerate(rows)}

        def screen(text):
            return "yasak" not in text
        whole = len(ls._refeed(lines, "in:pc:4", "Kaç elma var", screen))
        for budget, fed in ((whole, {"in:pc:1", "in:pc:3"}), (whole - 50, {"in:pc:3"})):
            with self.subTest(fed=fed):
                warm, began = ls.WarmState(lambda: 1000.0), []
                warm.on("a")
                svc = self.service(_warm=warm, _brain=SimpleNamespace(
                    session=lambda: "", drop_session=lambda: None, screen=screen))
                turn = SimpleNamespace(_s=svc, _topic="Tarif")
                with mock.patch.object(ls, "_chat_id", lambda _topic: "a"), \
                        mock.patch.object(ls, "REFEED_BUDGET_CHARS", budget):
                    packet = ls._Thinking._warm_packet(turn, lines, "in:pc:4", "Kaç elma var", (), None, None, began)
                self.assertEqual(("eski" in packet, "yasak" in packet, began[0][3]), ("in:pc:1" in fed, False, fed))
                svc._brain.session = lambda: "s1"
                ls._Thinking._warm_done(turn, began, "cevap", "in:pc:4", None)
                self.assertEqual((warm.seen("s1"), self.errors), (fed | {"in:pc:4"}, []))

    def test_neg_a_local_answer_in_another_topic_tells_the_close_once(self):
        """E1WIRE2RLFIX F3 on the service: the row and the phone line go out, the own topic's answer tells nothing."""
        for topic, closed in (("a", []), ("b", [ls._WARM_CLOSED])):
            with self.subTest(topic=topic):
                svc = self.service(_turn_topics=lambda: lambda _entry: topic)  # noqa: B023
                svc._warm.on("a")
                with mock.patch.object(ls, "_chat_id", lambda name: name):
                    ls._Thinking._warm_local(SimpleNamespace(_s=svc), "in:pc:1")
                    ls._Thinking._warm_local(SimpleNamespace(_s=svc), "in:pc:2")
                self.assertEqual((self.rows, self.told, self.errors, svc._warm.is_open()),
                                 (closed, closed, [], not closed))

    def test_neg_a_late_close_leaves_a_session_opened_after_it_alone(self):
        """E1WIRE2RLFIX F4: warm ended, his word opened it again and a turn ran before the end was told."""
        brain = ls._PortBrain(SimpleNamespace())
        svc = self.service(_brain=brain)
        svc._warm.on("a")
        self.assertTrue(svc._warm.leave("b"))  # the end this thread is about to tell
        svc._warm.on("b")
        svc._warm.finish("b", svc._warm.begin("b")[0], True, "s2", ())
        with mock.patch.object(ls._PortBrain, "drop_session") as drop:
            svc._warm_closed()
            self.assertEqual((drop.call_count, self.rows, self.told, svc._warm.kept()), (0, [], [], "s2"))
            self.assertTrue(svc._warm.leave("c"))
            svc._warm_closed()  # an end nothing came after is told as before
        self.assertEqual((drop.call_count, self.rows, self.told), (1, [ls._WARM_CLOSED], [ls._WARM_CLOSED]))

    def test_neg_the_closing_line_leaves_no_session_in_the_port(self):
        brain = ls._PortBrain(SimpleNamespace())
        with mock.patch.object(ls._PortBrain, "drop_session") as drop:
            self.service(_brain=brain)._warm_closed()
        drop.assert_called_once_with()

    def test_neg_a_blocked_half_is_never_asked(self):
        for full, new in (("yasak", "iyi"), ("iyi", "yasak")):
            asked = []
            brain = ls._PortBrain(SimpleNamespace(ask=lambda *a, **kw: asked.append(a)))
            with mock.patch.object(brain, "screen", lambda text: text != "yasak"):
                self.assertEqual(brain.ask("soru", "in:pc:1", ls.Packets(full, new, "s1")), ls.DORA_NOTE)
            self.assertEqual(asked, [])

    def test_neg_a_step_without_warm_does_nothing(self):
        svc = self.service(_warm=None)
        LocalService._warm_tick(svc)
        self.assertEqual((self.errors, self.told, self.rows), ([], [], []))

    def test_neg_a_ping_that_is_no_longer_due_asks_nothing(self):
        warm, brain = mock.Mock(due=mock.Mock(return_value="")), mock.Mock()
        svc = self.service(_warm=warm, _brain=brain, _pinging=True)
        LocalService._ping(svc)
        self.assertEqual((brain.mock_calls, warm.pinged.mock_calls, svc._pinging, self.errors), ([], [], False, []))

    def test_neg_only_one_ping_waits_at_a_time(self):
        puts = []
        warm = SimpleNamespace(is_open=lambda: True, tick=lambda _job: False, field=lambda: None, due=lambda: "s1")
        svc = self.service(_warm=warm, _warm_shown=None, _job_runs=lambda: False, _lane=object(), _pinging=False,
                           _turns=SimpleNamespace(put=puts.append))
        with mock.patch.object(ls, "PING", True):
            LocalService._warm_tick(svc)
            LocalService._warm_tick(svc)
        self.assertEqual((puts, self.errors), ([ls._PING_TURN], []))


class WriterRecordTests(unittest.TestCase):
    """TGMODELLINE2: the record of the model and effort that wrote each answer, kept beside the port."""

    OPUS, SONNET = ("claude-opus-5-6", "high"), ("claude-sonnet-5-6", "")

    def setUp(self):
        self.brain = ls._PortBrain(SimpleNamespace())

    def test_neg_only_a_question_of_his_has_a_record(self):
        for entry in ("daysum-1", "in:tg:1", "", None, 7, ["in:pc:1"], ("in:pc:1",)):
            with self.subTest(entry=entry):
                self.brain._keep_writer(entry, self.OPUS)
                self.assertEqual({}, dict(self.brain._writers))
        self.brain._keep_writer("in:pc:1", self.OPUS)
        self.assertEqual(self.OPUS, self.brain.writer_of("reply:1"))

    def test_neg_an_answer_of_an_unknown_model_leaves_no_earlier_record(self):
        self.brain._keep_writer("in:pc:1", self.OPUS)
        self.brain._keep_writer("in:pc:1", ())
        self.assertEqual((), self.brain.writer_of("reply:1"))
        self.assertEqual({}, dict(self.brain._writers))  # an unknown one takes no place of the 256

    def test_neg_the_record_is_bounded_and_the_oldest_goes_first(self):
        for n in range(256):
            self.brain._keep_writer(f"in:pc:{n}", self.OPUS)
        self.assertEqual(self.OPUS, self.brain.writer_of("reply:0"))
        self.brain._keep_writer("in:pc:0", self.SONNET)  # answered again: now the youngest
        self.brain._keep_writer("in:pc:256", self.OPUS)
        self.assertEqual(256, len(self.brain._writers))
        self.assertEqual(((), self.SONNET), (self.brain.writer_of("reply:1"), self.brain.writer_of("reply:0")))

    def test_neg_a_key_that_is_no_text_has_no_record(self):
        for key in (None, 1, [], {}, ("reply:1",), b"reply:1"):
            with self.subTest(key=key):
                self.assertEqual((), self.brain.writer_of(key))

    def test_neg_a_service_without_the_port_brain_knows_no_model(self):
        for brain in (None, SimpleNamespace(), SimpleNamespace(writer_of=lambda key: self.OPUS)):
            with self.subTest(brain=brain):
                self.assertEqual((), LocalService.model_for(SimpleNamespace(_brain=brain), "reply:1"))
        self.brain._keep_writer("in:pc:1", self.OPUS)
        self.assertEqual(self.OPUS, LocalService.model_for(SimpleNamespace(_brain=self.brain), "reply:1"))


if __name__ == "__main__":
    unittest.main()
