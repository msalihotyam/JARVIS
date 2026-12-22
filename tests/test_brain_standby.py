"""BRAINSTANDBY1: the warm standby brain. Fake ports and TEMP roots only: no subprocess, network, live CLI or DB."""
import itertools
import threading
import unittest
from types import SimpleNamespace as NS

import tests.test_face_local_service as base
from jarvis import brain_port, brain_standby, job_sources
from jarvis.brain_port import FAILURES, Counters, Failure, Reply
from jarvis.brain_standby import SWITCH_ON, BrainStandby
from jarvis.face import local_service as ls
from jarvis.face import net_server, port, service_config, service_host, wire
from tests import test_brain_port as ports
from tests.test_face_host_feed import NOW
from tests.test_face_host_parity import Transcriber, _speaking_tts
from tests.test_face_net_server import TAIL, FakeConn, req

ZERO = Counters(0, 0.0, 0, 0)
NO_SWITCH = ("dora", "security_stop", "cancelled", "busy", "unknown_outcome", "bad_packet", "oversized", "metered_env",
             "bad_limit")
EXIT, FRESH = (1, b"", None, False), ("brain", ports.TOOLS)


def failure(code):
    return Failure(code, FAILURES.get(code, code), ZERO)


def reply(text):
    return Reply(text, False, ZERO)


class FakePort:
    """A scripted port: ask() pops the next result (a Failure, a Reply or an exception to raise)."""
    code = None

    def __init__(self, *results, cancel=None):
        self.results, self.asks, self.screens = list(results), [], []
        if cancel is not None:
            self._runner = NS(cancel=cancel)

    def ask(self, packet, entry=""):
        self.asks.append((packet, entry))
        got = self.results.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    def screen(self, text):
        self.screens.append(text)
        return text != "dora-word"

    def counters(self):
        return ZERO

    def dora_reason(self):
        return "primary-reason"


class SwitchTests(unittest.TestCase):
    def test_a_primary_timeout_is_completed_by_the_standby_and_the_next_turn_tries_the_primary_first(self):  # a
        primary, standby = FakePort(failure("timeout"), reply("from-primary")), FakePort(reply("from-standby"))
        both = BrainStandby(primary, standby)
        first = both.ask("one", entry="e1")
        self.assertEqual((type(first), first.text), (Reply, "from-standby"))
        self.assertEqual((primary.asks, standby.asks), ([("one", "e1")], [("one", "e1")]))  # the same turn, same entry
        second = both.ask("two")
        self.assertEqual(second.text, "from-primary")
        self.assertEqual((len(primary.asks), len(standby.asks)), (2, 1))  # primary first again; standby not asked

    def test_the_entry_reaches_both_real_ports(self):
        primary, standby, seen = ports.make(EXIT)[0], ports.make(ports.ok())[0], []
        for one in (primary, standby):
            one._argv_for = lambda sid, tools, entry="", build=one._argv_for: seen.append(entry) or build(sid, tools)
        self.assertEqual(type(BrainStandby(primary, standby).ask("one", entry="e1")), Reply)
        self.assertEqual(seen, ["e1", "e1"])

    def test_every_switch_code_switches(self):
        for code in sorted(SWITCH_ON):
            with self.subTest(code=code):
                primary, standby = FakePort(failure(code)), FakePort(reply("s"))
                self.assertEqual(BrainStandby(primary, standby).ask("x").text, "s")
        self.assertEqual(SWITCH_ON, {"timeout", "exit", "runner_failed", "unreadable", "empty", "internal"})
        self.assertTrue(SWITCH_ON <= set(FAILURES))

    def test_a_primary_that_raises_is_internal_and_switches(self):
        primary, standby = FakePort(RuntimeError("boom")), FakePort(reply("s"))
        self.assertEqual(BrainStandby(primary, standby).ask("x").text, "s")

    def test_a_primary_reply_never_touches_the_standby(self):
        primary, standby = FakePort(reply("p")), FakePort()
        self.assertEqual(BrainStandby(primary, standby).ask("x").text, "p")
        self.assertEqual(standby.asks, [])

    def test_the_standby_is_built_and_unasked_right_after_pair(self):  # b
        ports = [FakePort(), FakePort()]
        got = brain_standby.pair(lambda bait: ports.pop(0), prepare=lambda root: "bait")
        self.assertIs(type(got), BrainStandby)
        self.assertEqual((got.primary.asks, got.standby.asks), ([], []))  # warm: built, never asked
        self.assertIsNot(got.standby, got.primary)

    def test_a_plain_entry_is_not_passed_to_a_port_that_never_got_one(self):
        primary, standby = FakePort(failure("exit")), FakePort(reply("s"))
        BrainStandby(primary, standby).ask("x")
        self.assertEqual((primary.asks, standby.asks), ([("x", "")], [("x", "")]))


