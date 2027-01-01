"""PROJE2E1: ten slices from the approved plan to the folder of the delivery, as he sees them in this PC's own window.

Real: the service of service_host.build with its loopback server, the window over 127.0.0.1, the child of
jarvis.work_proc in a process of its own, its driver, ledger, gates, checks and finish. Given: the writer and the
reviewer are two small local programs. No model, no network."""
import json
import unittest
from pathlib import Path

from jarvis import clarify, job_sources, work_brief_store, work_deliver, work_plan
from jarvis.memory import SQLiteMemoryStore
from tests import test_live_chain as chain  # modules, never a test class by name: the loader would run it here
from tests import test_live_resume as tlr
from tests import test_own_window as own_window
from tests import test_start_chain as start

COUNT = 10
REVISED, RESTARTED, PAUSED = 3, 6, 8  # the slices something happens to
DEMO = "ekran okunaklı"

# Both programs know the slice by "<<parca NN>>" in the line of its goal, and count its tries in their own log.
# The writer holds the file "writing" open until its process ends: Windows lets nobody remove it before that.
# What a try adds ends in a mark, its slice and its try ("1  # 05 try 1"). The reviewer logs it out of the diff it was
# given, never out of the goal, so the log tells whose text it read.
# scenario.json is written before the first writer starts. A writer that hangs goes on once the file "go" exists: it
# only asks for that name, so making the file can never meet an open one.
WRITER = '''import json, os, pathlib, re, sys, time
here = pathlib.Path(__file__).parent
task = sys.stdin.read()
number = re.search(r"Goal of this slice: .*<<parca (\\d\\d)>>", task)[1]
log = here / "claude.log"
tries = [json.loads(line)["slice"] for line in log.read_text("utf-8").splitlines()] if log.exists() else []
todo = json.loads((here / "scenario.json").read_text("utf-8"))
held = os.open(here / "writing", os.O_CREAT | os.O_WRONLY)
adds = "2" if number in todo["wrong"] and number not in tries else "1"
mark = f"{adds}  # {number} try {tries.count(number) + 1}"
for name, text in todo["files"][number].items():
    path = pathlib.Path.cwd() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.replace("+ 1", "+ " + mark), "utf-8", newline="")
with open(log, "a", encoding="utf-8") as out:
    out.write(json.dumps({"slice": number, "task": task}) + "\\n")
for _ in range(1200):
    if number not in todo["hang"] or os.path.exists(here / "go"):
        break
    time.sleep(0.1)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done"}))
'''
REVIEWER = '''import json, pathlib, re, sys
here = pathlib.Path(__file__).parent
prompt = sys.stdin.read()
number = re.search(r"Goal of this slice: .*<<parca (\\d\\d)>>", prompt)[1]
log = here / "codex.log"
tries = [json.loads(line)["slice"] for line in log.read_text("utf-8").splitlines()] if log.exists() else []
todo = json.loads((here / "scenario.json").read_text("utf-8"))
review = todo["no" if number in todo["refused"] and number not in tries else "yes"]
adds = re.findall(r"^\\+    return \\S+ \\+ (.*)$", prompt, re.M)
with open(log, "a", encoding="utf-8") as out:
    out.write(json.dumps({"slice": number, "task": prompt, "adds": adds}) + "\\n")
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(review)}}))
'''


def name(number):
    return f"{number:02d}"


def mark(number, attempt=1):
    """What a right try of this slice adds, as the writer puts it there."""
    return f"1  # {name(number)} try {attempt}"


def files(number):
    """One slice: a module that stands on the one before it, and its test. The writer puts its mark behind the "+ 1"."""
    before = f"from part_{name(number - 1)} import value as before\n\n\n" if number > 1 else ""
    body = f"{before}def value():\n    return {'before()' if before else '0'} + 1\n"
    return {f"part_{name(number)}.py": body,
            f"tests/test_part_{name(number)}.py": (
                f"import unittest\n\nfrom part_{name(number)} import value\n\n\nclass PartTest(unittest.TestCase):\n"
                f"    def test_value(self):\n        self.assertEqual(value(), {number})\n")}


def entries(text):
    """The whole lines of a log; the last one has no end yet while its program is still writing it."""
    return [json.loads(line) for line in text.split("\n")[:-1]]


NUMBERS = range(1, COUNT + 1)
FILES = {number: files(number) for number in NUMBERS}


