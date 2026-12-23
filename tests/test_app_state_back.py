"""E7STATE1: going back to an older app keeps the data. A state file written by a newer version is refused,
never overwritten; a schema-10 database opens; every state file here reads back what it wrote.

Three behaviours count as "refused, not overwritten", one per kind of file:
- one-document files: the reader and the writer both answer a typed refusal and the bytes stay the same (the
  Telegram offset is held back by its inbox only: its bare writer replaces any file, see the F4 test);
- append-only logs: the unknown line is skipped and counted, and later writes only add behind the old bytes;
- the PC conversation: the unreadable file is moved aside byte for byte and the person is told its name.
Temp folders only, injected clocks, no network.
"""
import contextlib
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest

from jarvis import (conversation, job_registry, memory, talk_attach_index, talk_home, talk_tg_in, talk_tg_media_queue,
                    talk_tg_wire, talk_topics, telegram_client, telegram_offset, telegram_wire, turn_jobs)
from jarvis.face import devices, service_config

CHAT = 7
TURN, JOB = "in:pc:1", "job-1"


class Clock:
    """Injected time: a callable for the index, .now() for the inbox."""

    def __init__(self):
        self.at = 1000.0

    def __call__(self):
        self.at += 1.0
        return self.at

    now = __call__


class Client:
    """A Telegram client that only counts its calls: nothing here reaches a network."""

    def __init__(self, updates=()):
        self.calls, self.updates = [], updates

    def call(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return telegram_client.Ok(list(self.updates))


def dump(doc):
    return json.dumps(doc, ensure_ascii=False).encode("utf-8")


def with_version_2(raw, key="version"):
    doc = json.loads(raw)
    assert doc[key] == 1  # the form really changes
    return dump({**doc, key: 2})


def with_new_key(raw):
    return dump({**json.loads(raw), "added_later": True})


def both(raw):
    return {"version 2": with_version_2(raw), "new key": with_new_key(raw)}


def temp_folders():
    """Where a test folder may go: the usual TEMP first, then folders whose names hold no user name."""
    if os.name != "nt":
        return tempfile.gettempdir(), "/tmp"
    return tempfile.gettempdir(), os.environ.get("PUBLIC", "C:\\Users\\Public"), os.environ.get("SystemDrive", "C:") + "\\"


def plain_temp(folders):
    """A temp folder in the first of folders where talk_home takes a talk root (plain ASCII, no protected name)."""
    for folder in folders:
        tmp = tempfile.TemporaryDirectory(dir=folder)
        if isinstance(talk_home.layout(os.path.join(os.path.realpath(tmp.name), "app1", "talk")), talk_home.Layout):
            return tmp
        tmp.cleanup()
    raise RuntimeError("no plain ASCII temp folder for the talk root")


class AppStateBackTest(unittest.TestCase):
    def setUp(self):
        tmp = plain_temp(temp_folders())
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(os.path.realpath(tmp.name))
        self.made = 0

    def root(self):
        """A fresh app folder with talk/state in it; one per form, so no store object is shared between forms."""
        self.made += 1
        root = self.tmp / f"app{self.made}"
        (root / "talk" / "state").mkdir(parents=True)
        return root

    # One-document files: each part writes a valid file with the module's own writer and returns
    # (path, newer forms, check), where check(path) asks the reader and the writer and asserts the refusal.

    def topics(self, root):
        path = root / "talk" / "state" / "topics.json"
        store = talk_topics.open_store(path)
        store.open("Ev")
        self.assertEqual(store.bind(TURN), "Ev")

        def check(path):
            newer = talk_topics.open_store(path)
            if not isinstance(newer, talk_topics.Refused):
                self.assertEqual(newer.problem, "corrupt_file")
                newer = newer.open("Yeni")
            self.assertEqual(newer, talk_topics.Refused("corrupt_file"))
        return path, both(path.read_bytes()), check

    def devices(self, root):
        reg = devices.Registry(root)
        paired = reg.pair(reg.issue_code(1000.0), "phone", 1001.0)
        self.assertIsInstance(paired, devices.Paired)

        def check(path):
            newer, refused = devices.Registry(root), devices.Refusal("registry_unreadable")
            self.assertEqual(newer.list(), refused)
            self.assertEqual(newer.check(paired.key, 1002.0), refused)
            self.assertEqual(newer.revoke(paired.device.id), refused)
            self.assertEqual(newer.pair(newer.issue_code(1003.0), "tablet", 1004.0), refused)
        path = root / "talk" / "state" / "devices.json"
        return path, both(path.read_bytes()), check

    def lock(self, root):
        home = root / "talk"
        self.assertIsInstance(talk_home.ensure(str(home)), talk_home.Layout)
        lease = talk_home.acquire(str(home), "boot-1", 11, 1000.0, alive=lambda *_: False)
        self.assertIsInstance(lease, talk_home.Lease, lease)

        def check(path):  # the holder is dead: a readable lock would be taken over here
            for got in (talk_home.acquire(str(home), "boot-2", 12, 2000.0, alive=lambda *_: False),
                        talk_home.release(str(home), lease.token)):
                self.assertIsInstance(got, talk_home.Refusal, got)
                self.assertEqual(got.code, "UNKNOWN_HOLDER")
        path = home / "state" / talk_home.LOCK_NAME
        return path, both(path.read_bytes()), check

    def service(self, root):
        path = root / "talk" / "state" / "service.json"  # the person writes this one: the app only reads it
        raw = dump({"net": {"port": 48200}, "telegram": {"enabled": False}, "brain_live": False})
        path.write_bytes(raw)

        def check(path):
            got = service_config.load(str(path))
            self.assertIsInstance(got, service_config.Refusal, got)
            self.assertEqual(got.reason, "unknown_key")
        doc = json.loads(raw)
        return path, {"version 2": dump({**doc, "version": 2}), "new key": with_new_key(raw),
                      "new inner key": dump({**doc, "net": {"port": 48200, "added_later": 1}})}, check

    def offset(self, root):
        path = root / "talk" / "state" / "telegram_offset.json"
        with contextlib.closing(talk_tg_wire.OffsetFile(path)) as store:
            self.assertIs(store.save(telegram_offset.dump_state(41)), True)

        def check(path):
            client, clock = Client(), Clock()
            with contextlib.closing(talk_tg_wire.OffsetFile(path)) as store:
                box = talk_tg_in.TgInbox(client, store, CHAT, clock, enabled=True,
                                         results=(telegram_client.Ok, telegram_client.Refused, telegram_client.Failed))
                self.assertEqual(box.take(4), [])
                self.assertEqual((box.counts, client.calls), ({"offset_bad": 1}, []))  # not even fetched
        raw = path.read_bytes()
        return path, {"version 2": with_version_2(raw, "v"), "new key": with_new_key(raw)}, check

    DOCUMENTS = ("topics", "devices", "lock", "service", "offset")

    # Append-only logs: each part returns (path, open, write, read). open() gives a fresh reader-writer,
    # write(log, n) adds record n, read(log) -> (what is live, how many lines were skipped).

    def job_stops(self, root):
        state = root / "talk" / "state"

        def read(log):
            return log.load(), log.corrupt
        return (state / "job_stops.jsonl", lambda: job_registry.FileStopMarkStore(state),
                lambda log, n: self.assertIsNone(log.append(f"job-{n}")), read, {"job-1"}, {"job-1", "job-2"})

    def turn_links(self, root):
        state = root / "talk" / "state"
        return (state / "turn_jobs.jsonl", lambda: turn_jobs.FileTurnLinks(state),
                lambda log, n: self.assertIsNone(log.append(f"in:pc:{n}", f"job-{n}")), lambda log: log.load(),
                {"in:pc:1": "job-1"}, {"in:pc:1": "job-1", "in:pc:2": "job-2"})

    def attachments(self, root):
        state, blobs = root / "talk" / "state", root / "talk" / "blobs"
        blobs.mkdir()
        path, tokens = state / "attachments.jsonl", iter(range(1, 9))

        def write(log, n):
            got = log.add(b"hello %d" % n, f"{n}.txt", "local", "pc")
            self.assertIsInstance(got, talk_attach_index.AttachRecord, got)

        def read(log):
            return [r.name for r in log.pending("pc")], log.counts()["corrupt"]
        clock = Clock()
        return (path, lambda: talk_attach_index.AttachIndex(blobs, path, clock, token=lambda n: f"{next(tokens):016x}"),
                write, read, ["1.txt"], ["1.txt", "2.txt"])

    def media_queue(self, root):
        path = root / "talk" / "state" / talk_tg_media_queue.QUEUE_NAME

        def write(log, n):
            note = telegram_wire.VoiceNote(CHAT, n, 1700000000, f"voice-{n}", 3, "audio/ogg")
            got = log.put(n, note)
            self.assertIsInstance(got, talk_tg_media_queue.Entry, got)

        def open_queue():
            log = talk_tg_media_queue.MediaQueue(path)
            self.addCleanup(log.close)
            return log

        def read(log):
            live = [n for n in (1, 2) if isinstance(log.get(n), talk_tg_media_queue.Entry)]
            corrupt = log.counts["corrupt"]
            log.close()
            return live, corrupt
        return path, open_queue, write, read, [1], [1, 2]

    LOGS = ("job_stops", "turn_links", "attachments", "media_queue")

    def test_neg_unknown_newer_state_is_refused_not_overwritten(self):
        for name in self.DOCUMENTS:
            forms = getattr(self, name)(self.root())[1]
            self.assertGreaterEqual(len(forms), 2)
            for label in forms:
                with self.subTest(file=name, form=label):
                    path, fresh, check = getattr(self, name)(self.root())
                    path.write_bytes(fresh[label])
                    check(path)
                    self.assertEqual(path.read_bytes(), fresh[label])
        for name in self.LOGS:
            with self.subTest(file=name, form="new line"):
                path, open_log, write, read, _, two = getattr(self, name)(self.root())
                self.close_after(open_log(), lambda log: write(log, 1))
                line = path.read_bytes().splitlines()[0]
                # the same record of a newer version: a new key, on an id that is not used elsewhere
                newer = dump({**json.loads(line.replace(b"1", b"9")), "added_later": True}) + b"\n"
                path.write_bytes(path.read_bytes() + newer)
                before = path.read_bytes()
                self.close_after(open_log(), lambda log: write(log, 2))
                after = path.read_bytes()
                self.assertTrue(after.startswith(before) and len(after) > len(before))
                self.assertEqual(read(open_log()), (two, 1))  # the old and the new record live, one line counted
        with self.subTest(file="conversation", form="version 2"):
            path = self.root() / "conversation.json"
            store, _ = conversation.ConversationStore.open(path)
            store.append(role="user", kind="user", text="merhaba")
            state = json.loads(path.read_bytes())["state"]
            body = {"version": 2, "state": state}
            newer = dump({**body, "integrity": conversation._integrity(body)})  # honest digest: only the version is new
            path.write_bytes(newer)
            with self.assertRaisesRegex(conversation.CorruptConversation, "unknown conversation schema version"):
                conversation.read_verified(path)
            self.assertEqual(path.read_bytes(), newer)
            store, told = conversation.ConversationStore.open(path)
            store.append(role="user", kind="user", text="yeni")
            kept = list(path.parent.glob("conversation.corrupt-*.json"))
            self.assertEqual([k.read_bytes() for k in kept], [newer])
            self.assertIn(kept[0].name, told)
        with self.subTest(file="database", form="schema 11"):
            path = self.root() / "jarvis.db"
            memory.SQLiteMemoryStore(path).create_project("Ev")
            self.sql(path, "UPDATE schema_version SET version = 11")
            before = self.sql(path, "SELECT * FROM projects ORDER BY id")
            with self.assertRaisesRegex(RuntimeError, "schema 11 is newer than supported 10"):
                memory.SQLiteMemoryStore(path)
            self.assertEqual(self.sql(path, "SELECT version FROM schema_version"), [(11,)])
            self.assertEqual(self.sql(path, "SELECT * FROM projects ORDER BY id"), before)

    def close_after(self, log, use):
        try:
            use(log)
        finally:
            getattr(log, "close", lambda: None)()

    def sql(self, path, text):
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            return db.execute(text).fetchall()

    def test_schema_10_database_opens(self):
        self.assertEqual(memory.SCHEMA_VERSION, 10)  # the version an older app can still open
        path = self.root() / "jarvis.db"
        made = memory.SQLiteMemoryStore(path).create_project("Ev")
        # additive only: a table this version does not know must not stop it, and must survive the open
        self.sql(path, "CREATE TABLE added_later (id INTEGER PRIMARY KEY, note TEXT)")
        self.sql(path, "INSERT INTO added_later (note) VALUES ('kept')")
        again = memory.SQLiteMemoryStore(path)
        self.assertEqual(again.schema_version(), 10)
        self.assertIn(made, again.list_projects())
        self.assertEqual(self.sql(path, "SELECT version FROM schema_version"), [(10,)])
        self.assertEqual(self.sql(path, "SELECT note FROM added_later"), [("kept",)])

    def test_state_files_round_trip(self):
        with self.subTest(file="topics"):
            path = self.topics(self.root())[0]
            again = talk_topics.open_store(path)
            self.assertEqual((again.problem, list(again.topics)), (None, [talk_topics.GENEL, "Ev"]))
        with self.subTest(file="devices"):
            root = self.root()
            self.devices(root)
            self.assertEqual([d.name for d in devices.Registry(root).list()], ["phone"])
        with self.subTest(file="lock"):
            root = self.root()
            self.lock(root)
            home = str(root / "talk")
            held = talk_home.acquire(home, "boot-1", 12, 1001.0, alive=lambda *_: True)
            self.assertEqual(getattr(held, "code", held), "HELD")
            taken = talk_home.acquire(home, "boot-1", 12, 1001.0, alive=lambda *_: False)
            self.assertIsInstance(taken, talk_home.Lease, taken)
        with self.subTest(file="service"):
            got = service_config.load(str(self.service(self.root())[0]))
            self.assertEqual(getattr(got, "port", got), 48200)
        with self.subTest(file="offset"):
            with contextlib.closing(talk_tg_wire.OffsetFile(self.offset(self.root())[0])) as store:
                self.assertEqual(telegram_offset.load_state(store.load()), 41)
        for name in self.LOGS:
            with self.subTest(file=name):
                _, open_log, write, read, one, two = getattr(self, name)(self.root())
                self.close_after(open_log(), lambda log: write(log, 1))
                self.assertEqual(read(open_log()), (one, 0))
                self.close_after(open_log(), lambda log: write(log, 2))
                self.assertEqual(read(open_log()), (two, 0))
        with self.subTest(file="conversation"):
            path = self.root() / "conversation.json"
            store, _ = conversation.ConversationStore.open(path)
            store.append(role="user", kind="user", text="merhaba")
            again, told = conversation.ConversationStore.open(path)
            self.assertEqual((again.state, told), (store.state, ""))

    # POLT2: the values themselves after going back, one test per item of CDX-E7STATE1.

    def test_talk_root_is_built_in_a_plain_ascii_temp_folder(self):  # F2
        odd, plain = self.tmp / "ge\u00e7ici", self.tmp / "plain"
        odd.mkdir()
        plain.mkdir()
        with plain_temp((str(odd), str(plain))) as made:
            self.assertEqual(pathlib.Path(os.path.realpath(made)).parent, plain)
        with self.assertRaisesRegex(RuntimeError, "no plain ASCII temp folder"):
            plain_temp((str(odd),))
        self.assertEqual(list(odd.iterdir()), [])  # a folder that does not fit is not left behind

    def test_paired_key_still_opens_after_going_back(self):  # F3
        root = self.root()
        reg = devices.Registry(root)
        paired = reg.pair(reg.issue_code(1000.0), "phone", 1001.0)
        self.assertIsInstance(paired, devices.Paired)
        self.assertEqual(devices.Registry(root).check(paired.key, 1002.0), paired.device.id)

    def test_finding_bare_offset_writer_replaces_a_newer_file(self):  # F4, a finding: see build/reports/POLT2.md
        path, forms, _ = self.offset(self.root())
        for label, newer in forms.items():
            with self.subTest(form=label):
                path.write_bytes(newer)
                client = Client([{"update_id": 41, "poll": {}}])  # an inbox that read on would store 42
                with contextlib.closing(talk_tg_wire.OffsetFile(path)) as store:
                    box = talk_tg_in.TgInbox(client, store, CHAT, Clock(), enabled=True, results=(
                        telegram_client.Ok, telegram_client.Refused, telegram_client.Failed))
                    self.assertEqual((box.take(4), box.ack(41)), ([], False))
                    self.assertEqual(path.read_bytes(), newer)  # the inbox, take and ack, leaves the newer file alone
                    # The writer itself does not look first. When it learns to refuse, turn these two lines around.
                    self.assertIs(store.save(telegram_offset.dump_state(42)), True)
                    self.assertEqual(telegram_offset.load_state(store.load()), 42)

    def test_media_queue_refuses_the_newer_id(self):  # F5
        path, open_queue, write, _, _, _ = self.media_queue(self.root())
        self.close_after(open_queue(), lambda log: write(log, 1))
        line = json.loads(path.read_bytes().splitlines()[0].replace(b"1", b"9"))
        got = []
        for label, extra, want in (("known form", {}, talk_tg_media_queue.Entry),
                                   ("newer form", {"added_later": True}, talk_tg_media_queue.Refused)):
            with self.subTest(form=label):  # the known form shows that id 9 is refused for the new key alone
                path.write_bytes(dump({**line, **extra}) + b"\n")
                self.close_after(open_queue(), lambda log: got.append(log.get(9)))
                self.assertIsInstance(got[-1], want)
        self.assertEqual(got[-1], talk_tg_media_queue.Refused("unknown"))

    def test_newer_conversation_put_under_an_open_store_is_set_aside(self):  # F7: the branch in flush()
        path = self.root() / "conversation.json"
        store, _ = conversation.ConversationStore.open(path)
        store.append(role="user", kind="user", text="merhaba")
        body = {"version": 2, "state": json.loads(path.read_bytes())["state"]}
        newer = dump({**body, "integrity": conversation._integrity(body)})
        path.write_bytes(newer)
        store.append(role="user", kind="user", text="yeni")
        self.assertEqual([k.read_bytes() for k in path.parent.glob("conversation.corrupt-*.json")], [newer])
        self.assertIn("unknown conversation schema version", store.diagnostic)
        self.assertEqual([t.text for t in conversation.read_verified(path)[0].turns], ["merhaba", "yeni"])

    def test_topic_binding_survives(self):  # F8
        again = talk_topics.open_store(self.topics(self.root())[0])
        self.assertEqual(again.topic_of(TURN), "Ev")

    def test_appended_turn_is_in_the_reopened_conversation(self):  # F9
        path = self.root() / "conversation.json"
        store, _ = conversation.ConversationStore.open(path)
        store.append(role="user", kind="user", text="merhaba")
        again, _ = conversation.ConversationStore.open(path)
        self.assertEqual([(t.role, t.kind, t.text) for t in again.state.turns], [("user", "user", "merhaba")])


if __name__ == "__main__":
    unittest.main()