class LimitTests(unittest.TestCase):
    """BRAINMAXTURN1: a deterministic CLI limit is never re-run on the standby; crashes and timeouts still switch."""

    def never(self, code):
        bad = failure(code)
        primary, standby = FakePort(bad), FakePort(reply("never"))
        self.assertIs(BrainStandby(primary, standby).ask("x"), bad)
        self.assertEqual((len(primary.asks), standby.asks), (1, []))

    def test_neg_max_turns_never_switches_to_standby(self):
        self.never("limit_turns")

    def test_neg_max_budget_never_switches_to_standby(self):
        self.never("limit_budget")
        self.assertFalse(SWITCH_ON & brain_port.LIMIT_CODES)
        self.assertTrue(brain_port.LIMIT_CODES <= set(FAILURES))

    def test_timeout_still_switches(self):
        for code in ("timeout", "exit"):
            with self.subTest(code=code):
                primary, standby = FakePort(failure(code)), FakePort(reply("s"))
                self.assertEqual(BrainStandby(primary, standby).ask("x").text, "s")
                self.assertEqual(len(standby.asks), 1)


class NoSwitchTests(unittest.TestCase):
    def test_a_refusal_or_unknown_outcome_never_reaches_the_standby(self):
        for code in NO_SWITCH:
            with self.subTest(code=code):
                bad = failure(code)
                primary, standby = FakePort(bad), FakePort(reply("never"))
                got = BrainStandby(primary, standby).ask("x")
                self.assertIs(got, bad)  # the same Failure, unchanged
                self.assertEqual(standby.asks, [])  # a packet that hit dora is never sent twice
                self.assertEqual(len(primary.asks), 1)

    def test_a_non_string_code_never_switches(self):
        bad = Failure(("timeout",), "x", ZERO)
        primary, standby = FakePort(bad), FakePort(reply("never"))
        self.assertIs(BrainStandby(primary, standby).ask("x"), bad)
        self.assertEqual(standby.asks, [])

    def test_both_fail_surfaces_the_primary_failure(self):
        first = failure("timeout")
        both = BrainStandby(FakePort(first), FakePort(failure("exit")))
        self.assertIs(both.ask("x"), first)
        both = BrainStandby(FakePort(first), FakePort(RuntimeError("boom")))
        self.assertIs(both.ask("x"), first)
        both = BrainStandby(FakePort(first), FakePort(failure("dora")))
        self.assertIs(both.ask("x"), first)  # a standby refusal is not surfaced in place of the primary's code
        class Raising:  # a code whose == raises must not escape ask()
            def __eq__(self, other):
                raise ValueError("ambiguous")
            __hash__ = None
        for code in (("security_stop",), ["cancelled"], Raising()):  # a non-str standby code never surfaces
            both = BrainStandby(FakePort(first), FakePort(Failure(code, "x", ZERO)))
            self.assertIs(both.ask("x"), first)

    def test_a_standby_security_stop_or_cancel_is_surfaced_not_the_primary_failure(self):  # BRAINSTANDBY1FIX F1
        for primary_code in ("timeout", "exit"):
            for code in ("security_stop", "cancelled"):
                with self.subTest(primary=primary_code, standby=code):
                    stop = failure(code)
                    self.assertIs(BrainStandby(FakePort(failure(primary_code)), FakePort(stop)).ask("x"), stop)

    def test_a_standby_security_stop_reaches_every_hop_as_the_stop_word(self):  # F1 through the real _PortBrain hops
        sources = NS(register=lambda *_a: None, begin=lambda *_a, **_k: "job-1", end=lambda *_a: None)
        for make in (lambda b: b, ls.Refeed, lambda b: job_sources.BrainTurns(ls.Refeed(b), sources)):
            both = BrainStandby(FakePort(failure("timeout")), FakePort(failure("security_stop")))
            self.assertEqual(ls._PortBrain(make(both)).ask("hello"), ls.STOP_WORD)

    def test_the_wrapper_never_raises_when_both_raise(self):
        got = BrainStandby(FakePort(RuntimeError("a")), FakePort(RuntimeError("b"))).ask("x")
        self.assertEqual((type(got), got.code), (Failure, "internal"))


