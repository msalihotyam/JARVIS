"""FUDAY1: one whole day of ordinary use through the service that service_host.build makes, journey by journey.

Every module behind it is the real one: the topics, the job record, the file store, the plan cards, the phone step and
the Telegram client. Fakes stand only at the outer edge: the model, the HTTPS transport, the clock and the child
processes. The window and Nitro talk to the service over the real wire format, in process, so nothing binds a port."""
import dataclasses
import itertools
import json
import re
import threading
import unittest
from unittest import mock

from jarvis import attn_ledger, brain_port, conv_job_source, job_sources, talk_tg_wire, work_inbox
from jarvis.face import md_blocks, port, service_host, tg_render, wire
from jarvis.face.port import Command
from tests import test_face_host_parity as parity
from tests.test_e3_service import HERE, ladder_live
from tests.test_face_host_feed import make_root
from tests.test_face_local_service import until
from tests.test_face_net_server import TAIL, req
from tests.test_face_service_host import (START_NOW, IntakeLaunch, WorkLaunch, known_usage, put_brief,
                                          start_parts)
from tests.test_first_use_tgmed import CHAT, Reply
from tests.test_ac8_acceptance import REAL_CLIENT, Wire
from tests.test_job_sources import deny_list
from tests.test_studio_xlsx import editable_bytes, sheet_part
from tests.test_talk_tg_in import text as phone_text
from tests.test_talk_tg_wire import Reader, no_socket

REAL_BUILD = service_host.build
EVENING, MORNING = START_NOW + 37_800, START_NOW + 86_400  # 21:30 the same day; 11:00 the next day
BOOK = "butce.xlsx"
BOOK_BYTES = editable_bytes()
COPY = "butce-duzenli.xlsx"
COPY_BYTES = editable_bytes(sheet=sheet_part('<row r="1"><c r="A1"><v>2</v></c></row>'))  # not the file he gave
CHART = json.dumps({"type": "bar", "title": "Gider", "labels": ["Ocak", "Şubat"],
                    "series": [{"name": "TL", "values": [120, 90]}]}, ensure_ascii=False)
TABLE = "Aylık gider:\n\n| Ay | TL |\n|---|---|\n| Ocak | 120 |\n| Şubat | 90 |\n\n```chart\n" + CHART + "\n```\n\nŞubat daha az."
WORK = "Tarif defterini kur"
REMAINING = {"v": 1, "title": "Kalanlar", "updated": START_NOW,
             "rows": [{"part": "Ev", "work": WORK, "status": "bekliyor", "tone": "normal"}]}
ALERT = "data_loss_risk:disk1"
DRAWN = "[grafik: yukarıda, 1. resim]"  # TGPHOTOWIRE1: the line of a chart that went out as a picture


class DayWire(Wire):
    """The fake api.telegram.org; it also takes the files that are sent to the phone."""

    def __init__(self):
        super().__init__()
        self.documents, self.photos = [], []

    def __call__(self, request, timeout):
        if request.full_url.endswith(("/sendDocument", "/sendPhoto")):
            (self.photos if request.full_url.endswith("/sendPhoto") else self.documents).append(bytes(request.data))
            return Reply(json.dumps({"ok": True, "result": {"message_id": 1}}).encode())
        return super().__call__(request, timeout)

    def uploads(self):
        """Every file sent to the phone, in order: (name, the file's exact bytes)."""
        found = []
        for body in list(self.documents):
            mark = b"\r\n" + body.partition(b"\r\n")[0]
            _start, _chat, part, _end = (b"\r\n" + body).split(mark)
            head, _, data = part.partition(b"\r\n\r\n")
            found.append((re.search(rb'filename="([^"]*)"', head)[1].decode(), data))
        return found


