"""FULONG1: the BUILT service over the folder of a user of three months.

service_host.build with the real modules behind it; fakes only at the outer edge (the model runner, the window's socket,
the key store, the screen). No assert is on a time: the measured numbers stand in build/reports/FULONG1.md, and so do the
journeys that show a fault, which are not in this file."""
import itertools
import json
import os
import time
import unittest
from unittest import mock

from jarvis import attn_ledger, brain_port, job_day, job_registry, talk_card_store, talk_topics
from jarvis.face import local_service, wire
from jarvis.face.port import Command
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
    for folder, name in (("work_briefs", "{:032x}.json"), ("work_runs", "{}.json")):
        (state / folder).mkdir()
        for n in range(runs):
            (state / folder / name.format(n)).write_text(json.dumps({"goal": "x " * 400}), encoding="utf-8")


class LongUseTests(unittest.TestCase):
    boot = parity.LocalWindowPinTests.boot

    def up(self, **sizes):
        root, self.packets, self.saved = make_root(self), [], {}
        fill(root, **sizes)
        (root / "out").mkdir()

        def runner(argv, stdin, timeout):  # the port gives them by name
            self.packets.append(stdin.decode("utf-8") if type(stdin) is bytes else stdin)
            return 0, b"tamam", "s-1", False

        def brain():
            return brain_port.BrainPort(runner, lambda *_a: ("brain",), object(), {}, lambda: 0.0, 30.0, 150_000)

        self.root = root
        self.run_ = self.boot(root, self.saved, iter(time.monotonic, None), brain=brain,
                              out_root=lambda *_a: str(root / "out"))
        self.assertTrue(until(lambda: self.view().rows))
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
        self.assertTrue(until(lambda: any(t["id"] == wanted and t["current"] for t in self.view().topics["topics"])))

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

    def test_nothing_goes_to_the_window_while_nothing_happens_for_ten_minutes(self):
        with mock.patch.object(local_service, "IDLE_SECONDS", 0.001):
            self.up(turns=600)
            inner = self.run_.host._service
            while not hasattr(inner, "_rebuild"):
                inner = inner._inner
            seen, step = [], itertools.count()

            def quiet():
                """The version the window holds after the start has settled."""
                status, body = self.run_.ask(req("GET", "/view?since=0", key=self.saved["key"]))
                self.assertEqual(200, status)
                seen.append(wire.decode_view(body)[1])
                return next(step) > 3 and seen[-1] == seen[-4]

            self.assertTrue(until(quiet))
            start = inner._counts["steps"]
            self.assertTrue(until(lambda: inner._counts["steps"] >= start + 600, 6000))  # one step a second for 10 minutes
            status, body = self.run_.ask(req("GET", f"/view?since={seen[-1]}", key=self.saved["key"]))
        self.assertEqual((204, b""), (status, body))

    def test_a_message_leaves_every_old_line_of_the_long_files_as_it_was(self):
        root = self.up()
        names = ("pc_keyed.jsonl", "state/turn_jobs.jsonl", "state/telegram_delivery.jsonl", "state/plan_cards.jsonl",
                 "state/attention.jsonl")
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
        self.assertIn("soru 699:", packet)
        self.assertIn("cevap 699.", packet)

    def test_journals_older_than_yesterday_leave_and_today_and_yesterday_stay(self):
        folder = make_root(self) / "talk" / "state"
        for back in (5, 4, 3, 2, 1, 0):
            at = NOW - back * DAY
            job = job_registry.make_job(f"work_run-{back}", "work_run", f"Is {back}", "done", None, False, at - 60, at)
            self.assertIsNone(job_day.append(str(folder), job, at))
        days = [time.strftime("%Y-%m-%d", time.localtime(NOW - back * DAY)) for back in (1, 0)]
        left = sorted(p.name for p in folder.glob("job_day*"))
        self.assertEqual(2, len(left), left)
        self.assertEqual([True, True], [day in name for day, name in zip(days, left)])

    def test_the_first_view_shows_the_newest_messages_and_all_sixty_topics(self):
        self.up()
        self.assertTrue(until(lambda: self.texts()[-1].startswith(f"cevap {TURNS - 1}.")))
        self.assertIn(f"soru {TURNS - 1}: plan nedir", self.texts())
        self.assertEqual(TOPICS, len(self.view().topics["topics"]))

    def test_older_pages_reach_two_months_ago_and_one_press_returns_to_today(self):
        self.up()
        newest, wanted = self.texts()[-1], TURNS // 3  # the end of day 30 of 90
        presses, first = 0, TURNS
        while first > wanted and presses < 300:
            self.send("show_older")
            presses += 1
            shown = [int(text.split(":")[0].split()[1]) for text in self.texts() if text.startswith("soru ")]
            self.assertLess(min(shown), first, "a press brings older messages")
            first = min(shown)
        self.assertLessEqual(first, wanted)
        self.send("show_newest")
        self.assertEqual(newest, self.texts()[-1])


if __name__ == "__main__":
    unittest.main()