class PairTests(unittest.TestCase):
    def test_one_bait_is_shared_and_prepared_once(self):
        made, baits, ports = [], [], [FakePort(), FakePort()]

        def prepare(root):
            made.append(root)
            return NS(token=len(made))

        def build(bait):
            baits.append(bait)
            return ports.pop(0)
        brain_standby.pair(build, prepare=prepare)
        self.assertIs(baits[0], baits[1])
        self.assertIs(baits[0]("r"), baits[1]("r"))
        self.assertEqual(len(made), 1)

    def test_a_refused_primary_is_returned_as_the_refusal_and_no_standby_is_built(self):
        refusal, built = NS(code="config_invalid"), []

        def build(bait):
            built.append(1)
            return refusal
        self.assertIs(brain_standby.pair(build, prepare=lambda r: None), refusal)
        self.assertEqual(len(built), 1)

    def test_a_refused_raising_or_identical_standby_leaves_the_bare_primary(self):
        primary = FakePort()

        def boom(bait):
            raise RuntimeError("boom")
        for second in (lambda: NS(code="unavailable"), boom, lambda: primary, lambda: object()):
            with self.subTest(second=second):
                calls = []

                def build(bait):
                    calls.append(1)
                    return primary if len(calls) == 1 else second()
                self.assertIs(brain_standby.pair(build, prepare=lambda r: None), primary)
                self.assertEqual(len(calls), 2)


class RaceTests(unittest.TestCase):
    def test_a_concurrent_ask_while_the_standby_runs_is_busy_and_never_reenters_the_primary(self):  # CK10
        gate, inside = threading.Event(), threading.Event()
        self.addCleanup(gate.set)

        class Slow(FakePort):
            def ask(self, packet, entry=""):
                inside.set()
                self.asks.append((packet, entry))
                gate.wait(5)
                return reply("slow-standby")
        primary, standby = FakePort(failure("timeout")), Slow()
        both, out = BrainStandby(primary, standby), []
        thread = threading.Thread(target=lambda: out.append(both.ask("one")))
        thread.start()
        self.assertTrue(inside.wait(5))
        got = both.ask("two")
        self.assertEqual((type(got), got.code), (Failure, "busy"))
        self.assertEqual((len(primary.asks), len(standby.asks)), (1, 1))  # neither port was entered a second time
        gate.set()
        thread.join(5)
        self.assertEqual(out[0].text, "slow-standby")
        self.assertFalse(both._lock.locked())  # released: the next turn runs