class DayBrain:
    """The model: it says what it was asked, draws a table when asked for one, and edits a copy of an Excel file."""

    def __init__(self, out):
        self.out, self.asked = out, []

    def ask(self, *args, **_more):
        words = str(args[0])
        self.asked.append(words)
        outputs, answer = (), "cevap " + words[-60:]
        if "gider" in words:
            answer = TABLE
        elif "düzenle" in words:
            (self.out / COPY).write_bytes(COPY_BYTES)
            outputs, answer = (COPY,), "Kopyayı düzenledim."
        return brain_port.Reply(answer, False, brain_port.Counters(0, 0.0, 0, 0), outputs=outputs)


class DayCase(unittest.TestCase):
    boot = parity.LocalWindowPinTests.boot

    def setUp(self):
        no_socket(self)
        known_usage(self)
        self.root = make_root(self, remaining=REMAINING)
        self.addCleanup(self.phone_sends_are_over)  # cleanups run backwards: the host stops, this waits, the folder goes
        deny_list(self, self.root)
        put_brief(self.root)
        self.out = self.root / "out"
        self.out.mkdir()
        self.saved, self.wall, self.uids = {}, [START_NOW], itertools.count(1)
        self.phone, self.brain = DayWire(), DayBrain(self.out)
        self.ticks, self.intake, self.work = itertools.count(1000, 1), IntakeLaunch(), WorkLaunch()
        for patch in (
                mock.patch.object(job_sources.make, "__defaults__",
                                  (lambda: self.wall[0], *job_sources.make.__defaults__[1:])),
                mock.patch.object(talk_tg_wire.telegram_client, "TelegramClient", lambda *a, **more: REAL_CLIENT(
                    *a, **{**more, "transport": self.phone})),
                mock.patch.object(parity.service_host, "build", lambda root, config, parts: REAL_BUILD(
                    root, dataclasses.replace(config, telegram_live=True, telegram_chat=CHAT), parts))):
            self.enterContext(patch)

    # -- the day's hands

    def start_service(self, **more):
        self.run = self.boot(self.root, self.saved, self.ticks, brain=lambda: self.brain,
                             secret_reader=Reader(), wall=lambda: self.wall[0], tz=lambda _now: 180,
                             picture_render=lambda block: tg_render.render(block, timeout_s=60.0),  # a busy machine
                             phone_interval=0.01, day_interval=0.01, out_root=lambda *_a: str(self.out), output_folder=str(self.out),
                             **{**start_parts(self.intake, self.work), **more})

    def stop_service(self):
        self.assertEqual("stopped", self.run.host.stop(5.0))

    def phone_sends_are_over(self, limit_s=30.0):
        """FLAKE10: host.stop leaves the one-shot "face-phone-send" thread, and after the send it redraws the view: it
        reads build/pano/conveyor_board.json, and Windows removes no folder while a file in it is open."""
        for sender in [t for t in threading.enumerate() if t.name == "face-phone-send"]:
            sender.join(limit_s)
            self.assertFalse(sender.is_alive(), "a phone send still reads the board in the temp folder")

    def here(self, name, **fields):
        """A command from this PC's own window."""
        return self.run.host._service.send({"name": name, **fields}, port.LOCAL_DEVICE)

    def view(self):
        return self.run.host._service.view(port.LOCAL_DEVICE)

    def far(self, key, name, **fields):
        """A command from a remote window: (status, body)."""
        return self.run.ask(req("POST", "/command", wire.encode_command(Command(name, **fields)), key), TAIL)

    def far_view(self, key):
        status, body = self.run.ask(req("GET", "/view?since=0", key=key), TAIL)
        self.assertEqual(200, status)
        return wire.decode_view(body)[2]

    def pair(self, name="nitro"):
        registry = self.run.host._registry
        return registry.pair(registry.issue_code(START_NOW), name, START_NOW).key

    def texts(self, view=None):
        return [r.text for r in (view or self.view()).rows]

    def wait(self, check, what=""):
        self.assertTrue(until(check), what or str(self.texts())[-300:])

    def say(self, words, answer):
        """He writes; the answer is awaited as a new row."""
        before = self.texts().count(answer)
        got = self.here("send_text", text=words)
        self.assertIs(type(got), Command, got)
        self.wait(lambda: self.texts().count(answer) > before)

    def topic(self, title):
        return next(t for t in self.view().topics["topics"] if t["title"] == title)

    def turn_topic(self, words):
        """The topic the service keeps for the turn he wrote with these words."""
        entry = [r.entry_id for r in self.view().rows if r.text == words][-1]
        return self.run.host._service._inner._focus.topic_of(entry)

    def corrections(self):
        """What the one started run finds in its own inbox, read where and under the id its process was given."""
        (argv,) = self.work.calls
        given = dict(zip(argv, argv[1:]))
        self.assertEqual(1, len(list(self.root.rglob("inbox-*.jsonl"))), "a correction went to another run too")
        return [c.text for c in work_inbox.read(given["--inbox"], given["--run"])]

    def table_on_phone(self):
        """The chart as one picture, then the table as one phone message, each month with its own amount."""
        self.wait(lambda: any(DRAWN in line for line in self.phone.lines), "the table is not on the phone")
        on_phone = next(line for line in self.phone.lines if DRAWN in line)
        [photo] = self.phone.photos
        self.assertIn(b"\r\n\r\n\x89PNG\r\n\x1a\n", photo)
        for month, amount in (("Ocak", "120"), ("Şubat", "90")):
            self.assertRegex(on_phone, rf"(?m)^[^\w\n]*{month}[^\w\n]+{amount}[^\w\n]*$")
        self.assertNotIn("```", on_phone)

    # -- the journeys; each test starts its own service, the last test walks them all in one

    def morning(self):
        self.wait(lambda: self.view().topics["topics"])
        self.assertEqual([("Genel", True)], [(t["title"], t["current"]) for t in self.view().topics["topics"]])
        self.say("günaydın", "cevap günaydın")
        self.assertEqual("Genel", self.turn_topic("günaydın"))
        self.assertEqual(1, sum("günaydın" in asked for asked in self.brain.asked))

    def table_and_chart(self):
        self.say("aylık gider nasıl", TABLE)
        shown = [r for r in self.view().rows if r.text == TABLE][-1]
        kinds = [block.kind for block in md_blocks.parse(shown.text).blocks]
        self.assertEqual(["paragraph", "table", "chart", "paragraph"], kinds)
        self.table_on_phone()

    def edited_copy(self):
        blob = self.run.host._service.put_file(BOOK, BOOK_BYTES)[0]
        self.assertIs(type(self.here("attach_blob", blob_id=blob)), Command)
        self.wait(lambda: self.view().draft_chips)
        self.assertEqual([], self.phone.documents)
        self.say("bunu düzenle, kopyasını ver", "Kopyayı düzenledim.")
        rows = {r.text: [c.name for c in r.chips] for r in self.view().rows}
        self.assertEqual(([BOOK], [COPY]), (rows["bunu düzenle, kopyasını ver"], rows["Kopyayı düzenledim."]))
        self.wait(lambda: self.phone.documents, "the copy is not on the phone")
        self.say("eline sağlık", "cevap eline sağlık")
        self.wait(lambda: "cevap eline sağlık" in self.phone.lines)  # the phone has gone on; nothing more came with the copy
        self.assertEqual([(COPY, COPY_BYTES)], self.phone.uploads())

    def his_file_is_there(self):
        """The chip of his own file still leads to the bytes he gave: he sends it to his phone and it arrives whole."""
        (chip,) = [c for r in self.view().rows for c in r.chips if c.name == BOOK]
        before = len(self.phone.documents)
        self.here("attachment_to_phone", attachment_id=chip.attachment_id)
        self.wait(lambda: len(self.phone.documents) > before, "his file does not come")
        self.assertEqual([(BOOK, BOOK_BYTES)], self.phone.uploads()[before:])

    def new_topic(self, title):
        self.here("send_text", text="yeni konu")
        self.wait(lambda: "Yeni konunun adı ne olsun?" in self.texts())
        self.here("send_text", text=title)
        self.wait(lambda: self.topic_now() == title)

    def topic_now(self):
        return next((t["title"] for t in self.view().topics["topics"] if t["current"]), None)

    def card_waits(self):
        """He presses the start on the work row; the plan card stands and no job runs."""
        self.wait(lambda: self.view().remaining_ids)
        item = self.view().remaining_ids[0]
        put_brief(self.root, item)
        self.here("remaining_start", item_id=item)
        self.wait(lambda: self.view().open_cards)
        self.assertEqual([], self.work.calls)
        return next(iter(self.view().open_cards))

    def running(self):
        return [job["title"] for job in self.view().jobs["running"] if job["kind"] == "work_run"]

    def job_and_other_topic(self):
        """After morning(): that turn stays in Genel while he goes on in Tatil."""
        card = self.card_waits()
        self.new_topic("Tatil")
        self.say("nereye gidelim", "cevap nereye gidelim")
        self.assertEqual(("Genel", "Tatil"), (self.turn_topic("günaydın"), self.turn_topic("nereye gidelim")))
        self.assertEqual((frozenset({card}), []), (frozenset(self.view().open_cards), self.running()))
        self.here("card_tap", card_id=card, choice="approve")
        self.wait(lambda: self.running() == [WORK])
        self.assertEqual("Tatil", self.topic_now())
        self.here("send_text", text="düzelt: kapak mavi olsun")
        self.wait(lambda: "Düzeltme işin kutusuna yazıldı; iş bir sonraki görevinde okur." in self.texts())
        self.assertEqual(["kapak mavi olsun"], self.corrections())
        self.assertFalse(any("kapak mavi" in asked for asked in self.brain.asked))

    def nitro_may_not(self, key, card, started):
        """Every local-only hand of a remote window is refused, "Gördüm" without an open alert too, and nothing starts."""
        item = self.view().remaining_ids[0]
        for name, fields in (("card_tap", {"card_id": card, "choice": "approve"}), ("remaining_start", {"item_id": item}),
                             ("pair_code", {}), ("alert_seen", {"alert_id": ALERT})):
            with self.subTest(name):
                _status, body = self.far(key, name, **fields)
                self.assertEqual("unknown_alert" if name == "alert_seen" else "local_only", json.loads(body).get("refused"))
        self.assertEqual(started, len(self.work.calls))
        self.assertIn(card, self.view().open_cards)

    def nitro_talks(self, key):
        seen = self.far_view(key)
        self.assertEqual(self.texts(), self.texts(seen))
        self.assertEqual(self.view().topics, seen.topics)
        self.assertEqual(200, self.far(key, "send_text", text="Nitro'dan selam")[0])
        self.wait(lambda: "cevap Nitro'dan selam" in self.texts())
        self.assertIn("cevap Nitro'dan selam", self.texts(self.far_view(key)))

    def shown_alert(self):
        alert = self.view().alert
        return alert["id"] if alert else None

    def alert_closed(self):
        ledger = self.root / "talk" / "state" / "attention.jsonl"
        attn_ledger.raise_alert(ledger, ALERT, "A", self.wall[0])
        self.run.host._attention.changed()
        self.wait(lambda: self.shown_alert() == ALERT, "the alert is not shown")
        self.assertEqual("Dora'da acil bir durum var.", self.view().alert["text"])
        self.here("alert_seen", alert_id=ALERT)
        self.wait(lambda: self.shown_alert() != ALERT, "the alert stays after it was closed")
        self.run.host._attention.changed()
        self.say("okumayı bitirdim", "cevap okumayı bitirdim")  # the service has gone on; the closed one is still away
        self.assertNotEqual(ALERT, self.shown_alert())

    def summaries(self):
        return [r.text for r in self.view().rows if str(r.entry_id).startswith("in:pc:daysum")]

    def evening(self, *done):
        """At 21:30 the summary comes by itself, in the window and on the phone, with what he did."""
        self.assertEqual([], self.summaries())
        self.wall[0] = EVENING
        self.wait(self.summaries, "no summary at its hour")
        self.assertEqual(1, len(self.summaries()))
        for title in done:
            self.assertIn("• " + title + " — ", self.summaries()[0])
        self.wait(lambda: any(all(f"• {title} — bitti" in line for title in done) for line in self.phone.lines),
                  "no summary with every title on the phone")

    def next_morning(self, titles, current):
        self.stop_service()
        self.wall[0] = MORNING
        self.start_service()
        self.wait(lambda: self.view().topics["topics"])
        self.assertEqual((set(titles), current), ({t["title"] for t in self.view().topics["topics"]}, self.topic_now()))
        self.wait(lambda: self.view().remaining_ids)