def without_inherited_tests(case):
    """Takes out of a harness, and so of each class on it, every test of its parents: those run in their own module."""
    for test in unittest.defaultTestLoader.getTestCaseNames(case):
        if test not in vars(case):
            setattr(case, test, None)
    return case


@without_inherited_tests
class TenSlicesCase(own_window.WindowCase, start.RealChildTest):
    def setUp(self):
        super().setUp()
        self.patch(job_sources, "reviewer_present", return_value=True)
        self.fakes = self.temp / "fakes"
        (self.fakes / "claude.py").write_text(WRITER, encoding="utf-8")
        (self.fakes / "codex.py").write_text(REVIEWER, encoding="utf-8")
        self.scenario()
        self.taken = set()  # the cards he has answered
        folder = str(self.temp / "projects" / "on-parca")
        self.brief = clarify.ProjectBrief(
            goal="count to ten", users="me", platform="Windows", target_location=folder,
            definition_of_done="each part adds one",
            acceptance_examples=(clarify.AcceptanceExample("part 10 gives 10", check="unit test"),
                                 clarify.AcceptanceExample(DEMO, check="aç ve bak", manual=True)),
            constraints="none", out_of_scope="a window", data_sensitivity="private", outgoing_or_money=False)
        self.plan = self.ten(sessions=24)

    def scenario(self, **more):
        """What the two programs do: wrong and refused count for the first try of a slice only. Called only while none
        of them runs: Windows refuses to write over a file that another process has open."""
        finding = {**chain.BLOCKER["findings"][0], "file": f"part_{name(REVISED)}.py"}
        told = {"files": {name(n): FILES[n] for n in NUMBERS}, "refused": [], "wrong": [], "hang": [],
                "yes": chain.PASS, "no": {**chain.BLOCKER, "findings": [finding]}, **more}
        (self.fakes / "scenario.json").write_text(json.dumps(told), encoding="utf-8")

    def ten(self, sessions):
        targets = tuple(target for n in NUMBERS for target in FILES[n])
        return chain.Plan(
            goal=self.brief.goal, project_root=self.brief.target_location,
            slices=tuple(chain.PlanSlice(f"S{n}", f"adds one <<parca {name(n)}>>", tuple(FILES[n]), (f"contract-{n}",))
                         for n in NUMBERS),
            targets=targets, connector_classes=(), operation_classes=(),
            checks=tuple(chain.PlanCheck(f"contract-{n}", ("python", "-m", "unittest", f"tests.test_part_{name(n)}"),
                                         60, 4096, ()) for n in NUMBERS),
            budgets=chain.PlanBudget(worker_sessions=sessions, revisions_per_slice=2, failed_slices=1,
                                     wall_clock_seconds=7200, model_calls=60),
            child_count=COUNT, expires_at=4102444800, new_dependencies=())

    # ---- what he sees and does, all of it in the window over loopback

    def serve(self, **more):
        self.boot(intake=start.RealIntake(self), work=self.real, store=lambda: self.store, output_folder=self.out, **more)
        self.window = self.connect(self.remote(self.keep["key"]))

    def waits(self, check, what):
        """A condition, never a duration: it gives up only when no writer began for a whole turn."""
        began, got = -1, None
        while not got and began < len(self.written()):
            began = len(self.written())
            got = self.pump(self.window, check, 240.0)
        self.assertTrue(got, f"{what}: {[r.text[:60] for r in self.window._vm.rows][-3:]} {self.written()}")
        return got

    def card(self, *words):
        """The open question with these words that he has not answered yet, drawn in the window."""
        def found():
            return next((c for c in self.window._vm.open_cards if c not in self.taken and self.window._cards.get(c)), None)
        card = self.waits(found, f"a card: {words}")
        text = next(r.text for r in self.window._vm.rows if r.card_id == card)
        for word in words:
            self.assertIn(word, text)
        return card

    def says_yes(self, card):
        self.taken.add(card)
        self.window.cardTap(card, "approve")

    def go(self, run):
        self.waits(lambda: self.shown(self.window, run).get("go"), "the button of the row")
        self.window.goJob(run)

    def begun(self):
        """Başlat, his yes to the plan of ten slices, "Gerçekten çalıştır" -> the run."""
        self.serve()
        item = self.waits(lambda: self.window._vm.remaining_ids, "the row in Kalanlar")[0]
        work_brief_store.write_brief(self.state, item, self.brief, clarify.brief_hash(self.brief))
        self.window.startRemaining(item)
        plan = self.card()
        self.assertEqual((self.written(), self.judged()), ([], []))
        self.says_yes(plan)
        self.go("item-" + item)
        return "item-" + item

    def says(self, words):
        self.waits(lambda: self.reads(self.window, words), words)

    # ---- what the programs and the disk tell

    def log(self, program):
        path = self.fakes / f"{program}.log"
        return entries(path.read_text(encoding="utf-8")) if path.exists() else []

    def written(self):
        return [int(entry["slice"]) for entry in self.log("claude")]

    def reviewed(self):
        return [int(entry["slice"]) for entry in self.log("codex")]

    def judged(self):
        """Each review: the slice of its goal, and the mark (slice and try) in the text it was given."""
        return [(int(entry["slice"]), *entry["adds"]) for entry in self.log("codex")]

    def modes(self):
        return [call[call.index("--mode") + 1] for call in self.real.calls]

    def ended(self, run):
        """The state the ledger of the child holds."""
        call = self.real.calls[-1]
        return SQLiteMemoryStore(Path(call[call.index("--db") + 1])).latest_work_run(run).state.value

    @property
    def deliveries(self):
        return list(Path(self.folders["live_delivery_root"]).iterdir())

    def delivered(self, run, judged):
        """He accepts the result, which these reviews stand behind -> one folder with all ten parts, each as its last
        review read it, and its page."""
        card = self.card(DEMO)
        self.assertEqual(self.judged(), judged)
        self.assertEqual(self.deliveries, [])  # nothing before his word
        self.says_yes(card)
        self.says("teslim edildi")
        self.assertEqual(self.ended(run), "done")
        folder, = self.deliveries
        self.assertTrue(folder.name.endswith(f"-teslim-{run}"), folder.name)
        result, last = folder / work_deliver.RESULT, dict(judged)
        for number in NUMBERS:
            for path, text in FILES[number].items():
                self.assertEqual((result / path).read_bytes().decode("utf-8"),
                                 text.replace("+ 1", "+ " + last[number]), path)
        self.assertEqual({p.relative_to(result).as_posix() for p in result.rglob("*.py")},
                         {path for number in NUMBERS for path in FILES[number]})
        self.assertEqual((self.out / f"teslim-{run}.md").read_bytes(), (folder / work_deliver.PAGE).read_bytes())

    def refusals(self):
        return work_plan.validate(self.plan, self.plan.project_root, jarvis_repo=False, size="large")

    @staticmethod
    def tries(number):
        """The writer's sessions before this slice."""
        return [n for n in range(1, number) for _ in range(2 if n == REVISED else 1)]

    @staticmethod
    def reviews(number, unread=None):
        """The reviews before this slice: both tries of slice 3, the second one of the slice whose first one no
        reviewer got to read, the only one of every other."""
        return [(n, mark(n, attempt)) for n in range(1, number)
                for attempt in ((1, 2) if n == REVISED else (2,) if n == unread else (1,))]