class DropTests(unittest.TestCase):
    """BRAINTOPIC1: a drop reaches both real ports, also from the middle of a turn."""

    def test_standby_drop_reaches_both_ports(self):
        exit_ = (1, b"", None, False)
        primary, first, _ = ports.make(exit_, ports.ok(session="p-1"), exit_)
        standby, second, _ = ports.make(ports.ok(session="s-1"), ports.ok())
        both = BrainStandby(primary, standby)
        both.ask("one")  # the standby holds s-1
        both.ask("two")  # the primary holds p-1
        self.assertIs(both.drop_session(), True)
        self.assertEqual(type(both.ask("new topic")), Reply)
        self.assertEqual((first.calls[2][0], second.calls[1][0]), (("brain", ports.TOOLS),) * 2)

    def test_a_drop_while_the_primary_fails_also_drops_the_standby_session_of_that_turn(self):
        exit_ = (1, b"", None, False)
        primary, _, _ = ports.make(lambda: both.drop_session() and exit_, exit_)
        standby, runner, _ = ports.make(ports.ok(b"old", session="s-1"), ports.ok())
        both = BrainStandby(primary, standby)
        self.assertEqual(both.ask("old topic").text, "old")  # the running turn is still completed
        both.ask("new topic")
        self.assertEqual(runner.calls[1][0], ("brain", ports.TOOLS))
        self.assertFalse(both._lock.locked())

    def test_race_a_drop_around_the_turn_lock_drops_the_standby_session_of_that_turn(self):
        for after in (False, True):
            with self.subTest(after_acquire=after):
                primary, _, _ = ports.make(EXIT, EXIT)
                standby, runner, _ = ports.make(ports.ok(b"old", session="s-1"), ports.ok())
                both = BrainStandby(primary, standby)
                dropper = ports.Dropper(both)
                both._lock = ports.Gate(both._lock, dropper.run, after)
                self.assertEqual(both.ask("old topic").text, "old")
                self.assertTrue(dropper.ok())
                both.ask("new topic")
                self.assertEqual(runner.calls[1][0], FRESH)

    def test_race_a_turn_that_starts_while_the_drop_runs_resumes_nothing_old(self):
        begun, running, done = (threading.Event() for _ in range(3))  # the timeouts only bound a hang
        waits = []

        def fail():
            running.set()
            waits.append(done.wait(30))
            return EXIT

        primary, runner, _ = ports.make(ports.ok(session="p-1"), fail, EXIT, EXIT)
        standby, _, _ = ports.make(ports.ok(session="s-1"), ports.ok())
        both = BrainStandby(primary, standby)
        both.ask("old topic")
        real = primary.drop_session

        def slow():  # only a drop that is more than one step comes here: its first step is done, the turn starts
            begun.set()
            waits.append(running.wait(30))
            return real()
        primary.drop_session = slow

        def drop():
            both.drop_session()
            begun.set()
            done.set()
        dropper = threading.Thread(target=drop, daemon=True)
        dropper.start()
        waits.append(begun.wait(30))
        both.ask("new topic")
        dropper.join(30)
        self.assertEqual((set(waits), dropper.is_alive()), ({True}, False))
        self.assertEqual(runner.calls[1][0], FRESH)

    def test_race_a_drop_while_the_primary_runs_and_the_standby_is_asked_afterwards(self):
        primary, _, _ = ports.make(EXIT, lambda: dropper.run() or EXIT, EXIT, EXIT)
        standby, runner, _ = ports.make(*(ports.ok(session=f"s-{n}") for n in range(4)))
        both = BrainStandby(primary, standby)
        dropper = ports.Dropper(both)
        for packet in ("old", "old, dropped in the middle", "new", "same new"):
            self.assertEqual(type(both.ask(packet)), Reply)
        self.assertTrue(dropper.ok())
        self.assertEqual([c[0] for c in runner.calls], [FRESH, FRESH, FRESH, ("brain", "--resume", "s-2", ports.TOOLS)])

    def test_two_drops_in_one_turn_one_in_each_port(self):
        primary, _, _ = ports.make(lambda: both.drop_session() and EXIT, EXIT, EXIT)
        standby, runner, _ = ports.make(lambda: both.drop_session() and ports.ok(session="s-1"),
                                        ports.ok(session="s-2"), ports.ok())
        both = BrainStandby(primary, standby)
        for packet in ("old topic", "new topic", "same new topic"):
            both.ask(packet)
        self.assertEqual([c[0] for c in runner.calls], [FRESH, FRESH, ("brain", "--resume", "s-2", ports.TOOLS)])

    def test_race_a_late_turn_of_the_old_topic_keeps_the_newer_standby_session(self):
        primary, _, _ = ports.make(EXIT, EXIT, EXIT)
        standby, runner, _ = ports.make(ports.ok(session="s-2"), ports.ok(session="s-1"), ports.ok())
        both = BrainStandby(primary, standby)
        both._lock = ports.Gate(both._lock, lambda: both.drop_session() and both.ask("new topic"))
        both.ask("old topic")
        both.ask("same new topic")
        self.assertEqual([c[0] for c in runner.calls], [FRESH, FRESH, ("brain", "--resume", "s-2", ports.TOOLS)])

    def test_three_turns_with_no_drop_resume_their_ids_on_both_ports(self):
        want = [FRESH] + [("brain", "--resume", f"x-{n}", ports.TOOLS) for n in range(2)]
        for name, fails in (("primary", 0), ("standby", 3)):
            with self.subTest(port=name):
                answers = [ports.ok(session=f"x-{n}") for n in range(3)]
                primary, first, _ = ports.make(*([EXIT] * fails or answers))
                standby, second, _ = ports.make(*answers)
                both = BrainStandby(primary, standby)
                for packet in ("one", "two", "three"):
                    self.assertEqual(type(both.ask(packet)), Reply)
                self.assertEqual([c[0] for c in (second if fails else first).calls], want)

    def test_a_foreign_port_makes_the_drop_false_and_never_keeps_the_other(self):
        for real_first in (True, False):
            with self.subTest(real_first=real_first):
                real, runner, _ = ports.make(ports.ok(session="s-1"), ports.ok())
                both = BrainStandby(*((real, FakePort()) if real_first else (FakePort(), real)))
                real.ask("old topic")
                self.assertIs(both.drop_session(), False)
                real.ask("new topic")
                self.assertEqual(runner.calls[1][0], FRESH)


