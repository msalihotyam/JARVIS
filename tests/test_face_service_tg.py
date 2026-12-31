"""TGWIRE1C: the service host turns Telegram on only through talk_tg_wire behind K24; fakes only, no socket."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import day_summary, job_sources, talk_tg_out, talk_tg_wire, telegram_client
from jarvis.face import local_service, md_blocks, service_config, service_host, tg_render
from tests.adversarial import each
from tests.test_face_local_service import until
from tests.test_face_service_host import Service, config, fakes
from tests.test_talk_tg_in import CHAT
from tests.test_talk_tg_out import BIG, CHART, PNG, reply
from tests.test_talk_tg_wire import SECRET, FakeClient, Reader, no_socket, settle

DAY = 1_800_000_000.0  # 11:00 in Istanbul: a host with the real clock also sends the day summary from 21:30 (DAYTICK1)
EVENING = DAY + 12 * 3600  # 23:00 of the same day


class HostTgTest(unittest.TestCase):
    def setUp(self):
        no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.log, self.lines, self.seen, self.made, self.roots = Path(tmp.name), [], [], [], [], []
        self.stepped = threading.Event()
        (self.root / "talk" / "state").mkdir(parents=True)

    def client(self, getter, chat, broken=False):
        self.made.append(FakeClient(getter, chat, broken=broken))
        return self.made[-1]

    def start(self, cfg, reader, steps=None, block=None, **client_kw):
        def service(inbox, *_a, lock=None, **_k):
            self.seen.append(inbox)
            return Service(self.log, lock, "stopped")

        def phone_step(*args, **kw):
            (steps if steps is not None else []).append((args, kw))
            self.stepped.set()
            if block is not None:
                block.wait(10.0)
        parts, _ = fakes(self.log, service=service, secret_reader=reader, phone_step=phone_step, phone_interval=0.01,
                         wall=lambda: DAY)
        def make(getter, chat, store_root=None):
            self.roots.append(store_root)
            return self.client(getter, chat, **client_kw)
        with mock.patch("jarvis.talk_tg_wire.telegram_client.TelegramClient", make):
            host = service_host.build(self.root, cfg, parts)
            self.assertIsNone(host.start(say=self.lines.append))
        self.addCleanup(host.stop, 1.0)
        return host

    def test_off_keeps_todays_inbox_and_never_reads_the_store(self):
        for cfg, word in ((config(), "off"), (config(telegram_live=True), "chat"),
                          (config(telegram_live=True, telegram_chat=CHAT, telegram_enabled=True), "missing")):
            with self.subTest(word=word):
                self.seen.clear(), self.lines.clear()
                reader, steps, made = Reader(None if word == "missing" else SECRET), [], []
                real = local_service.Inbox

                def inbox():
                    made.append(real())
                    return made[-1]
                with mock.patch.object(local_service, "Inbox", inbox):
                    host = self.start(cfg, reader, steps)
                self.assertIs(type(self.seen[0]), local_service.Inbox)
                self.assertEqual(len(made), 1)
                self.assertIs(self.seen[0], made[0])
                self.assertIn("telegram: " + word, self.lines)
                self.assertEqual(reader.targets, ["telegram-bot"] if word == "missing" else [])
                status = host.status()
                self.assertEqual(status["telegram"], "off")
                self.assertEqual(status["counters"]["telegram_failed"], int(word != "off"))
                self.assertEqual(host.stop(1.0), "stopped")
                self.assertEqual(steps, [])
                self.assertFalse(self.stepped.is_set())
        self.assertEqual(self.made, [])

    def test_ignored_values_are_counted_and_the_service_still_starts(self):
        cfg = service_config.parse(b'{"telegram_live": "true", "telegram_chat": true}')
        host = self.start(cfg, Reader())
        counters = host.status()["counters"]
        self.assertEqual((counters["telegram_live_ignored"], counters["telegram_chat_ignored"]), (1, 1))
        self.assertIn("telegram: off", self.lines)

    def test_on_merges_the_inbox_and_starts_the_phone_copy(self):
        steps, reader = [], Reader()
        host = self.start(config(telegram_live=True, telegram_chat=CHAT), reader, steps)
        self.assertIs(type(self.seen[0]), service_host._Inbox)
        self.assertIn("telegram: on", self.lines)
        self.assertEqual((reader.targets, len(self.made)), (["telegram-bot"], 1))
        self.assertEqual(self.roots, [str(self.root / "data" / "talk_attachments")])  # upload stays inside the store
        self.assertEqual(host.status()["telegram"], "on")
        self.assertNotIn(SECRET, repr(self.lines) + repr(host.status()))
        self.assertTrue(self.stepped.wait(5.0))
        self.assertEqual(host.stop(1.0), "stopped")
        args, kw = steps[0]
        self.assertIs(type(args[2]), talk_tg_wire.Gate)
        self.assertIs(type(args[2].inner), job_sources.PhoneSends)
        self.assertIs(type(args[2].inner._client), talk_tg_wire.Switched)  # the switch is read next to the call
        self.assertIs(args[2].inner._client.inner, self.made[0])
        self.assertEqual((args[4]["chat_id"], args[4]["enabled"]), (CHAT, True))
        self.assertIn("redact", kw)

    def test_a_raising_client_never_stops_the_pc_side(self):
        host = self.start(config(telegram_live=True, telegram_chat=CHAT), Reader(), broken=True)
        inbox = self.seen[0]
        inbox.put({"id": "pc1", "kind": "text", "text": "selam"})
        for _ in range(3):
            self.assertEqual([i["id"] for i in inbox.take(4)], ["pc1"])
            settle(host._tg["tg_inbox"])
        inbox.ack("pc1")
        self.assertEqual(inbox.take(4), [])
        self.assertGreater(len(self.made[0].calls), 0)

    def test_a_hung_get_updates_never_delays_pc_items_or_stop(self):
        host = self.start(config(telegram_live=True, telegram_chat=CHAT), Reader())
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def hung(method, body):
            entered.set()
            release.wait(10.0)
            return FakeClient.call(self.made[0], method, body)
        self.made[0].call = hung
        inbox = self.seen[0]
        inbox.put({"id": "pc1", "kind": "text", "text": "selam"})
        self.assertEqual([i["id"] for i in inbox.take(4)], ["pc1"])
        self.assertTrue(entered.wait(5.0))
        self.assertEqual([i["id"] for i in inbox.take(4)], ["pc1"])  # the fetch is still hung
        self.assertEqual(host.stop(1.0), "stopped")
        self.assertFalse(release.is_set())

    def test_a_hung_send_keeps_the_lock_until_the_sender_exits(self):
        block = threading.Event()
        host = self.start(config(telegram_live=True, telegram_chat=CHAT), Reader(), block=block)
        self.addCleanup(block.set)
        self.assertTrue(self.stepped.wait(5.0))
        self.assertEqual(host.stop(0.2), "still_running")
        self.assertNotIn("stop service", self.log)
        block.set()
        self.assertEqual(host.stop(5.0), "stopped")
        self.assertEqual(self.log.count("stop service"), 1)


class PhotoClient(FakeClient):
    """FakeClient with sendPhoto: records the picture's bytes and path at the moment of the upload."""

    def __init__(self, getter, chat):
        super().__init__(getter, chat)
        self.got = []

    def upload(self, method, chat_id, path, name):
        self.got.append((method, chat_id, Path(path).read_bytes(), name, Path(path)))
        return telegram_client.Ok({})


