"""FUCRASH1: the PC loses power while the built service works; what Salih meets at the next start.

Every journey is service_host.build with the real modules over one folder. cut() copies that folder while the
service still runs, so nothing of a clean stop gets into the copy: that is what a power cut leaves on the disk.
The next start is built over the copy. Fakes only at the edge: brain, Telegram transport, voice, clock, processes.
"""
from __future__ import annotations

import itertools
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import (app_version, brain_port, day_summary, job_sources, owned_process, run_registry, talk_tg_wire, talk_topics,
                    telegram_client)
from jarvis.face import keystore, port, service_config, service_host
from tests import test_live_resume, test_work_proc
from tests.test_ac8_acceptance import Wire
from tests.test_face_host_feed import make_root
from tests.test_face_local_service import until
from tests.test_face_service_host import (Brain, IntakeLaunch, WorkLaunch, _no_home_dictation, _no_tts, known_usage,
                                          put_brief, start_parts)
from tests.test_first_use_tgmed import CHAT
from tests.test_job_sources import deny_list
from tests.test_talk_tg_in import text as phone_text
from tests.test_talk_tg_wire import Reader

NOW = 1_800_000_000
HOUR = 3600
REAL_CLIENT = telegram_client.TelegramClient


class Echo(Brain):
    """Answers "cevap <text>"; a text with "bekle" in it is held until the case ends."""

    def __init__(self, gate):
        self.gate, self.asked = gate, []

    def ask(self, text, *_a, **_k):
        self.asked.append(str(text))
        if "bekle" in str(text):
            self.gate.wait(30)
        return brain_port.Reply("cevap " + str(text), False, brain_port.Counters(0, 0.0, 0, 0))


class CrashCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.path.realpath(make_root(self)))
        deny_list(self, self.root)
        self.saved, self.wall, self.phone = {}, [NOW], Wire()
        self.gate, self.lock, self.ticks = threading.Event(), threading.Lock(), itertools.count(100_000)
        known_usage(self)
        self.enterContext(mock.patch.object(job_sources.make, "__defaults__",
                                            (lambda: self.wall[0], *job_sources.make.__defaults__[1:])))
        self.enterContext(mock.patch.object(
            talk_tg_wire.telegram_client, "TelegramClient",
            lambda *args, **more: REAL_CLIENT(*args, **{**more, "transport": self.phone})))
        self.addCleanup(self.gate.set)

    @property
    def state(self):
        return self.root / "talk" / "state"

    def clock(self):
        with self.lock:
            return next(self.ticks) / 100

    def start(self, telegram=False, live=False, want=None, on_lock=None, **more):
        """One start of the program over self.root; want is the refusal a start may give, on_lock main's own hook."""
        talk_topics._STORES.clear()  # a new process holds no store yet
        self.brain, self.intake, self.work, self.said = Echo(self.gate), IntakeLaunch(), WorkLaunch(), []
        saved = self.saved
        store = NS(load=lambda *_a: keystore.DeviceKey(saved["key"]) if "key" in saved else port.Refusal("missing"),
                   load_address=lambda *_a: saved.get("addr", port.Refusal("missing")),
                   save=lambda key: saved.update(key=key), save_address=lambda ip, p: saved.update(addr=(ip, p)))

        def serve(_svc, _registry, _bind, _port, _interfaces, _sink, local_device=None, **_options):
            saved["device"] = local_device
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")  # in-process: nothing binds

        brain = self.brain
        parts = {"store": lambda: store, "brain": lambda: brain, "clock": self.clock, "wall": lambda: self.wall[0],
                 "secret_reader": Reader(), "serve": serve, "out_root": lambda *_a: None, "phone_interval": 0.01,
                 "dictation": _no_home_dictation, "tts": _no_tts, **start_parts(self.intake, self.work), **more}
        del parts["cards"]  # the card file of the product, under this root
        config = service_config.ServiceConfig(port=47123, brain_live=live, telegram_live=telegram,
                                              telegram_chat=CHAT if telegram else None)
        self.host = host = service_host.build(self.root, config, parts)
        self.addCleanup(host.stop, 5.0)
        got = host.start(self.said.append, on_lock=on_lock)
        self.assertEqual(want, got and (got.step, got.reason), self.said)
        return host

    def cut(self):
        """The power goes: the disk as it is now is all the next start gets."""
        old, new = self.root, Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))) / "jarvis"

        def copy(src, dst):
            try:
                shutil.copy2(src, dst)
            except PermissionError:  # the byte an open lock holds; the file is there after a cut, the lock is not
                Path(dst).write_bytes(b"")
        shutil.copytree(old, new, copy_function=copy)
        host, self.root, self.phone, updates = self.host, new, Wire(), self.phone.updates
        self.phone.updates = list(updates)
        self.gate.set()
        self.assertEqual("stopped", host.stop(5.0))
        self.gate.clear()
        deny_list(self, self.root)

    # -- what Salih does and sees

    def view(self):
        return self.host._service.view(port.LOCAL_DEVICE)

    def texts(self):
        return [row.text for row in self.view().rows]

    def press(self, name, **fields):
        return self.host._service.send({"name": name, **fields}, port.LOCAL_DEVICE)

    def say(self, words):
        self.assertNotIsInstance(self.press("send_text", text=words), port.Refusal)

    def talk(self, *words):
        for word in words:
            self.say(word)
            self.sees("cevap " + word)

    def sees(self, words):
        self.assertTrue(until(lambda: words in self.texts()), str(self.texts())[-300:])

    def rows(self, *want):
        """The screen fills a moment after the start."""
        until(lambda: self.texts() == list(want))
        self.assertEqual(list(want), self.texts())

    def card(self):
        """Başlat on the first Kalanlar row, up to its open plan card."""
        self.assertTrue(until(lambda: getattr(self.view(), "remaining_ids", ())))
        item = self.view().remaining_ids[0]
        put_brief(self.root, item)
        got = self.press("remaining_start", item_id=item)
        self.assertNotIsInstance(got, port.Refusal, got)
        self.assertTrue(until(lambda: self.view().open_cards), self.texts())
        return next(iter(self.view().open_cards))

    def works(self):
        """The rest is not blocked: a new message is answered."""
        self.talk("yeni soru")

    def tear(self, name, drop=None, tail=b""):
        """The last write into name reached the disk only in part."""
        path = self.state / name if "/" not in name else self.root / name
        raw = path.read_bytes()
        self.assertTrue(raw.endswith(b"\n"), name)
        path.write_bytes(raw + tail if drop is None else raw[:-drop])
        return raw


HALF = "Bu tur yarım kaldı. Yeniden gönderebilirsin."


