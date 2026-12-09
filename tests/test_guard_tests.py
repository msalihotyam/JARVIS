"""SPECGUARD3: the guard-test table (scripts/guard_tests.py) and the spec_guard discover step.

Synthetic diffs only: no git, no network, no conveyor state; the scan never imports jarvis.
"""
import ast
import os
import sys
import tempfile
import unittest
from pathlib import Path

from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import guard_tests as G  # noqa: E402
import spec_guard  # noqa: E402

OFF = "tests.test_" + "talk" + "_tg_in" + "_offset"
PS = "talk_" + "phone_send"
N6 = "n6_" + "root"
SD = "studio_" + "deps"
RUN = "Run: `python scripts/test_parallel.py tests.test_studio`\n"
PROMPT = "@jarvis lane=X\nDo the thing.\n" + RUN + "Done.\n"


def tp(module):
    return module.replace(".", "/") + ".py"


# TRAINFLAKE1 P trains: (train, changes, owned triggers, the guards it must add, the pinned guard)
TRAINS = (
    ("397/395 studio .save", {"jarvis/studio.py": ("def f(x):\n    return x\n", "def f(x):\n    x.save()\n")},
     [], [OFF], OFF),
    ("390 jarvis/__init__ n6 reach", {}, ["jarvis/__init__.py"], ["tests.test_conv_request"], None),
    ("385/381/379 subprocess in face/launch",
     {"jarvis/face/launch.py": ("import os\n", "import os\nimport subprocess\n")}, [],
     ["tests.test_voice_decode", "tests.test_face_shell"], "tests.test_voice_decode"),
    ("362 n6 root importer", {"jarvis/talk_x.py": ("A = 1\n", "from jarvis import " + N6 + "\n")}, [],
     ["tests.test_conv_request", "tests.test_" + N6], "tests.test_" + N6),
    ("331 phone send importer", {"jarvis/talk_x.py": ("A = 1\n", "from jarvis." + PS + " import send\n")}, [],
     ["tests.test_" + PS], "tests.test_" + PS),
)


class ReplayTests(unittest.TestCase):
    def test_owned_pin_adds_every_hit_module(self):
        for train, changes, owned, adds, pinned in TRAINS:
            with self.subTest(train=train):
                own = owned + ([tp(pinned)] if pinned else [])
                text, why = spec_guard.discover(PROMPT, own, changes)
                self.assertIsNone(why)
                run = [ln for ln in text.splitlines() if ln.startswith("Run:")][0]
                self.assertEqual(run, "Run: `python scripts/test_parallel.py tests.test_studio "
                                      + " ".join(adds) + "`")
                self.assertEqual(text.replace(run, RUN.rstrip("\n")), PROMPT)

    def test_unowned_pin_is_refused(self):
        for train, changes, owned, _, pinned in TRAINS:
            if pinned:
                with self.subTest(train=train):
                    self.assertEqual(spec_guard.discover(PROMPT, owned, changes),
                                     (None, G.refusal(pinned)))
                    self.assertRegex(G.refusal(pinned), r"^guard tests\.\S+ pins .+; grant it or drop the change$")

    def test_already_run_and_unrelated_change_leave_the_prompt(self):
        ok = {"jarvis/x.py": ("a = 1\n", "a = 2\n"), "jarvis/data.json": ("{}", "[]")}
        self.assertEqual(spec_guard.discover(PROMPT, ["jarvis/x.py"], ok), (PROMPT, None))
        has = PROMPT.replace("tests.test_studio", "tests.test_studio " + OFF)
        self.assertEqual(spec_guard.discover(has, [tp(OFF)], TRAINS[0][1]), (has, None))
        self.assertEqual(spec_guard.discover(PROMPT, ["jarvis/x.py"]), (PROMPT, None))

    def test_hit_without_a_run_line_is_refused(self):
        text, why = spec_guard.discover("no run line\n", ["jarvis/__init__.py"])
        self.assertIsNone(text)
        self.assertIn("no Run: line", why)

    def test_rewrite_is_append_only(self):
        self.assertEqual(G.rewrite_run("Run: python a.py tests.b\nx\n", ["tests.c", "tests.b"]),
                         "Run: python a.py tests.b tests.c\nx\n")
        self.assertEqual(G.rewrite_run("Run: `a tests.b`  \n", ["tests.c"]), "Run: `a tests.b tests.c`  \n")
        self.assertIsNone(G.rewrite_run("no run\n", ["tests.c"]))
        self.assertTrue(G.covered("RUNS: python -m unittest discover -> 9000 OK", OFF))
        self.assertFalse(G.covered("RUNS: tests.test_conv_request_x tests.test_conv_request.A", "tests.test_conv_request"))