class LogTest(unittest.TestCase):
    def test_neg_a_line_still_being_written_is_not_read(self):
        self.assertEqual(entries('{"slice": "01"}\n{"slice": "0'), [{"slice": "01"}])
        self.assertEqual(entries('{"slice": "01"}\n{"slice": "02"}\n'), [{"slice": "01"}, {"slice": "02"}])


class InheritedTest(unittest.TestCase):
    def test_neg_no_inherited_test_runs_here(self):
        names = unittest.defaultTestLoader.getTestCaseNames
        for case in (SessionLimitTest, DeliveryTest, RestartTest):
            with self.subTest(case.__name__):
                self.assertEqual(names(case), [test for test in vars(case) if test.startswith("test")])
        self.assertEqual(names(TenSlicesCase), [])
        self.assertTrue(names(start.RealChildTest))  # the parent keeps its own

        class Parent(unittest.TestCase):
            def test_added_later(self):
                """The next test somebody writes there."""

        @without_inherited_tests
        class Harness(Parent):
            def test_own(self):
                """A test of the class itself stays."""

        self.assertEqual((names(Harness), names(Parent)), (["test_own"], ["test_added_later"]))


class SessionLimitTest(TenSlicesCase):  # one class for each test: the runner shares out classes
    def test_neg_the_run_stops_at_its_session_limit(self):
        """Twenty sessions, a writer and a reviewer for each slice: the one revision uses up those of slice 10."""
        self.plan = self.ten(sessions=2 * COUNT)
        self.assertEqual(self.refusals(), [])
        self.scenario(refused=[name(REVISED)])
        run = self.begun()
        card = self.card(f"{REVISED}/{COUNT}. parça", "bir daha dene")
        self.assertEqual(self.judged(), [*self.reviews(REVISED), (REVISED, mark(REVISED))])
        self.says_yes(card)
        self.waits(lambda: self.live(self.window, "done").get("title", "").endswith(
            " · Oturumlar bitti; yeniden ekle: küçük adım ya da çok oturum"),
            "the run stands, and says that its sessions are used up")
        self.assertEqual(self.written(), self.tries(COUNT))
        self.assertEqual(self.reviewed(), self.tries(COUNT))
        self.assertEqual(self.judged(), self.reviews(COUNT))
        self.assertEqual(len(self.log("claude")) + len(self.log("codex")), 2 * COUNT)
        self.assertEqual(self.ended(run), "blocked:budget")
        self.assertFalse(self.window._vm.open_cards)
        self.assertEqual((self.deliveries, list(self.out.iterdir())), ([], []))
        self.assertFalse(self.reads(self.window, "teslim edildi"))