class NothingTwiceTests(CrashCase):
    """What must not happen after the cut."""

    def test_neg_a_question_cut_before_its_answer_is_shown_as_half_and_not_asked_again(self):
        self.start()
        self.talk("bir")
        self.say("bekle iki")
        self.assertTrue(until(lambda: "bekle iki" in self.brain.asked))
        self.cut()
        self.start()
        self.rows("bir", "cevap bir", "bekle iki", HALF)
        self.works()
        self.assertEqual(["yeni soru"], self.brain.asked)

    def test_neg_an_answered_phone_message_is_not_answered_a_second_time(self):
        self.phone.updates.append(phone_text(1, "selam", chat=CHAT))
        self.start(telegram=True, live=True)
        self.assertTrue(until(lambda: "cevap selam" in str(self.phone.lines)))
        self.cut()
        self.phone.updates.append(phone_text(2, "ikinci", chat=CHAT))
        self.start(telegram=True, live=True)
        self.assertTrue(until(lambda: "cevap ikinci" in str(self.phone.lines)), str(self.phone.lines)[-300:])
        self.assertNotIn("cevap selam", str(self.phone.lines))
        self.assertEqual(["ikinci"], self.brain.asked)

    def test_neg_a_phone_message_cut_before_its_answer_is_answered_once(self):
        self.phone.updates.append(phone_text(1, "bekle", chat=CHAT))
        self.start(telegram=True, live=True)
        self.assertTrue(until(lambda: "bekle" in self.brain.asked))
        self.cut()
        self.gate.set()
        self.phone.updates.append(phone_text(2, "ikinci", chat=CHAT))
        self.start(telegram=True, live=True)
        self.assertTrue(until(lambda: "cevap ikinci" in str(self.phone.lines)), str(self.phone.lines)[-300:])
        self.assertEqual(1, str(self.phone.lines).count("cevap bekle"))
        self.assertEqual(1, self.brain.asked.count("bekle"))

    def test_neg_the_evening_summary_is_not_sent_twice_with_the_clock_an_hour_behind(self):
        evening = next(NOW + h * HOUR for h in range(24) if day_summary.local_minute(NOW + h * HOUR) >= 21 * 60 + 30)
        self.wall[0] = evening
        self.phone.updates.append(phone_text(1, "selam", chat=CHAT))
        self.start(telegram=True, live=True)
        self.assertTrue(until(lambda: "Bugün" in str(self.phone.lines)), str(self.phone.lines)[-300:])
        self.cut()
        for number, now in ((2, evening - HOUR), (3, evening)):
            self.wall[0] = now
            self.phone.updates.append(phone_text(number, f"soru {number}", chat=CHAT))
            if number == 2:
                self.start(telegram=True, live=True)
            self.assertTrue(until(lambda n=number: f"cevap soru {n}" in str(self.phone.lines)))
        self.assertNotIn("Bugün", str(self.phone.lines))

    def test_neg_a_plan_card_open_at_the_cut_is_not_taken_as_approved(self):
        self.start()
        card = self.card()
        self.cut()
        self.start()
        self.assertIsInstance(self.press("card_tap", card_id=card, choice="approve"), port.Refusal)
        self.works()
        self.assertEqual([], self.work.calls)
        self.assertTrue(self.card())  # Başlat brings a card to decide on again

    def test_neg_a_job_running_at_the_cut_is_shown_as_unknown_and_not_run_again(self):
        for back in (0, HOUR):
            with self.subTest(clock_behind=back):
                self.running_job_cut(back)

    def running_job_cut(self, back):
        self.wall[0] = NOW
        if back:  # the second round gets a folder of its own
            self.host.stop(5.0)
            self.root = Path(os.path.realpath(make_root(self)))
            deny_list(self, self.root)
        self.start()
        self.press("card_tap", card_id=self.card(), choice="approve")
        self.assertTrue(until(lambda: self.work.calls))
        argv = [str(a) for a in self.work.calls[0]]
        run = argv[argv.index("--run") + 1]
        self.cut()
        self.wall[0] = NOW - back
        sweep = Sweep(run)
        db = self.root / "data" / "jarvis.db"  # a file of this temp root: the start only looks if it is there
        db.parent.mkdir(exist_ok=True)
        db.write_bytes(b"x")
        self.start(work=start_parts(self.intake, sweep)["work"])
        self.assertTrue(until(lambda: "bilinmiyor" in self.day()), self.day())
        self.assertNotIn("bitti", self.day())
        self.works()
        self.assertEqual([True], ["recover" in argv for argv in sweep.calls])  # the sweep, and no second run

    def day(self):
        return str(self.host.day_text(self.wall[0]))