class SurfaceTests(unittest.TestCase):
    def test_cancel_reaches_both_ports_and_one_true_is_true(self):
        hit = []
        both = BrainStandby(FakePort(cancel=lambda: hit.append("p") or False),
                            FakePort(cancel=lambda: hit.append("s") or True))
        self.assertIs(both._runner.cancel(), True)
        self.assertEqual(hit, ["p", "s"])
        raising = BrainStandby(FakePort(cancel=lambda: 1 / 0), FakePort(cancel=lambda: True))
        self.assertIs(raising._runner.cancel(), True)  # a cancel never raises
        self.assertIsNone(BrainStandby(FakePort(), FakePort())._runner)

    def test_screen_and_the_rest_are_the_primarys(self):
        primary, standby = FakePort(), FakePort()
        both = BrainStandby(primary, standby)
        self.assertEqual((both.screen("ok"), both.screen("dora-word")), (True, False))
        self.assertEqual((primary.screens, standby.screens), (["ok", "dora-word"], []))
        self.assertEqual((both.dora_reason(), both.counters()), ("primary-reason", ZERO))

    def test_counters_sum_both_ports_and_a_raising_counters_counts_as_zero(self):  # BRAINSTANDBY1FIX F2
        primary, standby = FakePort(), FakePort()
        primary.counters, standby.counters = (lambda: Counters(2, 1.5, 1, 1)), (lambda: Counters(1, 0.5, 0, 0))
        self.assertEqual(BrainStandby(primary, standby).counters(), Counters(3, 2.0, 1, 1))
        standby.counters = lambda: 1 / 0
        self.assertEqual(BrainStandby(primary, standby).counters(), Counters(2, 1.5, 1, 1))
        busy = BrainStandby(primary, FakePort(cancel=lambda: False))
        busy._lock.acquire()
        self.addCleanup(busy._lock.release)
        self.assertEqual(busy.ask("x").counters, Counters(2, 1.5, 1, 1))  # a wrapper Failure carries the sum too

    def test_screen_and_refeed_through_the_wrapper_match_a_bare_port(self):  # c
        def make(wrapped):
            bare = base.BrainPort(lambda *a: (0, b"ok", "s-1", False), lambda *_: ("brain",), object(), {},
                                  base.Tick().now, 30.0, 1000)
            return BrainStandby(bare, base.BrainPort(
                lambda *a: (0, b"ok", "s-1", False), lambda *_: ("brain",), object(), {}, base.Tick().now, 30.0,
                1000)) if wrapped else bare
        word = base.dora_screen.load_deny()[2][0][0]
        sources = NS(register=lambda *_a: None)
        for text in ("hello", word):
            shapes = []
            for wrapped in (False, True):
                one = make(wrapped)
                for brain in (ls._PortBrain(one), ls._PortBrain(ls.Refeed(one)),
                              ls._PortBrain(job_sources.BrainTurns(ls.Refeed(one), sources))):
                    shapes.append((wrapped, brain.screen(text), brain.refeeds()))
            bare_rows, wrapped_rows = ([s[1:] for s in shapes if s[0] is w] for w in (False, True))
            self.assertEqual(bare_rows, wrapped_rows, text)
        self.assertTrue(all(s[2] for s in shapes))  # every hop shape still refeeds
        self.assertFalse(ls._PortBrain(make(True)).screen(word))