class DeliveryTest(TenSlicesCase):
    def test_ten_slices_are_delivered(self):
        """The reviewer refuses slice 3 once, the check of slice 8 fails once: each time he gives one more round."""
        self.assertEqual(self.refusals(), [])
        self.scenario(refused=[name(REVISED)], wrong=[name(PAUSED)])
        run = self.begun()
        for number, its_own in ((REVISED, [(REVISED, mark(REVISED))]), (PAUSED, [])):  # a failed check has no review
            card = self.card(f"{number}/{COUNT}. parça", "bir daha dene")
            self.assertEqual(self.written(), [*self.tries(number), number])  # it waits for him, no later slice began
            self.assertEqual(self.judged(), [*self.reviews(number), *its_own])
            self.says_yes(card)
        self.delivered(run, self.reviews(COUNT + 1, unread=PAUSED))  # of 3 and 8 it accepted the second try
        self.assertEqual(self.written(), [1, 2, 3, 3, 4, 5, 6, 7, 8, 8, 9, 10])
        self.assertEqual(self.reviewed(), [1, 2, 3, 3, 4, 5, 6, 7, 8, 9, 10])  # the failed check of 8 had no review
        self.assertEqual(self.modes().count("again"), 2)


class RestartTest(TenSlicesCase):
    def cut(self):
        """Ends the driver; its writer, which no job object ends with it, ends by itself once "go" is there."""
        self.end_children()
        self.assertFalse(self.writer_ended(), "no writer was left to write")
        (self.fakes / "go").touch(exist_ok=False)
        self.assertTrue(self.pump(self.window, self.writer_ended, 60.0), "the writer lives on")

    def writer_ended(self):
        try:
            (self.fakes / "writing").unlink()
        except PermissionError:  # its process still holds it
            return False
        return True

    def test_a_restart_in_slice_six_loses_no_slice(self):
        """The PC goes down while slice 6 is written; "Devam et" goes on there."""
        self.scenario(hang=[name(RESTARTED)])
        run = self.begun()
        self.waits(lambda: RESTARTED in self.written(), "slice 6 is being written")
        self.cut()
        self.host.stop(5.0)
        self.serve(root=self.root)
        self.assertEqual(self.waits(lambda: self.shown(self.window, run).get("go"), "the cut run"), tlr.CUT_ASK)
        self.assertEqual(self.written(), [1, 2, 3, 4, 5, 6])  # nothing goes on by itself
        self.go(run)
        self.delivered(run, [(n, mark(n, 2 if n == RESTARTED else 1)) for n in NUMBERS])  # the cut try had no review
        self.assertEqual(self.written(), [1, 2, 3, 4, 5, 6, 6, 7, 8, 9, 10])
        self.assertEqual(self.reviewed(), list(NUMBERS))
        self.assertEqual(self.modes().count("resume"), 1)


if __name__ == "__main__":
    unittest.main()
