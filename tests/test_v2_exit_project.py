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
SYNCHRONIZE, PROCESS_TERMINATE = 0x00100000, 0x0001  # the rights to wait for a process and to end it

# Both programs know the slice by "<<parca NN>>" in the line of its goal, and count its tries in their own log.
WRITER = '''import json, os, pathlib, re, sys, time
here = pathlib.Path(__file__).parent
task = sys.stdin.read()
number = re.search(r"Goal of this slice: .*<<parca (\\d\\d)>>", task)[1]
log = here / "claude.log"
tries = [json.loads(line)["slice"] for line in log.read_text("utf-8").splitlines()] if log.exists() else []
todo = json.loads((here / "scenario.json").read_text("utf-8"))
wrong = number in todo["wrong"] and number not in tries
for name, text in todo["files"][number].items():
    path = pathlib.Path.cwd() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.replace("+ 1", "+ 2") if wrong else text, "utf-8", newline="")
with open(log, "a", encoding="utf-8") as out:
    out.write(json.dumps({"slice": number, "task": task, "pid": os.getpid()}) + "\\n")
for _ in range(1200):
    if number not in json.loads((here / "scenario.json").read_text("utf-8"))["hang"]:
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
with open(log, "a", encoding="utf-8") as out:
    out.write(json.dumps({"slice": number, "task": prompt}) + "\\n")
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(review)}}))
'''


def name(number):
    return f"{number:02d}"


def files(number):
    """One slice: a module that stands on the one before it, and its test."""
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


class TenSlicesCase(own_window.WindowCase, start.RealChildTest):
    test_the_real_child_waits_takes_the_answers_and_delivers = None  # the parent's own test, which runs in its module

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
        """What the two programs do: wrong and refused count for the first try of a slice only."""
        finding = {**chain.BLOCKER["findings"][0], "file": f"part_{name(REVISED)}.py"}
        told = {"files": {name(n): FILES[n] for n in NUMBERS}, "wrong": [], "refused": [], "hang": [],
                "yes": chain.PASS, "no": {**chain.BLOCKER, "findings": [finding]}, **more}
        part = self.fakes / "scenario.part"
        part.write_text(json.dumps(told), encoding="utf-8")
        part.replace(self.fakes / "scenario.json")  # a program that reads meanwhile sees the old or the new one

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
        self.says_yes(self.card())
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

    def modes(self):
        return [call[call.index("--mode") + 1] for call in self.real.calls]

    def ended(self, run):
        """The state the ledger of the child holds."""
        call = self.real.calls[-1]
        return SQLiteMemoryStore(Path(call[call.index("--db") + 1])).latest_work_run(run).state.value

    @property
    def deliveries(self):
        return list(Path(self.folders["live_delivery_root"]).iterdir())

    def delivered(self, run):
        """He accepts the result -> one folder with all ten parts as they were written, and its page."""
        card = self.card(DEMO)
        self.assertEqual(self.deliveries, [])  # nothing before his word
        self.says_yes(card)
        self.says("teslim edildi")
        self.assertEqual(self.ended(run), "done")
        folder, = self.deliveries
        self.assertTrue(folder.name.endswith(f"-teslim-{run}"), folder.name)
        result = folder / work_deliver.RESULT
        for number in NUMBERS:
            for path, text in FILES[number].items():
                self.assertEqual((result / path).read_bytes().decode("utf-8"), text, path)
        self.assertEqual({p.relative_to(result).as_posix() for p in result.rglob("*.py")},
                         {path for number in NUMBERS for path in FILES[number]})
        self.assertEqual((self.out / f"teslim-{run}.md").read_bytes(), (folder / work_deliver.PAGE).read_bytes())

    def refusals(self):
        return work_plan.validate(self.plan, self.plan.project_root, jarvis_repo=False, size="large")

    @staticmethod
    def tries(number):
        """The writer's sessions before this slice."""
        return [n for n in range(1, number) for _ in range(2 if n == REVISED else 1)]


class LogTest(unittest.TestCase):
    def test_neg_a_line_still_being_written_is_not_read(self):
        self.assertEqual(entries('{"slice": "01"}\n{"slice": "0'), [{"slice": "01"}])
        self.assertEqual(entries('{"slice": "01"}\n{"slice": "02"}\n'), [{"slice": "01"}, {"slice": "02"}])


class SessionLimitTest(TenSlicesCase):  # one class for each test: the runner shares out classes
    def test_neg_the_run_stops_at_its_session_limit(self):
        """Twenty sessions, a writer and a reviewer for each slice: the one revision uses up those of slice 10."""
        self.plan = self.ten(sessions=2 * COUNT)
        self.assertEqual(self.refusals(), [])
        self.scenario(refused=[name(REVISED)])
        run = self.begun()
        self.says_yes(self.card(f"{REVISED}/{COUNT}. parça", "bir daha dene"))
        self.waits(lambda: self.live(self.window, "done").get("title", "").endswith(" · İş duraklatıldı"),
                   "the run stands, and not at a slice")
        self.assertEqual(self.written(), self.tries(COUNT))
        self.assertEqual(self.reviewed(), self.tries(COUNT))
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
        for number in (REVISED, PAUSED):
            card = self.card(f"{number}/{COUNT}. parça", "bir daha dene")
            self.assertEqual(self.written(), [*self.tries(number), number])  # it waits for him, no later slice began
            self.says_yes(card)
        self.delivered(run)
        self.assertEqual(self.written(), [1, 2, 3, 3, 4, 5, 6, 7, 8, 8, 9, 10])
        self.assertEqual(self.reviewed(), [1, 2, 3, 3, 4, 5, 6, 7, 8, 9, 10])  # the failed check of 8 had no review
        self.assertEqual(self.modes().count("again"), 2)


class RestartTest(TenSlicesCase):
    def cut(self):
        """Ends the driver and then its writer, which no job object ends with it and which reads the scenario."""
        import _winapi  # Windows only, as the product's own child processes
        writer = _winapi.OpenProcess(SYNCHRONIZE | PROCESS_TERMINATE, False, self.log("claude")[-1]["pid"])
        self.addCleanup(_winapi.CloseHandle, writer)
        self.end_children()
        _winapi.TerminateProcess(writer, 1)
        self.assertEqual(_winapi.WaitForSingleObject(writer, 30_000), _winapi.WAIT_OBJECT_0, "the writer lives on")

    def test_a_restart_in_slice_six_loses_no_slice(self):
        """The PC goes down while slice 6 is written; "Devam et" goes on there."""
        self.scenario(hang=[name(RESTARTED)])
        run = self.begun()
        self.waits(lambda: RESTARTED in self.written(), "slice 6 is being written")
        self.cut()
        self.host.stop(5.0)
        self.scenario()
        self.serve(root=self.root)
        self.assertEqual(self.waits(lambda: self.shown(self.window, run).get("go"), "the cut run"), tlr.CUT_ASK)
        self.assertEqual(self.written(), [1, 2, 3, 4, 5, 6])  # nothing goes on by itself
        self.go(run)
        self.delivered(run)
        self.assertEqual(self.written(), [1, 2, 3, 4, 5, 6, 6, 7, 8, 9, 10])
        self.assertEqual(self.reviewed(), list(NUMBERS))
        self.assertEqual(self.modes().count("resume"), 1)


if __name__ == "__main__":
    unittest.main()