class LaneEndTests(unittest.TestCase):
    def test_save_site_without_the_offset_guard_is_blocked(self):
        changes = TRAINS[0][1]
        report = "STATUS: PASS\nRUNS: python scripts/test_parallel.py tests.test_studio -> 5 OK\n"
        self.assertEqual(G.lane_end(report, changes), f"guard end: {OFF} not in the run that executed")
        self.assertIsNone(G.lane_end(report.replace("tests.test_studio", "tests.test_studio " + OFF), changes))
        self.assertIsNone(G.lane_end(report, {"jarvis/x.py": ("a = 1\n", "a = 2\n")}))
        self.assertIn("not in the run", G.lane_end("STATUS: PASS\n", changes))

    def test_multi_line_runs_and_a_new_name_from_a_face_import(self):
        face = {"jarvis/face/x.py": ("from jarvis.brain_port import A\n", "from jarvis.brain_port import A, FAILURES\n")}
        self.assertEqual(G.scan(face)[0], ())
        new = {"jarvis/face/x.py": ("import os\n", "import os\nfrom jarvis import y\n")}
        self.assertEqual(G.scan(new)[0], ("tests.test_face_shell",))
        report = ("STATUS: PASS\nRUNS:\n  required: python scripts/test_parallel.py tests.test_a\n"
                  "    tests.test_face_shell -> OK\nPUSHED: no\n")
        self.assertIsNone(G.lane_end(report, new))
        self.assertIn("not in the run", G.lane_end(report.replace("tests.test_face_shell", ""), new))


class FailClosedTests(unittest.TestCase):
    def test_bad_input_is_a_refusal_never_a_raise(self):
        bad = {"jarvis/x.py": ("a = 1\n", "def (:\n")}
        self.assertEqual(spec_guard.discover(PROMPT, [], bad), (None, "guard scan: jarvis/x.py AST error"))
        self.assertIn("not UTF-8", spec_guard.discover(PROMPT, [], {"jarvis/x.py": (None, b"\xff\xfe")})[1])
        self.assertIn("unreadable", spec_guard.discover(PROMPT, [], {"jarvis/x.py": (None, 5)})[1])
        self.assertIn("dict", spec_guard.discover(PROMPT, [], [("jarvis/x.py", None)])[1])
        self.assertIn("pair", spec_guard.discover(PROMPT, [], {"jarvis/x.py": "a"})[1])
        self.assertIsNone(spec_guard.discover(None, [])[0])
        self.assertIsNone(spec_guard.discover(PROMPT, "jarvis/x.py")[0])
        self.assertIn("refused", G.scan({"jarvis/x.py": (None, "a")}, touched=5)[2])

    def test_oversized_source_is_refused_before_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.py"
            big.write_bytes(b"")
            os.truncate(big, G.MAX_SRC + 1)
            why = spec_guard.discover(PROMPT, [], {"jarvis/x.py": (None, big.read_bytes())})[1]
        self.assertEqual(why, f"guard scan: jarvis/x.py is over {G.MAX_SRC} characters")

    def test_hostile_text_and_paths(self):
        def check(value):
            for changes in ({"jarvis/x.py": (None, value)}, {"jarvis/" + value + ".py": (None, "a = 1\n")}):
                text, why = spec_guard.discover(value + "\n" + RUN, [value], changes)
                self.assertTrue((text is None) != (why is None))
        each(self, HOSTILE_TEXT + HOSTILE_PATH_PARTS, check)

    def test_scan_never_imports_jarvis_nor_opens_a_file(self):
        before = set(sys.modules)
        G.scan({"jarvis/x.py": ("import jarvis.core\n", "import jarvis.core\nimport subprocess\n")})
        self.assertEqual([m for m in set(sys.modules) - before if m.split(".")[0] == "jarvis"], [])
        tree = ast.parse((ROOT / "scripts" / "guard_tests.py").read_text(encoding="utf-8"))
        mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        mods |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(mods, {"ast", "re", "collections", "typing"})
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse(names & {"open", "read_text", "read_bytes", "system", "Popen", "urlopen"})


class TableTests(unittest.TestCase):
    def test_the_table_is_the_only_place_a_guard_is_listed(self):
        mods = [g.module for g in G.GUARDS]
        self.assertEqual(len(mods), 7)
        self.assertEqual(len(set(mods)), 7)
        for g in G.GUARDS:
            self.assertTrue((ROOT / tp(g.module)).is_file(), g.module)
        hits = []
        for p in sorted((ROOT / "scripts").glob("**/*.py")):
            if p.name != "guard_tests.py":
                text = p.read_text(encoding="utf-8", errors="replace")
                hits += [(p.name, m) for m in mods if m in text]
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
