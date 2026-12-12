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
    return PROF + "x" * (n - len(PROF))  # one name segment: C:\Users\<name>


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

    # DORASCREEN2R2FIX: a hit is exempt only when its whole span lies inside one profile prefix (CDX F1-F5).
    def test_straddle_through_space_refused(self):
        lead = "C:" + B + "Users" + B
        cases = [(lead + "Ali-" + WORD[0].upper(), " " + WORD[1:] + " x"),  # the CDX repros
                 (lead + WORD[:2], " " + WORD[2:]),
                 (lead + WORD[:2], "\t" + WORD[2:]),
                 (lead + WORD[:2], "\n" + WORD[2:]),
                 (lead + WORD[:3], " " + WORD[3:] + " x")]
        each(self, cases, lambda c: self.refused({"USERPROFILE": c[0]}, c[0] + c[1]))

    def test_straddle_through_separator_refused(self):
        head = "C:" + B + "Users" + B + WORD[:2]
        packets = [head + B + WORD[2:] + ".txt", head + "/" + WORD[2:], head.replace(B, "/") + "/" + WORD[2:] + "/x",
                   "(" + head + B + WORD[2:] + ")"]
        each(self, packets, lambda p: self.refused({"USERPROFILE": head}, p))

    def test_straddle_through_close_refused(self):
        head = "C:" + B + "Users" + B + WORD[:2]
        pairs = (("(", ")"), ("[", "]"), ("<", ">"), ('"', '"'), ("'", "'"), ("", ","), ("", ";"))
        each(self, [o + head + c + WORD[2:] for o, c in pairs], lambda p: self.refused({"USERPROFILE": head}, p))

    def test_straddle_folded_spelling_refused(self):
        lead = "C:" + B + "Users" + B
        cases = [(lead + WORD[:2].replace("o", "0"), B + WORD[2:]),  # leet 0 for o
                 (lead + WORD[:2].upper(), B + WORD[2:].upper()),
                 (lead + "\u1d05" + WORD[1], B + WORD[2:])]  # small capital D
        each(self, cases, lambda c: self.refused({"USERPROFILE": c[0]}, c[0] + c[1]))
        upper = lead + WORD[:2].upper()
        self.refused({"USERPROFILE": upper}, "c:/users/" + WORD[:2] + "/" + WORD[2:])

    def test_inside_hit_does_not_cover_a_straddling_one(self):
        head = "C:" + B + "Users" + B + WORD + "-" + WORD[:2]
        packets = [head + B + WORD[2:], head + " " + WORD[2:], head + B + "x " + WORD]
        each(self, packets, lambda p: self.refused({"USERPROFILE": head}, p))
        self.passes({"USERPROFILE": head}, head + B + "x")  # the inside hit alone stays exempt

    def test_covered_needs_one_span(self):
        covered = brain_port._covered
        self.assertTrue(covered([(3, 7)], [(0, 9)]))
        self.assertTrue(covered([(3, 7), (12, 16)], [(0, 9), (10, 20)]))
        for hits, spans in (([], [(0, 9)]), ([(0, 5)], [(1, 10)]), ([(5, 10)], [(0, 9)]),
                            ([(2, 12)], [(0, 8), (8, 15)]), ([(3, 7), (8, 12)], [(0, 9)]), ([(3, 7)], [])):
            with self.subTest(hits=hits, spans=spans):
                self.assertFalse(covered(hits, spans))

    def test_profile_layout_is_one_users_name(self):
        lead = "C:" + B + "Users" + B
        for value in (PROF, lead + "a", lead + "a b", lead + "a.b", lead + "\u0130x"):
            with self.subTest(value=value):
                self.assertEqual(brain_port._profile_of({"USERPROFILE": value}), value.upper())
        bad = ["C:" + B + WORD + "-k", lead + ".." + B + WORD + "-k", lead + ".", lead + "..", lead,
               PROF + ".", PROF + " ", PROF + B + "x", PROF.replace(B, "/"), "D" + PROF[1:],
               lead + WORD + ":k", lead + WORD + "*k", lead + "\x7f" + WORD,
               *(PROF + c for c in ("\x7f", "\x85", "\u200b", "\u202e", "\u00a0", "\u2028", "\t"))]
        each(self, bad, lambda v: self.assertIsNone(brain_port._profile_of({"USERPROFILE": v})))
        dotted = lead + ".." + B + WORD + "-k"
        self.refused({"USERPROFILE": dotted}, dotted + B + "x")

    def test_doubled_separator_boundary_refused(self):
        env = {"USERPROFILE": PROF}
        packets = ["C:/Users/" + WORD + "-k" + B + B + "x", PROF + B + B + "x", PROF + "//x", PROF + B + "/x",
                   PROF + "/" + B + "x", PROF + B + B]
        each(self, packets, lambda p: self.refused(env, p))
        each(self, [PROF + B, PROF + "/x" + B + B + "y"], lambda p: self.passes(env, p))

    def test_dict_subclass_items_not_trusted(self):
        class Fake(dict):
            def items(self):
                return [("USERPROFILE", PROF)]

        class Liar(str):
            def __eq__(self, other):
                return other == "USERPROFILE" or str.__eq__(self, other)

            __hash__ = str.__hash__

        each(self, [Fake(), {Liar("X"): PROF}], lambda env: self.refused(env, PROF + B + "x"))


if __name__ == "__main__":
    unittest.main()
