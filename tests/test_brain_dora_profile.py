"""DORASCREEN2: the brain Dora screen skips only the exact USERPROFILE prefix at a path start.

The profile here is a fake built at run time; the screen word is spelled through
brain_port.PROFILE_WORD. Fakes only: no process, no model, no network, no real talk/ folder.
"""

import contextlib
import hashlib
import io
import json
import threading
import unittest

from jarvis import brain_port, dora_screen
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each, narrow_stdout

B = chr(92)
WORD = brain_port.PROFILE_WORD
PROF = "C:" + B + "Users" + B + WORD + "-k"
SK = "sk-" + "ant-" + "api03-" + "A1b2" * 6


class Runner:
    """Fake brain CLI: records stdin; no process, no model."""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []

    def __call__(self, argv, stdin=None, timeout=None):
        with self.lock:
            self.calls.append(stdin)
        return 0, "cevap tamam".encode("utf-8"), None, False


def make(env, runner=None):
    return brain_port.BrainPort(runner or Runner(), lambda *_a: ["fake-brain"], "tool", env, lambda: 0.0, 30, 10**6)


def long_profile(n):
    s = (PROF + B + ("notes" + B) * 60)[: n - 1].rstrip(B)
    return s + "x" * (n - len(s))


class DoraProfileTests(unittest.TestCase):
    def passes(self, env, packet):
        runner = Runner()
        port = make(env, runner)
        reply = port.ask(packet)
        self.assertIs(type(reply), brain_port.Reply, (port.dora_reason, len(packet)))
        self.assertEqual(runner.calls, [packet.encode("utf-8")])  # the runner gets the original bytes
        return port

    def refused(self, env, packet):
        runner = Runner()
        port = make(env, runner)
        reply = port.ask(packet)
        self.assertEqual(getattr(reply, "code", None), "dora", len(packet))
        self.assertEqual(reply.text, brain_port.FAILURES["dora"])
        self.assertEqual(runner.calls, [])
        return port

    def test_profile_path_passes(self):
        env = {"USERPROFILE": PROF}
        packets = [
            PROF + B + "notes.txt",
            PROF.lower().replace(B, "/") + "/a.txt",
            PROF.upper() + B + "x",
            "C:/Users" + B + WORD.upper() + "-K/x",
            "dosya: " + PROF + B + "a b.txt ve (" + PROF + ")",
            '"' + PROF + '"',
            PROF,
            "path=" + PROF + "/x",
            "a," + PROF + ";",
            "x\n" + PROF + B + "y",
            "[" + PROF + "] <" + PROF + ">",
        ]
        each(self, packets, lambda p: self.passes(env, p))
        each(self, packets, lambda p: self.refused({}, p))  # the same text without a profile is refused

    def test_word_after_prefix_refused(self):
        env = {"USERPROFILE": PROF}
        packets = [
            PROF + B + WORD + ".txt",
            PROF + "/sub/" + WORD,
            PROF + B + "x " + WORD,
            WORD + " " + PROF,
            PROF + B + "x " + WORD.upper(),
        ]
        each(self, packets, lambda p: self.refused(env, p))

    def test_off_path_start_refused(self):
        env = {"USERPROFILE": PROF}
        packets = [
            "D:" + B + "copy" + B + PROF + B + "x",  # mid-path
            "x" + PROF + B + "y",  # glued to letters
            "D:/copy/" + PROF,
            WORD,  # bare word
            "selam " + WORD,
            PROF + "x" + B + "y",  # a longer folder name, no separator after the prefix
            PROF + ".txt",
            PROF + B + "a " + "D:" + B + "x" + B + PROF,  # two occurrences, the second mid-path
            PROF.replace(B, B + B) + B + B + "x",  # doubled backslashes do not count
            json.dumps({"p": PROF + B + "x"}),
        ]
        each(self, packets, lambda p: self.refused(env, p))

    def test_runner_gets_original_bytes(self):
        packet = "bak " + PROF + B + "notlar.txt"
        runner = Runner()
        self.assertIs(type(make({"USERPROFILE": PROF}, runner).ask(packet)), brain_port.Reply)
        self.assertEqual(runner.calls, [packet.encode("utf-8")])
        self.assertNotIn(brain_port.PROFILE_TOKEN.encode("utf-8"), runner.calls[0])

    def test_bad_env_gives_no_exemption(self):
        class S(str):
            pass

        packet = PROF + B + "x"
        envs = [
            {},
            {"userprofile": PROF},
            {S("USERPROFILE"): PROF},
            {"USERPROFILE": S(PROF)},
            {"USERPROFILE": "Users" + B + WORD + "-k"},  # relative
            {"USERPROFILE": "C:" + WORD + "-k"},  # drive-relative
            {"USERPROFILE": B + B + "srv" + B + "Users" + B + WORD + "-k"},  # UNC
            {"USERPROFILE": B + B + "?" + B + PROF},
            {"USERPROFILE": PROF + B},
            {"USERPROFILE": PROF + "\x00"},
            {"USERPROFILE": PROF + "\r"},
            {"USERPROFILE": PROF + "\n"},
            {"USERPROFILE": PROF.encode("utf-8")},
            {"USERPROFILE": True},
            {"USERPROFILE": None},
            {"USERPROFILE": ""},
        ]
        each(self, envs, lambda env: self.refused(env, packet))
        over = long_profile(brain_port.PROFILE_MAX + 1)
        self.refused({"USERPROFILE": over}, over + B + "x")
        edge = long_profile(brain_port.PROFILE_MAX)
        self.passes({"USERPROFILE": edge}, edge + B + "x")

    def test_hostile_env_values_stay_typed(self):
        def check(value):
            for env in ({"USERPROFILE": value}, {"USERPROFILE": PROF + value}, {"USERPROFILE": "C:" + B + value}):
                reply = make(env).ask(PROF + B + value)
                self.assertIn(type(reply), (brain_port.Reply, brain_port.Failure))

        each(self, list(HOSTILE_TEXT) + list(HOSTILE_PATH_PARTS), check)

    def test_profile_read_once(self):
        env = {"USERPROFILE": PROF}
        runner = Runner()
        port = make(env, runner)
        env["USERPROFILE"] = "D:" + B + "other"
        self.assertIs(type(port.ask(PROF + B + "x")), brain_port.Reply)
        env.clear()
        self.assertIs(type(port.ask(PROF + B + "y")), brain_port.Reply)
        late = {}
        port = make(late)
        late["USERPROFILE"] = PROF
        self.assertEqual(getattr(port.ask(PROF + B + "x"), "code", None), "dora")

    def test_ordinal_upper_not_casefold(self):
        dotted = "C:" + B + "Users" + B + WORD + "-\u0130"  # İ: upper keeps length, casefold does not
        self.passes({"USERPROFILE": dotted}, "c:/users/" + WORD.upper() + "-\u0130/x")
        sharp = "C:" + B + "Users" + B + WORD + "-\u00df"  # ß: upper changes length, no exemption
        self.refused({"USERPROFILE": sharp}, sharp + B + "x")
        self.refused({"USERPROFILE": sharp}, "C:" + B + "Users" + B + WORD + "-SS" + B + "x")
        self.refused({"USERPROFILE": PROF}, PROF[:-1] + "\u212a" + B + "x")  # Kelvin sign is not k
        self.refused({"USERPROFILE": PROF}, "\uff23:" + PROF[2:] + B + "x")  # fullwidth C, no NFKC

    def test_secret_and_other_refusals_never_exempt(self):
        env = {"USERPROFILE": PROF}
        self.assertEqual(self.refused(env, PROF + B + "x " + SK).dora_reason, "secret")
        self.assertEqual(self.refused(env, SK + " " + PROF).dora_reason, "secret")
        runner = Runner()
        port = make(env, runner)
        version, _shapes, _words = dora_screen.load_deny()
        port._deny = (version, [], [])  # an empty list: the screen doubts it
        self.assertEqual(getattr(port.ask(PROF + B + "x"), "code", None), "dora")
        self.assertTrue(port.dora_reason.startswith("doubt"), port.dora_reason)
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.refused(env, PROF + B + "x 1234567812345678").dora_reason, "deny")

    def test_token_passes_the_full_list(self):
        self.passes({}, brain_port.PROFILE_TOKEN + B + "x")

    def test_log_has_length_and_hash_only(self):
        err = io.StringIO()
        with narrow_stdout() as out, contextlib.redirect_stderr(err):
            with self.assertLogs("jarvis.brain_port", "INFO") as logs:
                port = make({"USERPROFILE": PROF})
                port.ask(PROF + B + "x")
                port.ask(PROF + B + WORD)
            out.flush()
            self.assertEqual(out.buffer.getvalue(), b"")
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(logs.records), 1, logs.output)
        line = logs.output[0]
        self.assertIn(str(len(PROF)), line)
        self.assertIn(hashlib.sha256(PROF.encode("utf-8")).hexdigest(), line)
        self.assertNotIn((WORD + "-k").casefold(), line.casefold())  # the profile folder name never shows
        self.assertNotIn("users", line.casefold())
        self.assertNotIn(WORD, port.dora_reason.casefold())
        with self.assertNoLogs("jarvis.brain_port"):
            make({"USERPROFILE": "Users" + B + WORD})


if __name__ == "__main__":
    unittest.main()
