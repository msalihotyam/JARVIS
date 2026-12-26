"""FUWARM1: whole conversations over the warm state, the brain port and the model pick, as their caller runs them.

The caller is WarmState with _warm_packet and _warm_done (E1WIRE2RL) and service_host._Pick (BRAINPICK3B). Only the
model run and the clock are fakes. The clock starts far from 0, so a time stamp that is not written shows.
"""
import tempfile
import unittest
from pathlib import Path

from jarvis import brain_menu, brain_warm, talk_topics_src
from jarvis.brain_port import BrainPort, Failure, Reply
from jarvis.brain_warm import OFF, Refused, State
from jarvis.face.service_host import _Pick
from tests.test_brain_menu import ROWS, catalog_file, row

START = 5000.0
MIN = 60.0
WORK, HOME = "Vergi iadesi", "Hafta sonu gezisi"   # topic titles as the user types them


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


class Cli:
    """The model run: each step is a session id to answer with, an exit code, an exception or a callable."""

    def __init__(self, clock):
        self.clock, self.steps, self.runs = clock, [], []

    def __call__(self, argv, stdin, timeout):
        self.runs.append(argv)
        self.clock.now += 2.0
        step = self.steps.pop(0)
        step = step() if callable(step) else step
        if isinstance(step, Exception):
            raise step
        if type(step) is int:
            return step, b"", None, False
        return 0, b"cevap", step, False


class Talk:
    """One run of the service over `root`: a second Talk on the same root is a restart."""

    def __init__(self, root, clock):
        self.clock, self.cli, self.state, self.turn = clock, Cli(clock), OFF, 0
        self.refused = []
        self.pick = _Pick(root, root / "provider-catalog.json")
        self.port = BrainPort(self.cli, self._argv(), object(), {}, clock, 60.0, 100_000)

    def _argv(self):
        def argv_for(session, _tools):
            return self.pick.begin(), session or ""
        argv_for.resumes = True
        return argv_for

    def put(self, new):
        if type(new) is Refused:
            self.refused.append(new.code)
        else:
            self.state = new

    def on(self, topic):
        self.put(brain_warm.turn_on(self.state, talk_topics_src._topic_id(topic), self.clock()))

    def ask(self, topic, *steps):
        """The model part of one turn: (topic, turn number, reply). Its end is told with done()."""
        self.cli.steps, chat = list(steps), talk_topics_src._topic_id(topic)
        held = brain_warm.session_for(self.state, chat, self.clock())
        self.turn += 1
        turn = self.turn
        self.put(brain_warm.begin(self.state, chat, self.clock(), turn))
        if not held or held != self.port._session:
            self.port.drop_session()
        reply = self.port.ask("soru %d" % turn)
        return topic, turn, reply, self.port._session or ""

    def done(self, asked):
        topic, turn, reply, session = asked
        ok = type(reply) is Reply and session != ""
        self.put(brain_warm.finish(self.state, talk_topics_src._topic_id(topic), ok, session if ok else "",
                                   self.clock(), turn))
        return reply

    def say(self, topic, *steps):
        return self.done(self.ask(topic, *steps))

    def tick(self):
        self.put(brain_warm.tick(self.state, self.clock()))

    def due(self):
        """The session a ping is due for now, or ""."""
        at = brain_warm.next_ping(self.state, self.clock())
        return self.state.session if at is not None and at <= self.clock() else ""

    def pinged(self, ok, session):
        self.put(brain_warm.pinged(self.state, ok, self.clock(), session))

    def resumed(self):
        """The session id each model run was asked to resume, in order."""
        return [session for _pick, session in self.cli.runs]


class FirstUseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.clock = Path(tmp.name), Clock()
        catalog_file(self.root / "provider-catalog.json", ROWS)
        self.talk = Talk(self.root, self.clock)

    def test_open_conversation_keeps_its_session_over_several_messages(self):
        talk = self.talk
        talk.on(WORK)
        for _ in range(3):
            self.assertIs(type(talk.say(WORK, "s-1")), Reply)
            self.clock.now += 4 * MIN
        self.assertEqual(talk.resumed(), ["", "s-1", "s-1"])
        self.assertEqual(talk.due(), "")          # 4 minutes after the last answer
        self.clock.now += 31.0
        self.assertEqual(talk.due(), "s-1")
        talk.pinged(True, "s-1")
        self.assertEqual(talk.due(), "")
        self.assertEqual((talk.state.on, talk.refused), (True, []))

    def test_model_or_effort_change_is_used_by_the_next_message_of_the_open_conversation(self):
        talk = self.talk
        talk.on(WORK)
        talk.say(WORK, "s-1")
        for family, efforts in brain_menu.menu(brain_menu.rows(self.root / "provider-catalog.json")).items():
            for effort in (*efforts, ""):         # every line the window offers; "" is the CLI's own default
                with self.subTest(family=family, effort=effort):
                    self.assertEqual(talk.pick.save(family, effort), (family, effort or None))
                    talk.say(WORK, "s-1")
                    self.assertEqual(talk.cli.runs[-1], ((family, effort or None), "s-1"))
        self.assertEqual(talk.refused, [])

    def test_model_change_while_the_answer_is_written_waits_for_the_next_message(self):
        talk = self.talk
        talk.pick.save("opus", "high")
        talk.on(WORK)
        talk.say(WORK, lambda: talk.pick.save("sonnet", "low") and "s-1")
        self.assertEqual(talk.pick.current(), ("opus", "high"))
        talk.say(WORK, "s-1")
        self.assertEqual(talk.cli.runs, [(("opus", "high"), ""), (("sonnet", "low"), "s-1")])

    def test_picked_effort_that_the_model_lost_falls_back_and_the_conversation_goes_on(self):
        talk = self.talk
        talk.pick.save("opus", "max")
        talk.on(WORK)
        talk.say(WORK, "s-1")
        catalog_file(self.root / "provider-catalog.json", [row("opus", ["low", "high"])])
        talk.say(WORK, "s-1")
        self.assertEqual(talk.cli.runs, [(("opus", "max"), ""), (None, "s-1")])

    def test_idle_conversation_closes_and_the_next_message_is_answered_fresh(self):
        talk = self.talk
        talk.on(WORK)
        talk.say(WORK, "s-1")
        self.clock.now += 20 * MIN - 1
        talk.tick()
        self.assertTrue(talk.state.on)
        self.clock.now += 1
        talk.tick()
        self.assertEqual((talk.state, talk.due()), (OFF, ""))
        self.assertIs(type(talk.say(WORK, "s-2")), Reply)
        self.assertEqual((talk.resumed(), talk.state), (["", ""], OFF))   # answered; warm stays off until asked for
        talk.on(WORK)
        talk.say(WORK, "s-3")
        talk.say(WORK, "s-3")
        self.assertEqual(talk.resumed()[2:], ["", "s-3"])

    def test_crashed_session_is_answered_again_and_the_conversation_stays_open(self):
        talk = self.talk
        talk.on(WORK)
        talk.say(WORK, "s-1")
        self.assertIs(type(talk.say(WORK, 1, "s-2")), Reply)      # the resume dies, the port asks once more
        talk.say(WORK, "s-2")
        self.assertEqual(talk.resumed(), ["", "s-1", "", "s-2"])
        self.assertIs(type(talk.say(WORK, OSError("gone"))), Failure)
        self.assertEqual((talk.state.on, talk.state.busy, talk.due()), (True, False, ""))
        self.assertIs(type(talk.say(WORK, None)), Reply)          # an answer that names no session
        self.assertEqual((talk.state.on, talk.state.busy), (True, False))
        talk.say(WORK, "s-4")
        talk.say(WORK, "s-4")
        self.assertEqual(talk.resumed()[4:], ["s-2", "", "", "s-4"])
        self.assertEqual(talk.refused, [])

    def test_second_conversation_never_sees_the_first_ones_session(self):
        talk = self.talk
        talk.on(WORK)
        talk.say(WORK, "work-1")
        talk.say(HOME, "home-1")                  # not opened: answered fresh, and warm ends
        self.assertEqual((talk.resumed(), talk.state), (["", ""], OFF))
        talk.on(HOME)
        talk.say(HOME, "home-2")
        talk.say(HOME, "home-2")
        talk.on(WORK)
        talk.say(WORK, "work-2")
        self.assertEqual(talk.resumed()[2:], ["", "home-2", ""])

    def test_late_end_of_an_old_answer_does_not_end_the_new_one(self):
        talk = self.talk
        talk.on(WORK)
        old = talk.ask(WORK, "work-1")            # answered, but its end is told late
        talk.on(HOME)
        talk.say(HOME, "home-1")
        talk.on(WORK)
        new = talk.ask(WORK, "work-2")
        talk.done(old)
        self.assertEqual((talk.state.busy, talk.state.session, talk.refused), (True, "", ["other_turn"]))
        talk.done(new)
        self.assertEqual((talk.state.busy, talk.state.session), (False, "work-2"))
        talk.say(WORK, "work-2")
        self.assertEqual(talk.resumed()[-1], "work-2")

    def test_late_failed_ping_of_the_first_conversation_keeps_the_second_one_open(self):
        talk = self.talk
        talk.on(WORK)
        talk.say(WORK, "work-1")
        self.clock.now += 5 * MIN
        pinged = talk.due()
        talk.on(HOME)
        talk.say(HOME, "home-1")
        talk.pinged(False, pinged)
        self.assertEqual((pinged, talk.state.session, talk.refused), ("work-1", "home-1", ["other_session"]))
        talk.say(HOME, "home-1")
        self.assertEqual(talk.resumed()[-1], "home-1")

    def test_restart_keeps_the_picked_model_and_starts_a_fresh_session(self):
        talk = self.talk
        self.assertEqual(talk.pick.save("sonnet", "medium"), ("sonnet", "medium"))
        talk.on(WORK)
        talk.say(WORK, "s-1")
        talk.ask(WORK, "s-1")                     # the service dies before this end is told
        again = Talk(self.root, self.clock)
        self.assertEqual((again.state, again.due()), (OFF, ""))
        again.on(WORK)
        again.say(WORK, "s-9")
        again.say(WORK, "s-9")
        self.assertEqual(again.cli.runs, [(("sonnet", "medium"), ""), (("sonnet", "medium"), "s-9")])
        self.assertEqual(again.refused, [])


class TurnNumberGuardTests(unittest.TestCase):
    CHAT = talk_topics_src._topic_id(WORK)

    def test_neg_turn_without_a_usable_number_is_refused(self):
        on = State(on=True, chat=self.CHAT, spoke=START, idle_from=START, touched=START)
        running = brain_warm.begin(on, self.CHAT, START, 5)
        self.assertEqual((running.busy, running.turn), (True, 5))
        for bad in (0, -1, True, 5.0, "5", None, 10 ** 13):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(brain_warm.begin(on, self.CHAT, START, bad), Refused("turn_invalid"))
                self.assertEqual(brain_warm.finish(running, self.CHAT, True, "s-1", START, bad), Refused("turn_invalid"))

    def test_neg_ping_end_that_names_no_exact_session_is_refused(self):
        class Name(str):
            pass

        held = State(on=True, chat=self.CHAT, session="s-1", spoke=START, idle_from=START, touched=START)
        for ok in (True, False):
            for bad in ("s-2", "", None, 1, b"s-1", Name("s-1")):
                with self.subTest(ok=ok, bad=repr(bad)):
                    self.assertEqual(brain_warm.pinged(held, ok, START, bad), Refused("other_session"))


if __name__ == "__main__":
    unittest.main()
