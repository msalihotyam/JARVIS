"""FULONG1: the BUILT service over the folder of a user of three months.

service_host.build with the real modules behind it; fakes only at the outer edge (the model runner, the window's socket,
the key store, the screen). No assert is on a time: the measured numbers stand in build/reports/FULONG1.md, and so do the
journeys that show a fault, which are not in this file, but for the two that LONGFAST1 mended (marked)."""
import json
import os
import threading
import time
import unittest
from unittest import mock

from jarvis import attn_ledger, brain_port, job_day, job_registry, talk_card_store, talk_packet, talk_topics
from jarvis.face import local_service as ls
from jarvis.face import wire
from jarvis.face.port import LOCAL_DEVICE, Command
from tests import test_face_host_parity as parity
from tests.test_face_host_feed import NOW, make_root
from tests.test_face_local_service import until
from tests.test_face_net_server import req

DAY = 86400
TURNS, TOPICS = 6000, 60  # 12000 messages: a question and an answer each
TABLE = "Uzun cevap. " * 300 + "\n\n| ad | sayi |\n|---|---|\n" + "\n".join(f"| satir {i} | {i * 7} |" for i in range(40))


def compact(value):
    return json.dumps(value, separators=(",", ":")) + "\n"


def question(n):
    return f"in:pc:1700000000000-{n:09d}"