class StandbyHostTests(base.Case):
    """CK13: the acceptance through the real service_host.build, the phone over the net_server Harness
    (FakeConn + handle_connection) and the window as port.LOCAL_DEVICE; fake ports only."""

    @staticmethod
    def one_port(calls, fail_first):
        def runner(argv, stdin, timeout):
            calls.append(stdin.decode("utf-8"))
            if fail_first and len(calls) == 1:
                return (1, b"", "s-1", False)  # exit
            return (0, ("ans%d" % len(calls)).encode(), "s-1", False)
        return base.BrainPort(runner, lambda *_: ("brain",), object(), {}, base.Tick().now, 30.0, 1000)

    def host(self, built):
        servers, ticks = [], itertools.count(1000, 10)

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")

        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": lambda: built, "clock": lambda: float(next(ticks)),
                 "wall": lambda: NOW, "dictation": lambda _talk: Transcriber(), "tts": _speaking_tts, "serve": serve}
        host = service_host.build(self.tmp(), service_config.ServiceConfig(port=47123), parts)
        self.assertIsNone(host.start(say=lambda _l: None))
        self.addCleanup(host.stop, 5.0)
        return host, servers[0], host._registry.pair(host._registry.issue_code(NOW), "phone", NOW).key

    def run_turns(self, sides, fail_first=True):
        primary_calls, standby_calls = [], []
        both = BrainStandby(self.one_port(primary_calls, fail_first), self.one_port(standby_calls, False))
        self.assertEqual((primary_calls, standby_calls), ([], []))  # the standby exists, zero asks (b)
        host, server, key = self.host(both)
        svc = host._service._inner
        self.assertIs(type(svc._brain._port), job_sources.BrainTurns)
        self.assertTrue(svc._brain.screen("hello"))  # screen through the real host's hops: the standby counts as a port
        self.assertTrue(svc._brain.refeeds())
        for n, (side, question) in enumerate(zip(sides, ("one", "two")), 1):
            if side == "remote":
                conn = FakeConn(req("POST", "/command", wire.encode_command(port.Command("send_text", text=question)),
                                    key))
                server.handle_connection(conn, TAIL)
                self.assertTrue(conn.sent.startswith(b"HTTP/1.1 200"), conn.sent[:40])
            else:
                host._service.send(base.text(question), device=port.LOCAL_DEVICE)
            self.assertTrue(base.until(lambda: len([x for x in svc._core.lines.values()
                                                    if x.key.startswith("reply:")]) >= n), question)
        texts = [x.text for x in sorted(svc._core.lines.values(), key=lambda x: x.time) if x.key.startswith("reply:")]
        return texts, primary_calls, standby_calls

    def check(self, sides):
        texts, primary_calls, standby_calls = self.run_turns(sides)
        self.assertEqual(texts, ["ans1", "ans2"])  # turn one answered by the standby, turn two by the primary again
        self.assertEqual((len(primary_calls), len(standby_calls)), (2, 1))  # a: next turn tries the primary first
        self.assertIn("one", primary_calls[0])
        self.assertIn("one", standby_calls[0])  # the same turn's packet
        self.assertIn("two", primary_calls[1])

    def test_ck13_remote_phone_primary_exit_is_answered_by_the_standby_then_primary_again(self):  # FIX2 F2
        self.check(("remote", "remote"))

    def test_ck13_local_window_primary_exit_is_answered_by_the_standby_then_primary_again(self):
        self.check(("local", "local"))

    def test_ck13_phone_and_window_share_the_standby(self):
        self.check(("remote", "local"))

    def test_negative_a_healthy_primary_never_asks_the_standby(self):
        texts, primary_calls, standby_calls = self.run_turns(("local", "remote"), fail_first=False)
        self.assertEqual((texts, len(primary_calls), standby_calls), (["ans1", "ans2"], 2, []))