class BrokenFileTests(CrashCase):
    """A file left half written does not stop the start nor the next message."""

    def busy(self):
        self.start()
        self.talk("bir")
        self.press("card_tap", card_id=self.card(), choice="approve")
        self.assertTrue(until(lambda: self.work.calls))
        self.cut()

    def test_the_last_message_line_half_written_leaves_the_earlier_messages_on_the_screen(self):
        self.start()
        self.talk("bir", "iki")
        self.cut()
        self.tear("talk/pc_keyed.jsonl", drop=7)
        self.start()
        self.rows("bir", "cevap bir", "iki", HALF)
        self.works()
        self.assertEqual(["yeni soru"], self.brain.asked)
        self.cut()  # and the line written after the broken one is still read
        self.start()
        self.sees("cevap yeni soru")

    def test_a_half_written_turn_journal_does_not_block_the_start(self):
        self.busy()
        self.tear("turn_jobs.jsonl", drop=8)
        self.start()
        self.sees("cevap bir")
        self.works()
        self.assertEqual([], self.work.calls)

    def test_a_topics_file_that_cannot_be_read_does_not_block_the_rest(self):
        self.start()
        self.talk("bir")
        self.cut()
        (self.state / "topics.json").write_bytes(b'{"vers')
        self.start()
        self.works()

    def test_leftover_temporary_and_lock_files_change_nothing(self):
        self.start()
        self.talk("bir")
        device = self.saved["device"]
        self.cut()
        part = "0123456789abcdef"  # the product's own names; only their random part is made up
        for name in (f"topics.json.{part * 2}.part", "topics.json.lock", "day_tick.txt.tmp", ".devices-ab12cd34.tmp",
                     "devices.lock", f"remaining.json.{part}.tmp", "remaining.json.lock",
                     "telegram_intake.txt.ab12cd34.tmp"):
            path = self.state / name
            if not path.exists():
                path.write_bytes(b'{"half')
        self.start()
        self.rows("bir", "cevap bir")
        self.assertEqual(device, self.saved["device"])  # this PC is still the paired one
        self.works()

    def test_a_half_written_running_record_is_replaced_by_the_next_start(self):
        def start():
            self.start(on_lock=lambda: service_host._record(self.root, app_version.Commit("a" * 40)))

        start()
        self.cut()
        record = self.root / "build" / "run" / "service_host.json"
        record.write_bytes(record.read_bytes()[:18])
        self.assertIsInstance(run_registry.read_all(self.root), run_registry.Refused)
        start()
        got = run_registry.read_all(self.root)
        self.assertIsInstance(got, run_registry.Records, got)
        self.assertEqual([("service_host", os.getpid())], [(one.kind, one.pid) for one in got.records])
        self.works()