class DayTests(DayCase):
    """What Salih meets, one journey at a time; the refusals first."""

    def test_the_nitro_window_cannot_approve_start_pair_or_close_an_alert(self):
        self.start_service()
        card = self.card_waits()
        self.nitro_may_not(self.pair(), card, 0)

    def test_a_window_with_a_wrong_key_sees_nothing(self):
        self.start_service()
        self.say("günaydın", "cevap günaydın")
        status, body = self.run.ask(req("GET", "/view?since=0", key="A" * 43), TAIL)
        self.assertEqual(401, status)
        self.assertEqual(b"", body)

    def test_no_job_starts_while_the_plan_card_waits(self):
        self.start_service()
        card = self.card_waits()
        self.say("bu arada başka bir şey", "cevap bu arada başka bir şey")
        self.assertEqual(([], []), (self.work.calls, self.running()))
        self.here("card_tap", card_id=card, choice="reject")
        self.wait(lambda: not self.view().open_cards)
        self.assertEqual(([], []), (self.work.calls, self.running()))

    def test_in_the_morning_the_topic_is_there_and_the_first_message_is_answered(self):
        self.start_service()
        self.morning()

    def test_a_table_and_a_chart_stand_in_the_answer_and_the_table_is_on_the_phone(self):
        self.start_service()
        self.table_and_chart()

    def test_the_phone_gets_the_same_table_when_it_asks(self):
        self.start_service()
        self.phone.updates.append(phone_text(next(self.uids), "aylık gider nasıl", chat=CHAT))
        self.table_on_phone()
        self.wait(lambda: TABLE in self.texts(), "the phone's answer is not in the window")

    def test_the_edited_excel_copy_is_a_chip_on_the_answer_and_a_file_on_the_phone(self):
        self.start_service()
        self.edited_copy()

    def test_he_talks_in_another_topic_while_the_card_waits_then_corrects_the_running_job(self):
        self.start_service()
        self.morning()
        self.job_and_other_topic()

    def test_the_nitro_window_sees_the_day_and_its_message_is_answered(self):
        self.start_service()
        self.morning()
        self.nitro_talks(self.pair())

    def test_a_closed_alert_does_not_come_back_also_after_a_restart(self):
        ladder_live(self)
        live = {"attention_mode": "live", "attention_focus": HERE}
        self.start_service(**live)
        self.alert_closed()
        self.stop_service()
        self.start_service(**live)
        self.say("yine buradayım", "cevap yine buradayım")
        self.run.host._attention.changed()
        self.assertNotEqual(ALERT, self.shown_alert())

    def test_the_evening_summary_comes_by_itself_and_names_his_questions(self):
        self.start_service()
        self.say("günaydın", "cevap günaydın")
        self.say("ne pişirsem", "cevap ne pişirsem")
        self.evening("günaydın", "ne pişirsem")

    def test_the_asked_summary_names_his_questions(self):
        """The words as the ear writes them into the draft; a spoken question is sent as this same message."""
        self.start_service()
        self.say("günaydın", "cevap günaydın")
        self.here("send_text", text="Bugün ne yaptın?")
        self.wait(lambda: any(t.startswith("Bugün ") and "• günaydın — bitti" in t for t in self.texts()))
        self.assertFalse(any("ne yaptın" in asked for asked in self.brain.asked))

    def test_the_next_morning_the_topics_the_talk_and_his_own_file_are_there(self):
        self.start_service()
        self.edited_copy()
        self.new_topic("Tatil")
        self.next_morning({"Genel", "Tatil"}, "Tatil")
        self.wait(lambda: "Kopyayı düzenledim." in self.texts(), "yesterday's talk is gone")
        self.his_file_is_there()

    def test_neg_the_folder_waits_for_the_phone_send_that_still_reads_the_board(self):
        """FLAKE10: the phone has the file and the host has stopped, but the send's thread still holds the board open."""
        held, go, read = [], threading.Event(), conv_job_source._read

        def slow_read(path):
            if threading.current_thread().name != "face-phone-send":
                return read(path)
            with open(path, "rb") as stream:
                held.append(path)
                go.wait(60.0)
                return stream.read()

        self.start_service()
        self.addCleanup(go.set)
        self.edited_copy()
        with mock.patch.object(conv_job_source, "_read", slow_read):
            self.his_file_is_there()
            self.assertTrue(until(lambda: held), "the send's thread does not read the board")
            with self.assertRaisesRegex(AssertionError, "still reads the board"):
                self.phone_sends_are_over(0.05)
            go.set()
            self.phone_sends_are_over()
        self.assertEqual(self.root / "build" / "pano" / "conveyor_board.json", held[0])
        held[0].unlink()  # nobody has it open any more

    def test_the_wait_for_the_phone_sends_comes_while_the_folder_is_still_there(self):
        seen = []

        class Day(DayCase):
            def runTest(self):
                pass

            def phone_sends_are_over(self, limit_s=30.0):
                seen.append(self.root.is_dir())

        result = unittest.TestResult()
        Day().run(result)
        self.assertEqual(([], [], [True]), (result.errors, result.failures, seen))

    def test_the_whole_day_in_one_service(self):
        ladder_live(self)
        self.start_service(attention_mode="live", attention_focus=HERE)
        self.morning()
        self.table_and_chart()
        self.edited_copy()
        self.job_and_other_topic()
        key = self.pair()
        self.nitro_talks(key)
        self.assertEqual("unknown_alert", json.loads(self.far(key, "alert_seen", alert_id=ALERT)[1]).get("refused"))
        self.alert_closed()
        self.evening("günaydın", "aylık gider nasıl", "nereye gidelim")
        self.next_morning({"Genel", "Tatil"}, "Tatil")
        self.wait(lambda: "cevap nereye gidelim" in self.texts(), "yesterday's talk is gone")
        self.his_file_is_there()