def topic_of(n):
    """Every second turn is in the first topic, the others go round the other 59."""
    return 0 if n % 2 == 0 else 1 + (n // 2) % (TOPICS - 1)


def answer_text(n):
    if n % 20 == 0:
        return f"cevap {n}. " + TABLE
    return f"cevap {n}. " + "Kisa bir aciklama cumlesi. " * 8 + (f"\n\nDosya: rapor-{n}.md" if n % 50 == 1 else "")


def journal(folder, back, name):
    """One finished job, written back days before NOW by the real writer."""
    at = NOW - back * DAY
    job = job_registry.make_job(f"work_run-{name}", "work_run", f"Is {name}", "done", None, False, at - 60, at)
    return job_day.append(str(folder), job, at)


def fill(root, turns=TURNS, topic=topic_of, runs=300, alerts=90):
    """Ninety days up to NOW: the small stores by their real writers, the long logs in the writers' exact line format."""
    state, begin = root / "talk" / "state", NOW - 90 * DAY
    log, links, sent = [], [], []
    for n in range(turns):
        at, reply = begin + n * 90 * DAY // turns, "reply:" + question(n)[6:]
        log += [json.dumps({"key": question(n), "kind": "text", "text": f"soru {n}: plan nedir", "time": at * 1000}),
                json.dumps({"key": reply, "kind": "reply", "text": answer_text(n), "time": at * 1000})]
        links.append(compact({"turn": question(n), "root": f"brain_turn-{n:09d}"}))
        for kind in ("attempt", "sent") if n >= turns - 2000 else ("skipped",):
            sent.append(json.dumps({"key": f"{kind}:{reply}", "kind": kind, "text": "", "time": at}))
    (root / "talk" / "pc_keyed.jsonl").write_bytes(("\n".join(log) + "\n").encode())
    (state / "turn_jobs.jsonl").write_bytes("".join(links).encode())
    (state / "telegram_delivery.jsonl").write_bytes(("\n".join(sent) + "\n").encode())
    book = talk_topics.open_store(str(state / "topics.json"))
    for i in range(1, TOPICS):
        book.open(f"Konu {i}")
    data = json.loads((state / "topics.json").read_text(encoding="utf-8"))
    data.update(bound={question(n): topic(n) for n in range(turns)}, current=0)
    (state / "topics.json").write_bytes(compact(data).strip().encode())
    cards = talk_card_store.open_store(str(state / "plan_cards.jsonl"))
    ledger = str(state / "attention.jsonl")
    for n in range(alerts):
        at, key = begin + n * DAY, f"job:work_run-{n}"
        cards.create(f"Kucuk is {n}: plan satiri", "plan", ["t1"], float(at), 600.0, os.urandom)
        attn_ledger.raise_alert(ledger, key, "B", at)
        attn_ledger.mark_seen(ledger, key, at + 5)
    for n in range(20):  # the day journals keep two days: yesterday's ten jobs, then today's
        if journal(state, int(n < 10), n) is not None:
            raise RuntimeError("journal")
    for folder, name in (("work_briefs", "{:032x}.json"), ("work_runs", "{}.json")):
        (state / folder).mkdir()
        for n in range(runs):
            (state / folder / name.format(n)).write_text(json.dumps({"goal": "x " * 400}), encoding="utf-8")


class LongUseTests(unittest.TestCase):
    boot = parity.LocalWindowPinTests.boot

    def up(self, **sizes):
        root, self.packets, self.saved = make_root(self), [], {}
        self.passed, self.read = 0, set()  # the seconds the two fake clocks moved on; who read the wall, and when
        fill(root, **sizes)
        (root / "out").mkdir()

        def runner(argv, stdin, timeout):  # the port gives them by name
            self.packets.append(stdin.decode("utf-8") if type(stdin) is bytes else stdin)
            return 0, b"tamam", "s-1", False

        def brain():
            return brain_port.BrainPort(runner, lambda *_a: ("brain",), object(), {}, lambda: 0.0, 30.0, 150_000)

        def wall():
            now = NOW + self.passed
            self.read.add((threading.current_thread().name, now))
            return now

        def first():
            self.first = self.view()
            return self.first.rows

        self.run_ = self.boot(root, self.saved, iter(lambda: 1000 + self.passed, None), wall=wall, brain=brain,
                              day_interval=0.01, out_root=lambda *_a: str(root / "out"))
        self.assertTrue(until(first))
        return root

    def view(self):
        """What the window itself is served (its own paging, not another device's)."""
        status, body = self.run_.ask(req("GET", "/view?since=0", key=self.saved["key"]))
        self.assertEqual(200, status)
        return wire.decode_view(body)[2]

    def send(self, name, **fields):
        raw = req("POST", "/command", wire.encode_command(Command(name, **fields)), self.saved["key"])
        self.assertEqual(200, self.run_.ask(raw)[0])

    def say(self, text):
        """Salih types text in the window; the packet the model got for it."""
        before = len(self.packets)
        self.send("send_text", text=text)
        self.assertTrue(until(lambda: len(self.packets) > before and self.texts()[-1] == "tamam"), self.texts()[-1][:80])
        self.assertEqual(before + 1, len(self.packets))
        return self.packets[-1]

    def open_topic(self, title):
        wanted = next(t["id"] for t in self.view().topics["topics"] if t["title"] == title)
        self.send("topic_open", topic_id=wanted)

        def shown():
            self.passed += 5  # the topics come with the pane, which is read again every five seconds
            return any(t["id"] == wanted and t["current"] for t in self.view().topics["topics"])

        self.assertTrue(until(shown))

    def texts(self):
        return [row.text for row in self.view().rows]

    def test_a_message_in_a_small_topic_brings_nothing_from_another_topic(self):
        self.up()
        self.open_topic("Konu 1")
        packet = self.say("peki sonra ne yapayim")
        here = [n for n in range(TURNS) if topic_of(n) == 1]
        self.assertIn(f"soru {here[-1]}:", packet)
        self.assertIn(f"soru {here[0]}:", packet)
        others = [n for n in range(TURNS) if topic_of(n) != 1 and f"soru {n}:" in packet]
        self.assertEqual([], others[:5])
        self.assertIn(f"cevap {here[-1]}. ", packet)
        self.assertEqual([], [n for n in range(TURNS) if topic_of(n) != 1 and f"cevap {n}. " in packet][:5])

    def core(self):
        """The one LocalService behind the host's wrappers."""
        inner = self.run_.host._service
        while not hasattr(inner, "_rebuild"):
            inner = inner._inner
        return inner

    def advance(self, seconds):
        """Move both clocks, then let the worker take one whole step after that (woken: no wait for its idle second)."""
        self.passed += seconds
        inner = self.core()
        wanted = inner._counts["steps"] + 2  # the step under way may have read the old time
        self.assertTrue(until(lambda: inner._wake.set() or inner._counts["steps"] >= wanted))

    def settle(self):
        """The versions the window was given until the start had settled."""
        seen = []

        def quiet():
            self.advance(0)
            status, body = self.run_.ask(req("GET", "/view?since=0", key=self.saved["key"]))
            self.assertEqual(200, status)
            seen.append(wire.decode_view(body)[1])
            return len(seen) > 3 and seen[-1] == seen[-4]

        self.assertTrue(until(quiet))
        return seen

    def test_an_idle_service_builds_no_view(self):
        """LONGFAST1: ten idle minutes, a step and more a second as the worker takes them; then a message still shows."""
        self.up(turns=600)
        self.settle()
        steps = self.core()._counts["steps"]
        with mock.patch.object(ls, "present", wraps=ls.present) as built:
            for _ in range(600):
                self.advance(1)
            self.assertEqual(0, built.call_count)
            self.assertGreaterEqual(self.core()._counts["steps"] - steps, 600)
            self.say("bugun ne yapalim")
            self.assertGreater(built.call_count, 0)

    def test_a_long_topic_renders_the_packet_a_few_times_only(self):
        """LONGFAST1, FULONG1 F1: 2409 renders and 32,000 looks at the topic file for one message before."""
        self.up(turns=1500, topic=lambda _n: 0)
        self.settle()
        with mock.patch.object(talk_packet, "_render", wraps=talk_packet._render) as render, \
                mock.patch.object(talk_topics, "_load", wraps=talk_topics._load) as looks, \
                mock.patch.object(ls._PortBrain, "screen", autospec=True, side_effect=ls._PortBrain.screen) as screened:
            packet = self.say("bugun ne yapalim")
        self.assertIn("soru 1499:", packet)
        self.assertIn(render.call_count, range(1, 5))
        self.assertLess(looks.call_count, 100)
        self.assertLess(screened.call_count, 3000)

    def test_every_old_message_is_on_some_page(self):
        """LONGFAST1, FULONG1 F2: 195 of the 600 questions before. The window's own paging, then the service's local one."""
        self.up(turns=600, topic=lambda _n: 0)
        self.settle()
        whole = {f"{word} {n}" for n in range(600) for word in ("soru", "cevap")}

        def walk(read, press):
            seen, newest, clicks = set(), read(), 0
            page = newest
            while not whole <= seen:
                self.assertLess(clicks, 1200 // ls.WINDOW_ROWS["small"] + 2)
                seen.update(t.replace(".", ":").split(":")[0] for t in page)
                press("show_older")
                page, clicks = read(), clicks + 1
            press("show_newest")
            self.assertEqual(newest, read())  # one press back to today

        core, done = self.core(), []
        sides = {"remote window": (self.texts, self.send),
                 "local window": (lambda: [row.text for row in core.view(LOCAL_DEVICE).rows],
                                  lambda name: core.send({"name": name}, LOCAL_DEVICE))}
        for side, (read, press) in sides.items():
            with self.subTest(side):
                walk(read, press)

        def race(side):
            try:
                walk(*sides[side])
                done.append((side, "ok"))
            except BaseException as exc:  # noqa: BLE001 - shown by the assert below
                done.append((side, repr(exc)[:80]))

        with self.subTest("both at once"), mock.patch.object(core, "_rebuild", wraps=core._rebuild) as built:
            threads = [threading.Thread(target=race, args=(side,)) for side in sides]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
            self.assertEqual([(side, "ok") for side in sorted(sides)], sorted(done))
            self.assertEqual(0, built.call_count)  # a turned page is made for its reader: no view is built again

    def test_nothing_goes_to_the_window_while_nothing_happens_for_ten_minutes(self):
        self.up(turns=600)
        inner = self.core()
        seen, advance = self.settle(), self.advance
        polls = inner._feed_counts["polls"]
        for _ in range(120):
            advance(5)  # the pane is read again every five seconds
        self.assertEqual((600, 120), (self.passed, inner._feed_counts["polls"] - polls))
        self.assertTrue(until(lambda: ("face-day-tick", NOW + 600) in self.read))  # the day timer saw the end too
        advance(0)
        status, body = self.run_.ask(req("GET", f"/view?since={seen[-1]}", key=self.saved["key"]))
        self.assertEqual((204, b""), (status, body))

    def test_a_message_leaves_every_old_line_of_the_long_files_as_it_was(self):
        root = self.up()
        names = ("pc_keyed.jsonl", "state/turn_jobs.jsonl", "state/telegram_delivery.jsonl", "state/plan_cards.jsonl",
                 "state/attention.jsonl", *(f"state/{p.name}" for p in (root / "talk" / "state").glob("job_day*")))
        self.assertEqual(7, len(names), names)  # both day journals are among them
        old = {name: (root / "talk" / name).read_bytes() for name in names}
        self.open_topic("Konu 1")
        self.say("yeni soru")
        self.assertEqual("stopped", self.run_.host.stop(5.0))
        now = {name: (root / "talk" / name).read_bytes() for name in names}
        self.assertEqual([], [name for name in names if not now[name].startswith(old[name])])
        self.assertEqual(2, now["pc_keyed.jsonl"].count(b"\n") - old["pc_keyed.jsonl"].count(b"\n"))
        self.assertEqual(300, len(list((root / "talk" / "state" / "work_runs").iterdir())))

    def test_the_oldest_turns_of_a_topic_past_the_packet_cap_leave_and_the_newest_stay(self):
        self.up(turns=700, topic=lambda _n: 0)
        packet = self.say("peki sonra ne yapayim")
        self.assertLessEqual(len(packet), 150_000)
        self.assertGreater(sum(len(answer_text(n)) for n in range(700)), 150_000)
        self.assertNotIn("soru 0:", packet)
        for word in ("soru {}:", "cevap {}. "):  # the newest hundred turns and more, with no hole
            shown = [n for n in range(700) if word.format(n) in packet]
            self.assertGreater(len(shown), 100)
            self.assertEqual(list(range(shown[0], 700)), shown)

    def test_journals_older_than_yesterday_leave_and_today_and_yesterday_stay(self):
        folder = make_root(self) / "talk" / "state"
        for back in (5, 4, 3, 2, 1, 0):
            self.assertIsNone(journal(folder, back, back))
        days = [time.strftime("%Y-%m-%d", time.localtime(NOW - back * DAY)) for back in (1, 0)]
        left = sorted(p.name for p in folder.glob("job_day*"))
        self.assertEqual(2, len(left), left)
        self.assertEqual([True, True], [day in name for day, name in zip(days, left)])
        self.assertEqual([("Is 1", "done"), ("Is 0", "done")], [row[:2] for row in job_day.load(str(folder), NOW)])

    def test_the_first_view_shows_the_newest_messages_and_all_sixty_topics(self):
        self.up()
        texts = [row.text for row in self.first.rows]  # the first view with rows, not a later one
        self.assertTrue(texts[-1].startswith(f"cevap {TURNS - 1}. "), texts[-1][:80])
        self.assertIn(f"soru {TURNS - 1}: plan nedir", texts)
        titles = ["Genel", *(f"Konu {i}" for i in range(1, TOPICS))]
        self.assertEqual(sorted(titles), sorted(t["title"] for t in self.first.topics["topics"]))


if __name__ == "__main__":
    unittest.main()