class RestartLinesTests(CrashCase):
    """DAYKEEP1: what a restart took from him stands in the chat, once, in plain words, and nothing starts by itself."""

    CUT = "iş yarım kaldı ya da hiç başlamadı"

    def about(self, part):
        return [text for text in self.texts() if part in text]

    def cut_run(self):
        """A run he approved goes on while the power is cut. Gives its id."""
        self.start()
        self.press("card_tap", card_id=self.card(), choice="approve")
        self.assertTrue(until(lambda: self.work.calls))
        argv = [str(a) for a in self.work.calls[0]]
        self.cut()
        return argv[argv.index("--run") + 1]

    def cut_while_it_ran(self):
        """The next start sweeps the run that the power cut. Gives the sweep."""
        return self.sweeping(self.cut_run())

    def sweeping(self, *runs):
        sweep = Sweep(*runs)
        db = self.root / "data" / "jarvis.db"  # a file of this temp root: the start only looks if it is there
        db.parent.mkdir(exist_ok=True)
        db.write_bytes(b"x")
        self.start(work=start_parts(self.intake, sweep)["work"])
        return sweep

    def modes(self, sweep):
        return [next((m for m in ("recover", "run", "resume", "check", "cut") if m in argv), "?")
                for argv in ([str(a) for a in call] for call in sweep.calls)]

    def test_neg_a_restart_approves_and_starts_nothing(self):
        sweep = self.cut_while_it_ran()
        self.assertTrue(until(lambda: self.about(self.CUT)), self.texts())
        self.works()
        self.assertEqual(["recover"], self.modes(sweep))
        self.assertEqual([], self.intake.calls)  # no plan is asked for and no card is decided
        self.assertFalse(self.view().open_cards)
        self.assertEqual(["yeni soru"], self.brain.asked)
        self.assertEqual([], [x for x in self.phone.sent if self.CUT in str(x)])

    def test_neg_the_lines_are_said_once(self):
        self.cut_while_it_ran()
        self.assertTrue(until(lambda: self.about(self.CUT)), self.texts())
        self.works()
        self.assertEqual(1, len(self.about(self.CUT)), self.texts())
        self.cut()  # nothing changed since: the next start has nothing new to tell
        self.start()
        self.works()
        self.assertEqual([], self.about("Jarvis yeniden başladı"), self.texts())

    def test_a_cut_job_is_named_after_a_restart(self):
        self.cut_while_it_ran()
        self.assertTrue(until(lambda: self.about(self.CUT)), self.texts())
        line, = self.about(self.CUT)
        self.assertIn("“Kalanlar dosyası”", line)
        self.assertIn("Kendiliğinden yeniden başlamaz", line)
        self.assertTrue(until(lambda: "bilinmiyor" in str(self.host.day_text(self.wall[0]))))
        self.assertNotIn("bitti", str(self.host.day_text(self.wall[0])))

    def test_a_cut_run_is_named_although_its_row_had_an_open_card(self):
        run = self.cut_run()
        mark = self.state / "start_waits" / run[5:21]
        mark.parent.mkdir(exist_ok=True)
        mark.write_bytes(b"")  # a card of the same row was open too
        self.sweeping(run)
        for words in ("yanıtını bekleyen plan kartı", self.CUT):
            self.assertTrue(until(lambda: self.about(words)), (words, self.texts()))
        self.works()
        for words in ("yanıtını bekleyen plan kartı", self.CUT):
            line, = self.about(words)
            self.assertIn("“Kalanlar dosyası”", line)

    def test_two_cut_runs_of_one_row_are_one_name_with_the_number(self):
        run = self.cut_run()
        self.sweeping(run[:21], run[:21] + "-2", run[:21])  # the sweep names one of them twice
        self.assertTrue(until(lambda: self.about(self.CUT)), self.texts())
        line, = self.about(self.CUT)
        self.assertEqual((1, 1), (line.count("“Kalanlar dosyası”"), line.count("(2 iş)")), line)
        self.assertNotIn("iş daha", line)

    def test_neg_the_cut_line_leaves_the_mark_of_a_line_that_was_not_shown(self):
        run = self.cut_run()
        path = self.state / "start_waits" / run[5:21]
        path.parent.mkdir(exist_ok=True)
        path.touch()  # a card of the same row was open at the cut
        tell, words = service_host.WorkStarts._tell, service_host._gone_line([], 1)
        lost = lambda starts, part, *args: None if part == 0 and args[0][:40] == words[:40] else tell(starts, part, *args)  # noqa: E731
        with mock.patch.object(service_host.WorkStarts, "_tell", lost):
            self.sweeping(run)
            self.assertTrue(until(lambda: self.about(self.CUT)), self.texts())
            self.assertEqual("stopped", self.host.stop(5.0))  # the threads of both lines are over
        self.assertTrue(path.exists())
        self.start()
        self.assertTrue(until(lambda: self.about(words[:40])), self.texts())  # the next start says it

    def broken_topics(self):
        self.start()
        self.talk("bir")
        self.cut()
        (self.state / "topics.json").write_bytes(b'{"vers')
        self.start()

    def test_unreadable_topics_are_told_on_the_screen(self):
        self.broken_topics()
        self.sees("Konular okunamadı; konu listesi şu an boş.")
        self.works()
        self.assertEqual(1, len(self.about("Konular okunamadı")), self.texts())

    def test_neg_no_path_or_exception_text_in_the_row(self):
        self.broken_topics()
        faults = service_host._START_FAULTS
        self.sees(faults["topics"])
        rows = [text for text in self.texts() if text not in ("bir", "cevap bir")]
        self.assertEqual([faults["topics"]], rows)
        for line in faults.values():
            for word in ("/", "\\", ".json", "Error", "Traceback", "{", str(self.root)):
                self.assertNotIn(word, line)

    def test_neg_a_healthy_start_says_nothing(self):
        self.start()
        self.talk("bir")
        self.cut()
        self.start()
        self.works()
        self.assertEqual(["bir", "cevap bir", "yeni soru", "cevap yeni soru"], self.texts())

    def test_neg_the_fault_row_is_of_this_start_only(self):
        self.broken_topics()
        self.sees(service_host._START_FAULTS["topics"])
        self.cut()
        (self.state / "topics.json").unlink()
        self.start()
        self.works()
        self.assertEqual([], self.about("Konular okunamadı"), self.texts())