class StopBeforeStandbyTests(unittest.TestCase):
    """BRAINSTANDBY1FIX2 F1: a stop recorded during the turn, before the switch, never starts the standby."""

    @staticmethod
    def stopping(both, result):
        """A primary that fails, the stop pressed just as it ends (its own cancel answers False: nothing runs)."""
        def ask(packet, entry=""):
            both[0]._runner.cancel()
            if isinstance(result, Exception):
                raise result
            return result
        port = FakePort(cancel=lambda: False)
        port.ask = ask
        return port

    def make(self, result, standby):
        holder = []
        both = BrainStandby(self.stopping(holder, result), standby)
        holder.append(both)
        return both

    def test_a_stop_after_the_primary_failure_never_starts_the_standby(self):
        self.assertIn("cancelled", FAILURES)  # DECISION (A): the wrapper's own cancelled Failure
        for result in [failure(code) for code in sorted(SWITCH_ON)] + [RuntimeError("boom")]:
            with self.subTest(result=result):
                standby = FakePort(reply("never"), cancel=lambda: False)
                got = self.make(result, standby).ask("x")
                self.assertEqual((type(got), got.code, got.text), (Failure, "cancelled", FAILURES["cancelled"]))
                self.assertEqual(standby.asks, [])

    def test_zero_popen_on_a_real_standby_port(self):
        popen = []
        got = self.make(failure("timeout"), StandbyHostTests.one_port(popen, False)).ask("x")
        self.assertEqual((got.code, popen), ("cancelled", []))  # the standby runner is never called

    def test_the_stop_does_not_leak_into_the_next_turn(self):
        standby = FakePort(reply("s1"), reply("s2"), cancel=lambda: False)
        primary = FakePort(failure("timeout"), failure("timeout"), cancel=lambda: False)
        both = BrainStandby(primary, standby)
        self.assertIs(both._runner.cancel(), False)  # a stray stop between turns: idle ports answer False
        self.assertEqual(both.ask("one").text, "s1")  # cleared at the start of the turn
        holder = []
        stopped = BrainStandby(self.stopping(holder, failure("timeout")), standby)
        holder.append(stopped)
        self.assertEqual(stopped.ask("two").code, "cancelled")
        stopped.primary.ask = lambda packet, entry="": failure("exit")  # next turn, no stop
        self.assertEqual(stopped.ask("three").text, "s2")
        self.assertEqual(len(standby.asks), 2)

    def test_a_cancel_during_the_standby_ends_it_and_the_cancelled_failure_is_surfaced(self):
        gate, inside, stop = threading.Event(), threading.Event(), failure("cancelled")
        self.addCleanup(gate.set)

        class Slow(FakePort):
            def ask(self, packet, entry=""):
                inside.set()
                self.asks.append(packet)
                gate.wait(5)
                return stop if gate.is_set() else reply("not-stopped")
        standby = Slow(cancel=lambda: gate.set() or True)
        both, out = BrainStandby(FakePort(failure("timeout"), cancel=lambda: False), standby), []
        thread = threading.Thread(target=lambda: out.append(both.ask("x")))
        thread.start()
        self.assertTrue(inside.wait(5))
        self.assertIs(both._runner.cancel(), True)
        thread.join(5)
        self.assertIs(out[0], stop)
        self.assertEqual(standby.asks, ["x"])

    def test_a_stop_never_changes_a_reply_or_a_non_switch_code(self):
        for result in [reply("p")] + [failure(code) for code in NO_SWITCH] + [Failure(("timeout",), "x", ZERO)]:
            with self.subTest(result=result):
                standby = FakePort(reply("never"), cancel=lambda: False)
                self.assertIs(self.make(result, standby).ask("x"), result)
                self.assertEqual(standby.asks, [])

    def test_a_cancel_that_raises_is_swallowed_and_the_stop_still_holds(self):
        def boom():
            raise RuntimeError("cancel")
        holder, standby = [], FakePort(reply("never"), cancel=boom)
        primary = self.stopping(holder, failure("timeout"))
        primary._runner = NS(cancel=boom)
        both = BrainStandby(primary, standby)
        holder.append(both)
        self.assertIs(both._runner.cancel(), False)  # a bool, never raises
        self.assertEqual(both.ask("x").code, "cancelled")
        self.assertEqual(standby.asks, [])

    def test_a_concurrent_ask_is_busy_and_never_clears_a_pending_stop(self):
        gate, inside = threading.Event(), threading.Event()
        self.addCleanup(gate.set)

        class Slow(FakePort):
            def ask(self, packet, entry=""):
                inside.set()
                self.asks.append(packet)
                gate.wait(5)
                return failure("timeout")
        primary, standby = Slow(cancel=lambda: False), FakePort(reply("never"), cancel=lambda: False)
        both, out = BrainStandby(primary, standby), []
        thread = threading.Thread(target=lambda: out.append(both.ask("one")))
        thread.start()
        self.assertTrue(inside.wait(5))
        self.assertIs(both._runner.cancel(), False)  # the primary's cancel misses; the stop is recorded
        self.assertEqual(both.ask("two").code, "busy")
        gate.set()
        thread.join(5)
        self.assertEqual((out[0].code, primary.asks, standby.asks), ("cancelled", ["one"], []))

    def test_job_sources_still_reads_the_wrapper_cancel(self):
        both = BrainStandby(FakePort(cancel=lambda: False), FakePort(cancel=lambda: True))
        turns = job_sources.BrainTurns(both, NS(register=lambda *_a: None))
        self.assertEqual((turns._cancel, turns._stoppable), (both._runner.cancel, True))
        self.assertFalse(both._lock.locked())


if __name__ == "__main__":
    unittest.main()