class HostPicturesTest(unittest.TestCase):
    """TGPHOTOWIRE1: the host gives talk_tg_out one Pictures over its own client, folder, halt and job gate."""

    def setUp(self):
        no_socket(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.log, self.blocks, self.made, self.roots = Path(tmp.name).resolve(), [], [], [], []
        self.gated = []
        (self.root / "talk" / "state").mkdir(parents=True)
        self.store = self.root / "data" / "talk_attachments"
        self.folder = self.store / "tgphoto"

    def render(self, block):
        self.blocks.append(block)
        return PNG

    def start(self, *texts, client=PhotoClient, before=None, **parts):
        """The real host and the real talk_tg_out.step over replies already in the talk log. before(title): called ahead of
        the real job gate of each send."""
        log = local_service.KeyedFile(self.root / "talk" / local_service.LOG_NAME)
        for n, text in enumerate(texts, 1):
            row = reply(n, text)
            log.append(row["key"], row)

        def service(_inbox, *_a, lock=None, **_k):
            return Service(self.log, lock, "stopped")

        def make(getter, chat, store_root=None):
            self.roots.append(store_root)
            self.made.append(client(getter, chat))
            return self.made[-1]
        got, _ = fakes(self.log, service=service, secret_reader=Reader(), phone_interval=0.01,
                       **{"picture_render": self.render, "wall": lambda: DAY, **parts})
        got.pop("phone_step", None)  # the default: talk_tg_out.step
        real = job_sources.Sources.send_to_phone

        def gate(jobs, title, send):
            self.gated.append((jobs, title))
            if before is not None:
                before(title)
            return real(jobs, title, send)
        patcher = mock.patch.object(job_sources.Sources, "send_to_phone", gate)
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch("jarvis.talk_tg_wire.telegram_client.TelegramClient", make):
            host = service_host.build(self.root, config(telegram_live=True, telegram_chat=CHAT), got)
            self.assertIsNone(host.start(say=lambda _line: None))
        self.addCleanup(host.stop, 5.0)
        return host

    def texts(self):
        return [body["text"] for body in self.made[0].sends()]

    def text_only(self, host):
        """The port is None, the service runs and the chart answer is today's one line."""
        self.assertIsNone(host._pictures)
        self.assertEqual((host.status()["telegram"], host.status()["loopback"]), ("on", "on"))
        self.assertTrue(until(self.texts))
        self.assertEqual((self.texts(), self.blocks), ([talk_tg_out.CHART_LINE], []))
        self.assertEqual(getattr(self.made[0], "got", []), [])

    def test_a_chart_answer_goes_out_as_picture_and_text(self):
        host = self.start("Ciro aşağıda.\n" + CHART + "\nBu kadar.", BIG)
        self.assertTrue(until(lambda: len(self.made[0].got) == 2 and len(self.texts()) >= 2))
        self.assertEqual([(m, c, b, n) for m, c, b, n, _ in self.made[0].got],
                         [("sendPhoto", CHAT, PNG, "resim.png")] * 2)
        self.assertEqual([block.kind for block in self.blocks], ["chart", "table"])
        self.assertIn("Ciro aşağıda.", self.texts()[0])
        self.assertIn("Bu kadar.", self.texts()[0])
        self.assertNotIn(talk_tg_out.CHART_LINE, self.texts()[0])
        jobs = [jobs for jobs, title in self.gated if title == "resim"]
        self.assertEqual(len(jobs), 2)  # each upload is a job of the host's one Sources, as every text is
        self.assertEqual({id(j) for j, _ in self.gated}, {id(jobs[0])})
        self.assertIs(host._pictures._client, self.made[0])
        self.assertEqual(len(self.made), 1)

    def test_the_default_parts_are_the_real_parser_and_renderer(self):
        parts = service_host.default_parts()
        self.assertIs(parts["picture_parse"], md_blocks.parse)
        self.assertIs(parts["picture_render"], tg_render.render)

    def test_an_evening_host_sends_the_day_summary_once_beside_the_answers(self):
        host = self.start("selam", "tamam", wall=lambda: EVENING)
        self.assertTrue(until(lambda: len(self.texts()) >= 3))
        seen = host._counts["phone_steps"]
        self.assertTrue(until(lambda: host._counts["phone_steps"] >= seen + 5))  # each step asks for the summary again
        self.assertEqual(host.stop(20.0), "stopped")
        self.assertEqual(self.texts(), ["selam", "tamam", day_summary.EMPTY])
        self.assertEqual((host._counts["day_tick_errors"], host._counts["phone_errors"]), (0, 0))

    def test_neg_no_renderer_sends_text_as_before(self):
        self.text_only(self.start(CHART, picture_render=None))

    def test_neg_no_parser_sends_text_as_before(self):
        self.text_only(self.start(CHART, picture_parse=None))

    def test_neg_a_client_without_upload_sends_text_as_before(self):
        self.text_only(self.start(CHART, client=FakeClient))

    def test_neg_no_folder_sends_text_as_before(self):
        self.store.mkdir(parents=True)
        self.folder.write_bytes(b"a file, not a folder")
        host = self.start(CHART)
        self.text_only(host)
        self.assertEqual(host.stop(5.0), "stopped")
        self.assertEqual(self.folder.read_bytes(), b"a file, not a folder")

    def test_neg_a_folder_that_leads_out_of_the_store_is_not_used(self):
        import _winapi
        outside = self.root / "outside"
        outside.mkdir()
        kept = outside / "tgphoto-abcd1234.png"
        kept.write_bytes(b"not ours")
        self.store.mkdir(parents=True)
        _winapi.CreateJunction(str(outside), str(self.folder))
        self.addCleanup(os.rmdir, self.folder)
        host = self.start(CHART)
        self.text_only(host)
        self.assertEqual(host.stop(5.0), "stopped")
        self.assertEqual(kept.read_bytes(), b"not ours")  # swept neither at the start nor at the stop

    def test_neg_a_refused_text_makes_no_picture(self):
        key = "sk-ant-api03-" + "A" * 40
        host = self.start("anahtar " + key + "\n" + CHART)
        self.assertIsNotNone(host._pictures)
        self.assertTrue(until(self.texts))
        self.assertEqual((self.blocks, self.made[0].got), ([], []))
        self.assertNotIn(key, "".join(self.texts()))

    def test_neg_no_upload_starts_after_halt(self):
        """A picture held ahead of the job gate is not uploaded once the host halts. Halt does not end the hold: the test
        does. The real gate (Sources.send_to_phone) never waits, so no upload can wait there."""
        waiting, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def hold(title):
            if title == "resim":
                waiting.set()
                release.wait(30.0)
        host = self.start(CHART, before=hold)
        self.assertTrue(waiting.wait(20.0))
        phone = host._thread
        self.assertEqual(len(list(self.folder.iterdir())), 1)  # the picture is written, its upload has not begun
        self.assertEqual(host.stop(0.05), "still_running")
        release.set()
        self.assertEqual(host.stop(20.0), "stopped")
        self.assertEqual((self.made[0].got, self.texts()), ([], []))
        self.assertFalse(phone.is_alive())
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_neg_folder_is_inside_the_store_root(self):
        self.start(CHART)
        self.assertTrue(until(lambda: self.made[0].got))
        path = self.made[0].got[0][4]
        self.assertEqual(path.parent, self.folder)
        self.assertEqual(self.roots, [str(self.store)])
        self.assertNotEqual(path.parent, Path.cwd())
        probe = self.folder / "probe.png"
        probe.write_bytes(PNG)
        real = telegram_client.TelegramClient(lambda: "", CHAT, store_root=self.roots[0])  # its own rule, no call made
        self.assertEqual(real._stored_file(str(probe)), str(probe))
        probe.unlink()

    def test_close_leaves_no_picture_file(self):
        held, unlink = [], os.unlink

        def busy(path, *args, **kw):
            if str(path).endswith(".png") and not held:  # a scanner holds the file while the sender drops it
                held.append(Path(path))
                raise PermissionError(13, "held")
            return unlink(path, *args, **kw)
        with mock.patch("jarvis.talk_tg_wire.os.unlink", busy):
            host = self.start(CHART)
            self.assertTrue(until(self.texts))
            self.assertEqual(list(self.folder.iterdir()), held)
            self.assertEqual(len(held), 1)
            phone = host._thread
            self.assertEqual(host.stop(20.0), "stopped")
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertFalse(phone.is_alive())
        self.assertIsNone(host._pictures)

    def holding(self):
        """A scanner holds every picture file: each unlink of one is refused. The list of the paths asked for."""
        asked, unlink = [], os.unlink

        def busy(path, *args, **kw):
            if str(path).endswith(".png"):
                asked.append(Path(path))
                raise PermissionError(13, "held")
            return unlink(path, *args, **kw)
        patcher = mock.patch("jarvis.talk_tg_wire.os.unlink", busy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return asked, patcher

    def test_neg_a_picture_file_still_held_at_the_stop_does_not_break_it(self):
        asked, scanner = self.holding()
        host = self.start(CHART)
        self.assertTrue(until(self.texts))
        own = self.made[0].got[0][4]
        other = self.folder / "keep.png"
        other.write_bytes(b"x")
        self.assertEqual(asked, [own])  # refused once right after the upload
        self.assertEqual(host.stop(20.0), "stopped")
        self.assertEqual(asked, [own, own])  # the stop did reach the unlink of the file this host made
        self.assertTrue(own.exists())
        scanner.stop()
        self.start()  # the next start removes it; a foreign name stays
        self.assertEqual(list(self.folder.iterdir()), [other])

    def test_a_held_file_is_tried_again_at_the_next_stop(self):
        asked, scanner = self.holding()
        host = self.start(CHART)
        self.assertTrue(until(self.texts))
        own = self.made[0].got[0][4]
        host._service._inner.result = "still_running"  # the core needs a second stop
        self.assertEqual(host.stop(20.0), "still_running")
        self.assertEqual((asked, self.left()), ([own, own], [own.name]))
        scanner.stop()
        host._service._inner.result = "stopped"
        self.assertEqual(host.stop(20.0), "stopped")
        self.assertEqual(self.left(), [])

    def test_the_unlink_after_an_upload_checks_the_folder_again(self):
        case, outside = self, []

        class Swapping(PhotoClient):
            def upload(self, *args):
                got = super().upload(*args)
                outside.append(case.swap())  # while Telegram answers, the folder is made to lead out of the store
                return got
        host = self.start(CHART, client=Swapping)
        self.assertTrue(until(self.texts))
        name = self.made[0].got[0][4].name
        self.assertEqual([p.name for p in outside[0].iterdir()], [name])  # nothing is removed through the junction
        self.assertEqual(host._pictures._left, {name})  # noted, so that a stop with the right folder removes it
        self.assertEqual(host.stop(20.0), "stopped")
        self.assertEqual([p.name for p in outside[0].iterdir()], [name])

    def test_photo_and_document_ports_stand_side_by_side(self):
        out, papers = self.root / "out", self.store / "telegram_documents"
        out.mkdir()
        (out / "a.md").write_bytes(b"rapor")
        self.leave("tgphoto-abcd1234.png", "tgdoc-abcdefgh.md")
        papers.mkdir()
        for name in ("tgphoto-abcd1234.png", "tgdoc-abcdefgh.md"):
            (papers / name).write_bytes(b"x")
        host = self.start(CHART, out_root=lambda *_a: str(out))
        self.assertTrue(until(self.texts))  # the sweeps are over before the folders are listed
        self.assertEqual(self.left(), ["tgdoc-abcdefgh.md"])  # each start sweep takes its own names in its own folder
        self.assertEqual([p.name for p in papers.iterdir()], ["tgphoto-abcd1234.png"])
        pictures, documents = host._pictures, host._documents
        self.assertIs(documents.send("a.md", CHAT), True)
        self.assertEqual([(m, c, b, p.parent) for m, c, b, _n, p in self.made[0].got],
                         [("sendPhoto", CHAT, PNG, self.folder), ("sendDocument", CHAT, b"rapor", papers)])
        self.assertEqual(len({id(jobs) for jobs, _title in self.gated}), 1)  # text, picture and file: one job gate
        self.assertEqual(host.stop(20.0), "stopped")
        self.assertEqual((host._pictures, host._documents), (None, None))
        self.assertIs(pictures.send(PNG, CHAT), False)
        self.assertIs(documents.send("a.md", CHAT), False)
        self.assertEqual(len(self.made[0].got), 2)

    def leave(self, *names):
        self.folder.mkdir(parents=True, exist_ok=True)
        for name in names:
            (self.folder / name).write_bytes(PNG)

    def left(self):
        return sorted(p.name for p in self.folder.iterdir())

    def swap(self):
        """The picture folder is moved away and a junction out of the store stands in its place."""
        import _winapi
        outside = self.root / "outside"
        os.rename(self.folder, outside)
        _winapi.CreateJunction(str(outside), str(self.folder))
        self.addCleanup(os.rmdir, self.folder)
        return outside

    def test_the_start_sweeps_whether_or_not_pictures_are_on(self):
        odd = ["TGPHOTO-zzzz1234.png", "tgphoto-abc.png", "tgphoto-abcd1234.png.part", "tgphoto-abcd-234.png"]
        for parts in ({}, {"picture_render": None}, {"picture_parse": None}, {"client": FakeClient}):
            with self.subTest(parts=list(parts)):
                self.leave("tgphoto-abcd1234.png", *odd)
                host = self.start("selam", **parts)
                self.assertEqual(self.left(), sorted(odd))  # only the exact own name form goes
                self.assertEqual(host.stop(20.0), "stopped")

    def test_the_start_sweeps_with_telegram_off(self):
        self.leave("tgphoto-abcd1234.png", "keep.png")
        got, _ = fakes(self.log, service=lambda _inbox, *_a, lock=None, **_k: Service(self.log, lock, "stopped"),
                       secret_reader=Reader(), wall=lambda: DAY)
        host = service_host.build(self.root, config(), got)
        self.assertIsNone(host.start(say=lambda _line: None))
        self.addCleanup(host.stop, 5.0)
        self.assertIsNone(host._pictures)
        self.assertEqual(self.left(), ["keep.png"])

    def test_neg_a_start_without_pictures_makes_no_folder(self):
        self.start("selam", picture_render=None)
        self.assertFalse(self.folder.exists())

    def test_neg_a_stop_leaves_files_this_host_did_not_make(self):
        waiting, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def hold(title):
            if title == "resim":
                waiting.set()
                release.wait(30.0)
        host = self.start(CHART, before=hold)
        self.assertTrue(waiting.wait(20.0))
        self.leave("tgphoto-abcd1234.png")  # a second host on this root is uploading it
        self.assertEqual(host.stop(0.05), "still_running")
        release.set()
        self.assertEqual(host.stop(20.0), "stopped")
        self.assertEqual(host.stop(20.0), "stopped")
        self.assertEqual(self.left(), ["tgphoto-abcd1234.png"])

    def test_neg_a_folder_swapped_after_the_start_is_not_written(self):
        waiting, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def draw(block):
            waiting.set()
            release.wait(30.0)
            return self.render(block)
        host = self.start(CHART, picture_render=draw)
        self.assertTrue(waiting.wait(20.0))
        outside, made = self.swap(), []
        real = talk_tg_wire.tempfile.mkstemp

        def mkstemp(*args, **kw):
            made.append(kw)
            return real(*args, **kw)
        with mock.patch("jarvis.talk_tg_wire.tempfile.mkstemp", mkstemp):
            release.set()
            self.assertTrue(until(self.texts))
        self.assertEqual((made, list(outside.iterdir()), self.made[0].got), ([], [], []))
        self.assertEqual(self.texts(), [talk_tg_out.CHART_LINE])
        self.assertEqual(host.stop(20.0), "stopped")

    def test_neg_a_folder_swapped_before_the_stop_is_not_swept(self):
        held, unlink = [], os.unlink

        def busy(path, *args, **kw):
            if str(path).endswith(".png") and not held:
                held.append(Path(path))
                raise PermissionError(13, "held")
            return unlink(path, *args, **kw)
        with mock.patch("jarvis.talk_tg_wire.os.unlink", busy):
            host = self.start(CHART)
            self.assertTrue(until(self.texts))
        outside = self.swap()  # the file this host made now stands outside the store, under its own name
        self.assertEqual(host.stop(20.0), "stopped")
        self.assertEqual([p.name for p in outside.iterdir()], [held[0].name])

    def test_neg_a_link_in_a_chart_reaches_the_phone_as_text_only(self):
        self.start(CHART.replace("Ciro", "evil.com/x"))
        self.assertTrue(until(self.texts))
        self.assertEqual((self.blocks, self.made[0].got), ([], []))
        self.assertEqual(self.texts(), [talk_tg_out.LINK_MARK])

    def test_neg_an_escaped_key_in_a_chart_is_not_drawn(self):
        self.start(CHART.replace("Ciro", "\\u0073k-ant-api03-" + "A" * 40))
        self.assertTrue(until(self.texts))
        self.assertEqual((self.blocks, self.made[0].got), ([], []))
        self.assertNotIn("A" * 40, "".join(self.texts()))


class ConfigTgTest(unittest.TestCase):
    def test_valid_fields_and_soft_matrix(self):
        got = service_config.parse(b'{"telegram_live": true, "telegram_chat": 4242}')
        self.assertEqual((got.telegram_live, got.telegram_chat, got.telegram_live_ignored, got.telegram_chat_ignored),
                         (True, 4242, False, False))
        self.assertEqual(service_config.parse(b'{"telegram_chat": 4503599627370496}').telegram_chat, 2**52)

        def live(raw):
            got = service_config.parse(b'{"telegram_live": ' + raw + b"}")
            self.assertEqual((got.telegram_live, got.telegram_live_ignored), (False, raw != b"false"))
        each(self, [b'"true"', b"1", b"null", b"0", b"-1", b"false", b"[]", b"{}"], live)

        def chat(raw):
            got = service_config.parse(b'{"telegram_chat": ' + raw + b"}")
            self.assertEqual((got.telegram_chat, got.telegram_chat_ignored), (0, True))
        each(self, [b'"4242"', b"true", b"null", b"0", b"-1", b"1.0", b"4503599627370497", b"1152921504606846976"],
             chat)

    def test_other_rules_unchanged(self):
        self.assertEqual(service_config.parse(b'{"telegram_other": 1}'),
                         service_config.Refusal("unknown_key", "telegram_other"))
        self.assertEqual(service_config.parse(b'{"telegram_bot_' + b"tok" + b'en": "x"}').reason, "secret_in_config")
        self.assertEqual(service_config.parse(b'{"net": {"port": 1}}'), service_config.Refusal("bad_value", "net.port"))
        default = service_config.parse(b"{}")
        self.assertEqual((default.telegram_live, default.telegram_chat), (False, 0))


if __name__ == "__main__":
    unittest.main()