class Sweep(WorkLaunch):
    """The start sweep of the work child: it reports the runs that were open at the cut as swept."""

    def __init__(self, *runs):
        super().__init__()
        self.runs = runs

    def __call__(self, argv, *more, **fields):
        got = super().__call__(argv, *more, **fields)
        argv = [str(a) for a in argv]
        if "recover" in argv:
            Path(argv[argv.index("--report") + 1]).write_text(
                json.dumps({"end": "done", "runs": list(self.runs)}), encoding="utf-8")
        return got


class RealSweep(test_live_resume.Children):
    """The children of the start itself are the real programs over the temp ledger; a run or a question stays a fake."""

    def __call__(self, argv, *more, **fields):
        if argv[argv.index("--mode") + 1] not in ("recover", "cut"):
            return super().__call__(argv, *more, **fields)
        self.calls.append(argv)
        return owned_process.launch_owned(argv)


def kept_yes(run, until_s):
    """What the file of a row keeps of a yes whose run has not started."""
    return {"run": run, "plan_hash": "a" * 64, "size": "small", "until": until_s, "told": False}


def cut_ledger(root, run):
    """What a power cut in a run leaves: its brief and a real ledger (of this temp root) that still calls it open."""
    put_brief(root, run[len("item-"):])
    test_work_proc.seed(Path(root).joinpath(*job_sources.WORK_DB), run)


def tellings(case):
    """What every start from now on hands to the thread that says a lost run, in order.

    It is written down on the thread of the start, before the line's own thread is made: a start that has come back has
    handed all it ever will, however late that thread speaks."""
    handed, spawn = [], service_host.WorkStarts._spawn

    def note(starts, target, *args):
        if getattr(target, "__func__", None) is service_host.WorkStarts._tell_gone:
            gone = args[0] if args else None  # row ids, or row id -> record or number; any other shape is kept as it is
            handed.append(gone.copy() if type(gone) in (dict, list) else gone)
        return spawn(starts, target, *args)

    case.patch(service_host.WorkStarts, "_spawn", note)
    return handed