class KeepTests(DayCase):
    """DAYKEEP1, findings 3 and 4 of FUDAY1: what stood on his screen in the evening stands there in the morning."""

    def chips(self):
        return {row.text: [(c.name, c.phone) for c in row.chips] for row in self.view().rows if row.chips}

    def done(self):
        return [(job["title"], job["state"]) for job in self.view().jobs["done"]]

    def opened(self):
        """He opens the copy in this PC's window: (its bytes, None) or (None, the refusal)."""
        (row,) = [r for r in self.view().rows if r.chips and r.chips[0].name == COPY]
        got = self.here("output_get", entry_id=row.entry_id, index=0, job="c" * 32)
        if type(got) is not Command:
            return None, got
        return self.run.host._service._inner.outbox.get(port.LOCAL_DEVICE, "output", "c" * 32, 0), None

    def over_night(self, change=lambda: None):
        self.stop_service()
        change()
        self.wall[0] = MORNING
        self.start_service()
        self.wait(lambda: "Kopyayı düzenledim." in self.texts(), "yesterday's talk is gone")

    def day_file(self):
        (path,) = (self.root / "talk" / "state").glob("job_day-*.jsonl")
        return path

    def test_neg_a_doubtful_file_entry_drops_only_that_row(self):
        self.start_service()
        self.edited_copy()
        whole = self.chips()
        mine = {text: got for text, got in whole.items() if got[0][0] == BOOK}
        self.assertEqual((2, 1), (len(whole), len(mine)))
        log = self.root / "talk" / "pc_keyed.jsonl"

        def put(files, key=None):
            lines = [json.loads(line) for line in log.read_text(encoding="ascii").splitlines()]
            (at,) = [i for i, line in enumerate(lines) if line["key"].startswith("files:")]
            lines[at] = {"key": lines[at]["key"] if key is None else key, "files": files}
            log.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="ascii", newline="")

        good = [COPY, ""]
        for files in ([["../" + COPY, ""]], [["C:\\x\\" + COPY, ""]], [["", ""]], [[COPY, "tamam"]], [[COPY]],
                      [[COPY, "", ""]], [[7, ""]], [[COPY, None]], [good, good], [good, ["a\nb.txt", ""]], [], {}, None, "x",
                      [COPY], [{"0": COPY}]):
            with self.subTest(files=files):
                self.over_night(lambda files=files: put(files))
                self.assertEqual(mine, self.chips())
        with self.subTest("the key of a row that is not there"):
            self.over_night(lambda: put([good], "files:x"))
            self.assertEqual(mine, self.chips())
        kept = next(text for text in whole if text not in mine)
        self.stop_service()
        key = next(json.loads(line)["key"] for line in log.read_text(encoding="ascii").splitlines()
                   if json.loads(line).get("text") == kept)
        put([good], "files:" + key[len("reply:"):])
        self.start_service()  # the same bytes as the product wrote: the chip is back
        self.wait(lambda: self.chips() == whole, "the good entry is not read")

    def test_neg_an_unreadable_journal_does_not_stop_the_start(self):
        self.start_service()
        self.edited_copy()
        path, line = self.day_file(), "Dünün ve bugünün iş kaydı okunamadı; biten işler listede görünmüyor."
        self.over_night(lambda: path.write_bytes(b"{broken\n" + path.read_bytes()))
        self.assertEqual([], self.done())
        self.assertEqual(1, self.texts().count(line))
        self.say("eline sağlık", "cevap eline sağlık")

    def test_neg_a_row_of_the_day_that_is_no_ended_job_is_not_shown(self):
        """A job without an end, a part of talking and a kind nobody knows are no finished job."""
        self.start_service()
        self.edited_copy()

        def add():
            row = {"title": "GİZLİ", "state": "done", "started": START_NOW * 1000, "ended": START_NOW * 1000}
            with self.day_file().open("a", encoding="utf-8", newline="") as out:
                for more in ({"id": "work_run-" + "1" * 16, "kind": "work_run", "state": "running", "ended": None},
                             {"id": "dictation-" + "2" * 16, "kind": "dictation"}):
                    out.write(json.dumps({**row, **more}) + "\n")

        self.over_night(add)
        self.assertEqual(1, sum(title == "dosya" for title, _s in self.done()))
        self.assertNotIn("GİZLİ", str(self.view().jobs))

    def test_the_copy_is_there_the_next_morning(self):
        self.start_service()
        self.edited_copy()
        whole = self.chips()
        self.assertEqual([COPY], [name for name, _phone in whole["Kopyayı düzenledim."]])
        self.assertEqual((COPY_BYTES, None), self.opened())
        self.over_night()
        self.wait(lambda: self.chips() == whole, "the chips of yesterday are not the same")
        self.assertEqual((COPY_BYTES, None), self.opened())
        self.over_night(lambda: (self.out / COPY).unlink())  # a file that is gone says so when it is opened
        self.assertEqual(whole, self.chips())
        got, refused = self.opened()
        self.assertEqual((None, port.Refusal), (got, type(refused)))
        self.assertNotIn(COPY, str(refused))

    def test_the_job_list_keeps_yesterday(self):
        self.start_service()
        self.edited_copy()
        self.stop_service()
        ended = [json.loads(line) for line in self.day_file().read_text(encoding="utf-8").splitlines()]
        self.start_service()
        self.assertEqual(sorted(row["title"] for row in ended if row["state"] == "done"), sorted(t for t, _s in self.done()))
        self.assertTrue(ended)
        self.over_night()
        before = self.done()
        self.assertEqual(len(ended), len(before))
        self.say("eline sağlık", "cevap eline sağlık")  # today's job stands above yesterday's, and none stands twice
        self.wait(lambda: self.done()[1:] == before, "today's job is not on top")
        self.assertEqual("eline sağlık", self.done()[0][0])


if __name__ == "__main__":
    unittest.main()