class RealSweepTests(test_live_resume.ResumeCase):
    """HOSTPACK6FIX: the words for a cut job, with the real sweep child over a real ledger."""

    RUN = test_live_resume.RUN
    LIVE, PLAIN = "çalışan iş yarım kaldı", "onayladığın iş yarım kaldı"

    def setUp(self):
        super().setUp()
        self.patch(job_sources.make, "__defaults__", (lambda: self.now, *job_sources.make.__defaults__[1:]))

    def start(self, root=None):
        if root is None:
            root = self.temp / f"cut{len(list(self.temp.glob('cut*')))}"
            (root / "talk" / "state").mkdir(parents=True)
            (root / "talk" / "state" / "remaining.json").write_text(json.dumps(
                {"v": 1, "title": "Kalanlar", "updated": test_live_resume.START_NOW, "rows": []}), encoding="utf-8")
            cut_ledger(root, self.RUN)
        self.boot(root=root, work=RealSweep())
        return root

    def about(self, words):
        return [text for text in self.texts() if words in text]

    def job(self):
        return next(iter(self.view().jobs["done"]), {})

    def swept(self):
        """The mode of every child of this start: none of them drives a run."""
        return [argv[argv.index("--mode") + 1] for argv in self.work.calls]

    def test_neg_nothing_about_one_run_is_said_twice(self):
        other, handed = test_live_resume.RUNS[1], tellings(self)
        for until_s, words in (("4000000000", "henüz çalışmayan iş listeden düştü"),
                               ("1000000000", "çalışmadan onayının süresi doldu")):
            with self.subTest(words):
                root = self.temp / f"said{until_s}"
                (root / "talk" / "state").mkdir(parents=True)
                (root / "talk" / "state" / "remaining.json").write_text(json.dumps(
                    {"v": 1, "title": "Kalanlar", "updated": test_live_resume.START_NOW, "rows": []}), encoding="utf-8")
                self.ledger(root)
                for run in (self.RUN, other):
                    put_brief(root, run[5:])
                job_sources.keep_yes(root / "talk" / "state" / "start_waits" / self.RUN[5:21], kept_yes(self.RUN, until_s))
                handed.clear()
                self.boot(root=root, work=Sweep(self.RUN, other))
                self.assertEqual(2, len(handed), handed)
                told, cut = handed
                self.assertEqual([self.RUN[5:21]], list(told))  # the run with the yes has its own line
                self.assertEqual({other[5:21]: 1}, cut)  # so the cut line leaves that one out and says the other
                self.hears(words)
                self.hears(self.LIVE)  # the line about the other run
                self.assertEqual((1, 1), (len(self.about(words)), len(self.about(self.LIVE))), self.texts())
                line, = self.about(self.LIVE)
                self.assertIn("yarım kaldı: 1 iş.", line)

    def test_tellings_takes_a_handoff_of_any_shape(self):
        handed = tellings(self)
        starts = mock.Mock(_lock=threading.Lock(), _closed=True)  # closed: nothing is started
        target = service_host.WorkStarts._tell_gone.__get__(starts)
        shapes = (["a"], {"a": 1}, ("a",), "a", 7, None)
        for shape in shapes:
            service_host.WorkStarts._spawn(starts, target, shape)
        service_host.WorkStarts._spawn(starts, target)
        self.assertEqual([*shapes, None], handed)

    def test_neg_a_second_restart_says_no_cut_line(self):
        handed = tellings(self)
        root = self.start()
        self.assertEqual([{self.RUN[5:21]: 1}], handed)  # the first start does hand it over
        self.hears(self.LIVE)
        self.assertEqual("stopped", self.host.stop(5.0))
        handed.clear()
        self.start(root)
        self.assertEqual([], handed)  # no run for the line, so no late one either
        row = self.job()  # the day journal keeps the job: only the line is said once
        self.assertEqual(("work_run", "Sonuç bilinmiyor"), (row.get("kind"), row.get("state")), self.view().jobs)
        for _ in range(3):
            self.starts._pump()
        self.assertEqual([], self.about("yarım kaldı"), self.texts())
        self.assertEqual("recover", self.swept()[0])
        self.assertLessEqual(set(self.swept()), {"recover", "cut"})
        self.assertEqual((), self.cards())

    def test_the_live_service_says_the_live_words(self):
        self.start()
        self.hears(self.LIVE)
        self.assertEqual((1, []), (len(self.about(self.LIVE)), self.about(self.PLAIN)))
        self.assertEqual("recover", self.swept()[0])
        self.folders = {}  # the same PC without the folders of a real run
        self.start()
        self.hears(self.PLAIN)
        self.assertEqual((1, []), (len(self.about(self.PLAIN)), self.about(self.LIVE)))
        self.assertLessEqual(set(self.swept()), {"recover", "cut"})


if __name__ == "__main__":
    unittest.main()
