"""HOSTPARITY1: the service service_host.build builds carries every window-facing component.

ROWS is the one list: a new window-facing component adds a row here. Each row says how the component is
reached, what "present" means in the view and what "absent (reason)" looks like. parity() checks every row
in the remote view (through the net server) and in the local window's view (port.LOCAL_DEVICE): each row
is present, or absent with the reason the table gives, never silently empty.
"""
from __future__ import annotations

import itertools
import os
import threading
import unittest
from unittest import mock
from collections import namedtuple
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS

from jarvis import brain_choice, brain_port, talk_redact, talk_tg_wire, telegram_client
from jarvis.face import holo_view, keystore, md_blocks, net_server, port, service_config, service_host, wire
from jarvis.face.port import Command
from jarvis.face.local_service import LocalService
from jarvis.face.view import chip_dict
from tests.test_brain_menu import ROWS as MENU_ROWS, catalog_file
from tests.test_face_host_feed import FIRST_TOPICS, NOW, lane_ids, make_root
from tests.test_face_local_service import until
from tests.test_face_net_server import TAIL, FakeConn, live_run, req
from tests.test_face_service_host import Brain, IntakeLaunch, WorkLaunch, put_brief, start_parts
from tests.test_remaining_add import INBOX, SHOWN, seed

SIDES = ("remote", "local")
JOB = "0123456789abcdef0123456789abcdef"
AUDIO = {"remote": "a" * 32, "local": "b" * 32}  # the fake transcriber's upload id is the audio body itself
SPEECH = {"remote": (0, b"RIFF-remote"), "local": (1, b"RIFF-local")}  # outbox index and bytes per side
FILE = {"remote": "uzak.txt", "local": "yerel.txt"}
OUTPUT = ("d.md", b"# not")  # CHATFILEWIRE1: a BOOKS file the reply wrote, in the host's own output folder
OUTPUT_JOB = {"remote": "c" * 32, "local": "d" * 32}
SLICE = "S1"  # the board's queue row: a conveyor control the view accepts

Row = namedtuple("Row", "name reached present absent act probe")


class Transcriber:
    """Fake dictation engine: submit answers the body as the id, every result is done; no model, no home."""

    def submit(self, body):
        return body.decode("ascii")

    def result(self, _blob_id):
        return NS(status="done", text="merhaba", truncated=False, reason="")

    def forget(self, _blob_id):
        return None

    def close(self):
        return None


def _speaking_tts():
    """A built speech engine with no model and no audio device: the host makes its Speaker from it."""
    return NS(speak=lambda _text: b""), ""


def _raising_tts():
    raise RuntimeError("tts construction failed")


# --- how each row is reached (done once per side, before the views are read) ---

def _upload(run, kind, name, body):
    head = "".join(f"{k}: {v}\r\n" for k, v in wire.encode_blob_headers(kind, name).items())
    status, raw = run.ask(req("POST", "/blob", body, run.key, net_server.BLOB_TYPE, head))
    return wire.decode_blob_response(raw)[1] if status == 200 else None


LOCAL_ANSWER = "Saat 11:00."  # E1LOCALWIRE1: NOW at the injected offset of +180 minutes
DAY_ANSWER = "Bugün kayıtlı iş yok."  # AC9ASK1: the day text of an empty journal
BOOKS = {"a.xlsx": (brain_port.VERIFIED, "doğrulandı"), "b.xlsx": (brain_port.UNVERIFIED, "üretildi, doğrulanmadı"),
         "c.xlsx": (brain_port.UNKNOWN, "bilinmiyor"), "d.md": (brain_port.UNKNOWN, None)}  # XLSXLABEL1: state, label
CSV_ANSWER = "```csv\nad,adet\nelma,3\n```"  # STUDIOCSV1: the fake brain answers with one csv fence


def _csv_port():
    """E1LOCALWIRE1: the same answer from a real BrainPort over a fake runner; only such a brain has local answers."""
    def runner(argv, stdin, timeout):
        return 0, CSV_ANSWER.encode(), "s-1", False

    made = brain_port.BrainPort(runner, lambda *_a: ("brain",), object(), {}, lambda: 0.0, 30.0, 1000)
    plain = made.ask

    def ask(*args, **kw):  # XLSXLABEL1: each answer also made the BOOKS files
        got = plain(*args, **kw)
        return replace(got, outputs=tuple(BOOKS), output_states=tuple(s for s, _ in BOOKS.values())) \
            if type(got) is brain_port.Reply else got
    made.ask = ask  # on the object, not a subclass: only an exact BrainPort has local answers
    return made


def _command(run, side, command):
    if side == "remote":
        return run.ask(req("POST", "/command", wire.encode_command(command), run.key))
    fields = {f: getattr(command, f) for f in port.COMMANDS[command.name]}
    return run.service.send({"name": command.name, **fields}, device="")


def act_outbox(run, side):
    index, data = SPEECH[side]
    run.svc.outbox.put(run.device if side == "remote" else port.LOCAL_DEVICE, "speech", JOB, index, data)


def act_dictation(run, side):
    body = AUDIO[side].encode("ascii")
    if side == "remote":
        _upload(run, "audio", "a.wav", body)
    else:
        run.service.sink("audio", "a.wav", body)  # the in-process window's route into the same sink


def act_conv(run, side):
    _command(run, side, Command("conveyor_control", action="hold_slice", slice=SLICE, n=0))


def act_attach(run, side):
    data = f"{side} not\n".encode()
    blob = _upload(run, "file", FILE[side], data) if side == "remote" else run.service.put_file(FILE[side], data)[0]
    _command(run, side, Command("attach_blob", blob_id=blob))


def act_csv(run, side):
    _command(run, side, Command("send_text", text=f"{side} tablo"))
    want = {"remote": 1, "local": 2}[side]  # remote acts first; each send gets its own answer row; runs before attachments (a send binds draft chips)
    until(lambda: sum(r.text == CSV_ANSWER for r in run.local_view().rows) >= want)


def act_output(run, side):
    row = next(r.entry_id for r in run.local_view().rows if r.text == CSV_ANSWER)
    _command(run, side, Command("output_get", entry_id=row, index=tuple(BOOKS).index(OUTPUT[0]), job=OUTPUT_JOB[side]))


def act_local(run, side):
    _command(run, side, Command("send_text", text="saat kaç"))
    want = {"remote": 1, "local": 2}[side]
    until(lambda: sum(r.text == LOCAL_ANSWER for r in run.local_view().rows) >= want)


def act_day(run, side):
    _command(run, side, Command("send_text", text="bugün ne yaptın"))
    want = {"remote": 1, "local": 2}[side]
    until(lambda: sum(r.text == DAY_ANSWER for r in run.local_view().rows) >= want)


def act_job_detail(run, side):
    if side == SIDES[0]:  # AC3WIRE1: one live run for both sides; its snapshot is read on the service's own thread
        live_run(run, "r1", "ilk satır")
        until(lambda: run.local_view().job_detail)


# --- what "present" means in one side's view ---

def probe_pane_feed(_run, _side, view):
    return (lane_ids(view.board) == (["A1"], [SLICE]) and type(view.remaining) is dict
            and [row["part"] for row in view.remaining["rows"]] == ["Beyin"] and view.topics == FIRST_TOPICS)


def probe_topics(run, _side, view):
    return view.topic_switch is True and run.svc._focus.topics == ("Genel",)


def probe_proposals(_run, _side, view):
    return view.proposals == SHOWN  # newest 5 deferred, [{id, summary}]; decisions, questions, .part and junk skipped


def probe_speaker(_run, _side, view):
    return view.speech_available is True


def probe_jobs(_run, _side, view):
    return type(view.jobs) is dict and type(view.jobs.get("running")) is list


def probe_outbox(run, side, _view):
    index, data = SPEECH[side]
    if side == "remote":
        return run.ask(req("GET", f"/blob/out/speech/{JOB}/{index}", key=run.key)) == (200, data)
    return run.svc.fetch("speech", JOB, index) == (200, data)


def probe_output(run, side, _view):
    if side == "remote":
        return run.ask(req("GET", f"/blob/out/output/{OUTPUT_JOB[side]}/0", key=run.key)) == (200, OUTPUT[1])
    return run.service.fetch("output", OUTPUT_JOB[side], 0) == (200, OUTPUT[1])


def probe_dictation(_run, side, view):
    return any((t.blob_id, t.state, t.text) == (AUDIO[side], "done", "merhaba") for t in view.transcripts)


def probe_conv(_run, _side, view):
    return SLICE in [row.get("slice") for row in view.conveyor_requests]


def probe_attach(_run, side, view):
    return any(c.name == FILE[side] and c.attachment_id.startswith("att_") for c in view.draft_chips)


def probe_csv_table(_run, _side, view):
    answers = [r.text for r in view.rows if r.text == CSV_ANSWER]
    blocks = [md_blocks.parse(t[:md_blocks.MAX_INPUT_CHARS]).blocks for t in answers]  # as view.blocks_of reads it
    want = md_blocks.Block("table", header=((md_blocks.Inline("text", "ad"),), (md_blocks.Inline("text", "adet"),)),
                           rows=(((md_blocks.Inline("text", "elma"),), (md_blocks.Inline("text", "3"),)),),
                           align=("", ""))
    return len(answers) == 2 and blocks == [(want,)] * 2


def probe_workbook_state(_run, _side, view):
    """The labels as the window itself reads them from the row's chips (view.chip_dict)."""
    want = {name: label for name, (_state, label) in BOOKS.items()}
    rows = [r for r in view.rows if r.text == CSV_ANSWER]
    return len(rows) == 2 and all(
        {c.name: chip_dict(c).get("stateLabel") for c in r.chips} == want for r in rows)


def probe_local(_run, _side, view):
    return sum(r.text == LOCAL_ANSWER for r in view.rows) == 2  # both sides' questions, in both views


def probe_day(_run, _side, view):
    return sum(r.text == DAY_ANSWER for r in view.rows) == 2  # both sides' questions, in both views


def probe_job_detail(_run, _side, view):
    return [row["preview"] for row in view.job_detail] == ["ilk satır"]  # shown on both sides (Salih, 22 Dec)


def act_start(run, side):
    """Başlat at the PC's own window only; both sides then see the one plan card."""
    if side != "local":
        return
    assert until(lambda: run.local_view().remaining_ids)
    item_id = run.local_view().remaining_ids[0]
    put_brief(run.root, item_id)
    got = run.service.send({"name": "remaining_start", "item_id": item_id}, port.LOCAL_DEVICE)
    assert type(got) is Command, got
    assert until(lambda: run.local_view().open_cards), [r.text for r in run.local_view().rows]


def probe_start(_run, _side, view):
    cards = [r.entry_id.partition(":")[2] for r in view.rows if str(r.entry_id).startswith("card:")]
    return len(cards) == 1 and set(cards) == set(view.open_cards)


def probe_card_line(_run, _side, view):
    """Every card has exactly one line of its own, and that line stands above it."""
    ids = [str(r.entry_id) for r in view.rows]
    cards = [name.partition(":")[2] for name in ids if name.startswith("card:")]
    return bool(cards) and [name for name in ids if name.startswith("card-line:")] == [f"card-line:{c}" for c in cards] \
        and all(ids.index(f"card-line:{c}") < ids.index(f"card:{c}") for c in cards)


def probe_work_go(_run, _side, view):
    jobs = getattr(view, "jobs", None)  # a missing or broken pane is named by the jobs row
    return type(jobs) is dict and any("go" in job for job in jobs.get("queued", ()))


def probe_phone_ready(_run, _side, view):
    return view.phone_ready is True


def probe_alert(_run, _side, view):
    return view.alert is not None


ROWS = (
    Row("pane_feed", "local_service.default_feed(root, clock), polled by the host (HOSTFEED1)",
        "board lanes/queue, kalanlar rows and the Konular pane in the view", None, None, probe_pane_feed),
    Row("topics", "talk_topics.open_store(talk/state/topics.json) -> default_feed and focus (TOPICWIRE1)",
        "topic_switch is True and the store holds the topic the pane shows", None, None, probe_topics),
    Row("proposals", "local_service.default_feed: proposals.newest(talk/inbox) in the pane feed (REMAININGADD1)",
        "proposals: newest 5 deferred inbox records [{id, summary}]", None, None, probe_proposals),
    Row("speaker", "parts['tts'] -> talk_tts.Speaker (SPEAKPORT1S)", "speech_available is True", None, None,
        probe_speaker),
    Row("jobs", "job_sources.make(talk/state) -> Sources feeding view.jobs", "view.jobs is the JOBVIEW1 pane",
        None, None, probe_jobs),
    Row("outbox", "the net servers serve the service's own outbox (SPEAKBLOB0)",
        "a chunk put for the device comes back on its fetch route", None, act_outbox, probe_outbox),
    Row("dictation", "dictation.DictationService over parts['dictation'] (transcripts, put_file)",
        "an uploaded audio's transcript is in the view", None, act_dictation, probe_dictation),
    Row("conv_receipts", "conv_request.Writer(talk/state) behind conveyor_control (FACECONVCTL1)",
        "the device's conveyor_requests carry its request", None, act_conv, probe_conv),
    Row("csv_table", "parts['brain'] answer row -> md_blocks.parse, as view.blocks_of (STUDIOCSV1)",
        "a ```csv answer row reads as one table block", None, act_csv, probe_csv_table),
    Row("workbook_state", "parts['brain'] Reply.output_states -> _PortBrain.output_states -> Chip.state (XLSXLABEL1)",
        "each made .xlsx chip has its state label, the .md chip has none", None, None, probe_workbook_state),
    Row("local_answer", "parts['tz'] and wall -> brain_local.answer before the brain (E1LOCALWIRE1)",
        "each side's \"saat kaç\" is answered with the time", None, act_local, probe_local),
    Row("day_answer", "Host.day_text -> the service's day_text before the brain (AC9ASK1)",
        "each side's \"bugün ne yaptın\" is answered from the day journal", None, act_day, probe_day),
    Row("attachments", "file_blobs.FileBlobs + talk_attach_index.AttachIndex behind attach_blob (ATTINTAKE1S)",
        "an attached file is a draft chip with its attachment id", None, act_attach, probe_attach),
    Row("job_detail", "parts['work'] -> job_sources.WorkRuns.detail, polled by the service (AC3WIRE1)",
        "a live run's step row with its redacted preview", None, act_job_detail, probe_job_detail),
    Row("work_starts", "parts['starts'] over parts['cards'] -> WorkStarts: Başlat -> intake child -> plan card (AC2WIRE1)",
        "the one open plan card is a row of the view", None, act_start, probe_start),
    Row("work_go", "parts['starts'] -> WorkStarts.offers -> the queued row's question (VXMARK1); shown live, with the remote "
        "window's refusal, in test_live_mark", "an approved small plan's row carries its question",
        "this config names no live folders: no row offers a real run", None, probe_work_go),
    Row("card_line", "parts['starts'] -> the service's own log line before the card (AC2WIRE2)",
        "each open card has one card-line row of its own above it", None, None, probe_card_line),
    Row("output_file", "parts['output_folder'] + brain.outputs_for -> output_get -> the asking device's outbox (CHATFILEWIRE1)",
        "a reply's written file comes back on the asking window's own door", None, act_output, probe_output),
    Row("phone_ready", "PHONESENDSVC1: not on main, nothing sets phone_ready",
        "phone_ready is True", "not wired", None, probe_phone_ready),
    Row("alert", "parts['attention_mode'] -> _Attention -> AttnService (E3SERVICE1); shown live in test_e3_service, "
        "closed from both windows in test_e3_view.LadderTests",
        "view.alert is the open alert", "mode shadow shows nothing", None, probe_alert),
)


def parity(run, views=None):
    """One "<row> <side>: ..." line per row that is not as the table says; [] when every row holds."""
    views = views or {"remote": run.remote_view(), "local": run.local_view()}
    failures = []
    for row in ROWS:
        for side in SIDES:
            try:
                seen = "present" if row.probe(run, side, views[side]) is True else "absent"
            except Exception as exc:  # noqa: BLE001 - a probe that raises is a failed row, reported by name
                seen = f"error {exc!r}"
            want = "present" if row.absent is None else "absent"
            if seen != want:
                failures.append(f"{row.name} {side}: want {want}, saw {seen}")
    return failures


class ParityCase(unittest.TestCase):
    def start(self, tts=_speaking_tts, inbox=INBOX, **more):
        """The real host over a temp root; fakes for the store, listener, brain, dictation engine and tts only.

        more: further parts of a caller (E1LOCALWIRE1), put over the ones below."""
        servers, lines, ticks = [], [], itertools.count(1000, 10)

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")  # in-process: nothing binds

        store = NS(load=lambda *_a: port.Refusal("missing"), load_address=lambda *_a: port.Refusal("missing"),
                   save=lambda _key: None, save_address=lambda *_a: None)
        parts = {"store": lambda: store, "brain": _csv_port, "tz": lambda _now: 180, "clock": lambda: float(next(ticks)), "wall": lambda: NOW,
                 "dictation": lambda _talk: Transcriber(), "tts": tts, "serve": serve}
        intake = IntakeLaunch()
        starts = start_parts(intake, WorkLaunch())
        parts.update(cards=starts["cards"], starts=starts["starts"], **more)  # the runner stays the host's own
        root = make_root(self)
        out = root / "cikti"
        out.mkdir(exist_ok=True)
        (out / OUTPUT[0]).write_bytes(OUTPUT[1])
        parts.setdefault("output_folder", os.path.realpath(out))
        seed(root / "talk" / "inbox", inbox)  # deferred proposals: read by the host's own pane feed
        host = service_host.build(root, service_config.ServiceConfig(port=47123), parts)
        self.assertIsNone(host.start(say=lines.append))
        self.addCleanup(host.stop, 5.0)
        paired = host._registry.pair(host._registry.issue_code(NOW), "phone", NOW)

        def ask(raw):
            conn = FakeConn(raw)
            servers[0].handle_connection(conn, TAIL)
            head, _, body = conn.sent.partition(b"\r\n\r\n")
            return int(head.split(b" ")[1]), body

        def remote_view():
            status, body = ask(req("GET", "/view?since=0", key=paired.key))
            return wire.decode_view(body)[2] if status == 200 else None

        run = NS(host=host, service=host._service, svc=host._service._inner, servers=servers, lines=lines,
                 ask=ask, key=paired.key, device=paired.device.id, remote_view=remote_view,
                 local_view=lambda: host._service.view(port.LOCAL_DEVICE), root=root, intake=intake)
        self.assertTrue(until(lambda: run.svc.feed_counters()["changes"] >= 1))  # the pane feed published once
        for row in ROWS:
            for side in SIDES:
                if row.act is not None:
                    row.act(run, side)
        return run


class HostParityTests(ParityCase):
    def test_a1_every_row_is_present_or_absent_with_its_reason_in_both_views(self):
        run = self.start()
        self.assertEqual([], parity(run))

    def test_a1_the_components_are_the_hosts_own(self):
        run = self.start()
        self.assertIs(run.svc._jobs, run.host._jobs)
        self.assertIs(run.svc._speaker, run.host._speaker)
        self.assertIs(run.svc._files, run.service.files)
        self.assertIs(run.svc._attach, run.host._attach)
        self.assertEqual([run.svc.outbox], [server._outbox for server in run.servers])

    def test_a1_phone_ready_is_absent_not_wired(self):
        row = {r.name: r for r in ROWS}["phone_ready"]
        self.assertEqual("not wired", row.absent)
        run = self.start()
        self.assertEqual([False, False], [run.remote_view().phone_ready, run.local_view().phone_ready])

    def test_a2_the_table_is_one_list_with_a_reach_and_a_present_rule_per_row(self):
        names = [row.name for row in ROWS]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual({"pane_feed", "proposals", "speaker", "jobs", "outbox", "dictation", "conv_receipts",
                          "workbook_state",
                          "attachments", "csv_table", "local_answer", "day_answer", "job_detail", "work_starts",
                          "work_go",  # CHANGED ASSERT (VXMARK1FIX): the click on "Gerçekten çalıştır"
                          "card_line", "phone_ready", "topics", "alert", "output_file"}, set(names))
        for row in ROWS:
            with self.subTest(row=row.name):
                self.assertTrue(row.reached and row.present)
                self.assertTrue(callable(row.probe))
                self.assertIn(type(row.absent), (type(None), str))

    def test_negative_a_raising_tts_part_turns_the_speaker_row_red_by_name(self):
        run = self.start(tts=_raising_tts)  # the host degrades: start succeeds, the speaker is never built
        self.assertIn("ses: error", run.lines)
        failures = parity(run)
        self.assertEqual(["speaker remote: want present, saw absent", "speaker local: want present, saw absent"],
                         failures)
        with self.assertRaisesRegex(AssertionError, "speaker"):
            self.assertEqual([], failures)

    def test_negative_no_deferred_record_turns_the_proposals_row_red_by_name(self):
        run = self.start(inbox=INBOX[7:])  # decisions, a question, a .part and junk only: the view carries none
        self.assertEqual(["proposals remote: want present, saw absent", "proposals local: want present, saw absent"],
                         parity(run))

    def test_negative_a_host_without_an_output_folder_turns_the_file_row_red_by_name(self):
        lines = parity(self.start(output_folder=None))
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(all(line.startswith("output_file ") for line in lines), lines)

    def test_negative_a_probe_that_raises_is_a_named_failure_not_a_pass(self):
        run = self.start()
        views = {"remote": run.remote_view(), "local": NS(**{s: getattr(run.local_view(), s)
                                                            for s in port.ViewModel.__slots__ if s != "jobs"})}
        want = "jobs local: want present, saw error AttributeError(\"'types.SimpleNamespace' object has no attribute 'jobs'\")"
        self.assertEqual([want], parity(run, views))

    def test_ck10_remote_and_local_views_read_together_keep_every_row(self):
        run = self.start()
        seen, problems = [], []

        def read():
            try:
                for _ in range(10):
                    seen.append(parity(run, {"remote": run.remote_view(), "local": run.local_view()}))
            except Exception as exc:  # noqa: BLE001 - reported below, never swallowed
                problems.append(repr(exc))

        workers = [threading.Thread(target=read) for _ in range(2)]  # two readers: the outbox's per-device slots
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(30)
        self.assertEqual([], problems)
        self.assertEqual([[]] * 20, seen)


class EchoBrain(Brain):
    def ask(self, text, *_a, **_k):
        return brain_port.Reply("cevap " + str(text), False, brain_port.Counters(0, 0.0, 0, 0))


class LocalWindowPinTests(unittest.TestCase):
    """FACEEMPTY1-PIN: the local window keeps its device id and its rows across a host restart."""

    def boot(self, root, saved, ticks, wrap=keystore.DeviceKey, remote_bind="", **more):
        """The real host over root; the store fake keeps the paired key in saved, load answers wrap(key).
        servers: the loopback listener, then the one of remote_bind when it is set."""
        servers, seen = [], {}

        def serve(svc, registry, bind, port_number, interfaces, sink, local_device=None, **options):
            seen.setdefault("device", local_device)
            servers.append(net_server.Server(
                svc, registry, bind, port_number, interfaces, sink, local_device, view_wait=0, poll=0,
                clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda _s: None, log=lambda _l: None,
                outbox=options.get("outbox")))
            ready = threading.Event()
            ready.set()
            return NS(listening=ready, stop=lambda *_a: "stopped")  # in-process: nothing binds

        store = NS(load=lambda *_a: wrap(saved["key"]) if "key" in saved else port.Refusal("missing"),
                   load_address=lambda *_a: saved.get("addr", port.Refusal("missing")),
                   save=lambda key: saved.__setitem__("key", key),
                   save_address=lambda ip, p: saved.__setitem__("addr", (ip, p)))
        parts = {"store": lambda: store, "brain": EchoBrain, "clock": lambda: float(next(ticks)), "wall": lambda: NOW,
                 "dictation": lambda _talk: None, "tts": _speaking_tts, "serve": serve, **more}
        settings = service_config.ServiceConfig(port=47123, remote_bind=remote_bind, telegram_enabled="telegram" in more)
        host = service_host.build(root, settings, parts)
        self.addCleanup(host.stop, 5.0)  # registered before start: a failed start still stops its workers
        self.assertIsNone(host.start(say=lambda _l: None))

        def ask(raw, peer=net_server.LOOPBACK, at=0):
            conn = FakeConn(raw)
            servers[at].handle_connection(conn, peer)
            head, _, body = conn.sent.partition(b"\r\n\r\n")
            return int(head.split(b" ")[1]), body

        def rows(key, peer=net_server.LOOPBACK):
            status, body = ask(req("GET", "/view?since=0", key=key), peer)
            return status, ([(r.who, r.text) for r in wire.decode_view(body)[2].rows] if status == 200 else None)

        return NS(host=host, device=seen["device"], ask=ask, rows=rows)

    def two_sends(self, run, key):
        for text in ("naber", "aaa"):
            status, _ = run.ask(req("POST", "/command", wire.encode_command(Command("send_text", text=text)), key))
            self.assertEqual(200, status)
        self.assertTrue(until(lambda: len(run.host._service.view(None).rows) >= 4))
        status, first = run.rows(key)
        self.assertEqual(200, status)
        self.assertEqual(["naber", "cevap naber", "aaa", "cevap aaa"], [text for _, text in first])
        return first

    def test_a_restart_keeps_the_local_device_id_and_the_four_rows(self):
        root, saved, ticks = make_root(self), {}, itertools.count(1000, 10)
        run = self.boot(root, saved, ticks)
        key = saved["key"]
        first = self.two_sends(run, key)
        self.assertEqual("stopped", run.host.stop(5.0))  # never rebuild over a still-running host
        again = self.boot(root, saved, ticks)
        self.assertEqual(run.device, again.device)
        self.assertEqual(key, saved["key"])  # no re-pair: the stored key is still the one saved
        self.assertTrue(until(lambda: len(again.host._service.view(None).rows) >= 4))
        self.assertEqual((200, first), again.rows(key))

    def test_negative_a_store_that_loads_no_device_key_re_pairs_and_the_old_key_is_refused(self):
        root, saved, ticks = make_root(self), {}, itertools.count(1000, 10)
        run = self.boot(root, saved, ticks)
        old = saved["key"]
        self.two_sends(run, old)
        self.assertEqual("stopped", run.host.stop(5.0))
        again = self.boot(root, saved, ticks, wrap=str)  # a bare str, not keystore.DeviceKey
        self.assertNotEqual(run.device, again.device)
        self.assertNotEqual(old, saved["key"])
        self.assertEqual((401, None), again.rows(old))
        self.assertEqual(200, again.rows(saved["key"])[0])

    def test_negative_a_non_loopback_peer_with_the_local_key_is_not_served(self):
        saved = {}
        run = self.boot(make_root(self), saved, itertools.count(1000, 10))
        key = saved["key"]
        paired = run.host._registry.pair(run.host._registry.issue_code(NOW), "phone", NOW)
        self.assertEqual((200, []), run.rows(paired.key, TAIL))  # control: TAIL itself is served for a paired remote key
        self.assertEqual(200, run.rows(key)[0])  # the same key is good from 127.0.0.1
        self.assertEqual((401, None), run.rows(key, TAIL))
        status, _ = run.ask(req("POST", "/command", wire.encode_command(Command("send_text", text="uzak")), key), TAIL)
        self.assertEqual(401, status)
        self.assertEqual(0, len(run.host._service.view(None).rows))  # nothing was sent as the local window


class BrainChoiceSetupTests(unittest.TestCase):
    """BRAINPICK3A on service_host.build: this PC's own window (its paired key over loopback) and
    port.LOCAL_DEVICE save the pick; a paired phone or Nitro is refused. It shows nothing, so it is no ROWS row."""

    boot = LocalWindowPinTests.boot

    def setUp(self):
        self.root, self.saved, self.ticks = make_root(self), {}, itertools.count(1000, 10)
        self.catalog = catalog_file(self.root / "catalog.json", MENU_ROWS)
        self.file = brain_choice.path(self.root)

    def pick(self, run, family, effort, key=None, peer=net_server.LOOPBACK):
        raw = wire.encode_command(Command("brain_choice", family=family, effort=effort))
        status, body = run.ask(req("POST", "/command", raw, key or self.saved["key"]), peer)
        self.assertEqual(200, status)
        return wire.decode_command_response(body)

    def assertUnchanged(self, run, reason, *ask, **kw):
        """Refused for reason; the pick file and what the window shows are as they were."""
        before, rows = self.file.read_bytes(), run.rows(self.saved["key"])
        self.assertEqual((port.Refusal(reason), None), self.pick(run, *ask, **kw))
        self.assertEqual((before, rows), (self.file.read_bytes(), run.rows(self.saved["key"])))

    def booted(self):
        run = self.boot(self.root, self.saved, self.ticks, catalog=self.catalog)
        self.assertEqual((None, None), self.pick(run, "opus", "max"))  # {"ok": true}
        self.assertEqual(("opus", "max"), brain_choice.load(self.root))
        return run

    def test_neg_invalid_choice_refused_view_unchanged(self):
        run = self.booted()
        self.assertUnchanged(run, "unknown_model", "gpt", "max")
        self.assertUnchanged(run, "bad_effort", "sonnet", "max")

    def test_neg_save_oserror_refused_view_unchanged(self):
        run = self.booted()
        with mock.patch.object(brain_choice.os, "replace", side_effect=OSError("full")):
            self.assertUnchanged(run, "save_failed", "sonnet", "low")

    def test_neg_remote_device_cannot_change_brain(self):
        run = self.booted()
        phone = run.host._registry.pair(run.host._registry.issue_code(NOW), "phone", NOW).key
        self.assertEqual(200, run.rows(phone, TAIL)[0])  # control: this key is served from the tailnet
        for peer in (TAIL, net_server.LOOPBACK):  # over loopback it is still not this PC's window
            self.assertUnchanged(run, "local_only", "sonnet", "low", key=phone, peer=peer)

    def test_neg_a_host_without_a_catalog_saves_nothing(self):
        run = self.boot(self.root, self.saved, self.ticks)
        self.assertEqual((port.Refusal("not_available"), None), self.pick(run, "opus", "max"))
        self.assertFalse(self.file.exists())

    def test_the_local_device_saves_the_pick(self):
        run = self.booted()
        ask = {"name": "brain_choice", "family": "sonnet", "effort": ""}
        self.assertEqual("brain_choice", run.host._service.send(ask, device=port.LOCAL_DEVICE).name)
        self.assertEqual(("sonnet", None), brain_choice.load(self.root))

    def test_saved_choice_used_after_restart(self):
        self.assertEqual("stopped", self.booted().host.stop(5.0))
        made, make = [], service_host.make_brain

        def spy(root, settings, attachments=None, pick=None):
            made.append(pick)
            return make(root, settings, attachments, pick)
        with mock.patch.object(service_host, "make_brain", spy):
            run = self.boot(self.root, self.saved, self.ticks, catalog=self.catalog, brain=None)
        self.assertEqual([("opus", "max")], [pick.begin() for pick in made])
        self.assertEqual((None, None), self.pick(run, "haiku", ""))
        self.assertEqual([("haiku", None)], [pick.begin() for pick in made])  # the running host's next turn too


class DocumentsSetupTests(unittest.TestCase):
    """TGDOCWIRE1 on service_host.build: a file the reply names goes to the phone once, whichever of the PC's window,
    a paired phone or Nitro asked. It shows nothing in a window, so it is no ROWS row."""

    boot = LocalWindowPinTests.boot

    def setUp(self):
        self.root, self.saved, self.ticks = make_root(self), {}, itertools.count(1000, 10)
        self.out = self.root / "out"
        self.out.mkdir()
        self.records, self.sent, self.texts, self.lock = {}, [], [], threading.Lock()

    def telegram(self, uploaded=lambda: telegram_client.Ok({})):
        """The pieces the real phone step uses: a client that records, and one attempt record per key."""
        def append(key, line):
            with self.lock:
                if key in self.records:
                    return "exists"
                self.records[key] = dict(line)
                return "ok"

        def upload(method, chat, path, name):
            self.sent.append((method, chat, Path(path).read_bytes(), name))
            return uploaded()

        def call(method, body):
            self.texts.append((method, body.get("text")))
            return telegram_client.Ok({})
        return {"client": NS(call=call, upload=upload), "chat_id": 12345, "redact": talk_redact.redact,
                "tg_inbox": NS(take=lambda _n: [], ack=lambda _h: True),
                "delivery_log": NS(append=append, read=lambda *_a: [dict(r) for r in list(self.records.values())])}

    def booted(self, tg):
        class Writer(EchoBrain):
            def ask(me, text, *_a, **_k):
                name = str(text).strip() + ".md"
                (self.out / name).write_text("rapor " + name, encoding="utf-8")
                return brain_port.Reply("yazdim " + str(text), False, brain_port.Counters(0, 0.0, 0, 0),
                                        outputs=(name,))
        return self.boot(self.root, self.saved, self.ticks, brain=Writer, telegram=lambda *_a: tg,
                         phone_interval=0.01, out_root=lambda *_a: str(self.out))

    def ask_from(self, run, setup, text):
        if setup == "local device":
            run.host._service.send({"name": "send_text", "text": text}, port.LOCAL_DEVICE)
            return
        key, peer = self.saved["key"], net_server.LOOPBACK
        if setup != "window":
            key = run.host._registry.pair(run.host._registry.issue_code(NOW), setup, NOW).key
            peer = TAIL
        status, _ = run.ask(req("POST", "/command", wire.encode_command(Command("send_text", text=text)), key), peer)
        self.assertEqual(200, status)

    def settled(self, run, count):
        """Every file went out, and the phone step went round again after that without sending one twice."""
        self.assertTrue(until(lambda: len(self.sent) >= count))
        steps = run.host._counts["phone_steps"]
        self.assertTrue(until(lambda: run.host._counts["phone_steps"] >= steps + 3))

    def test_a_written_file_goes_to_the_phone_once(self):
        run = self.booted(self.telegram())
        setups = ("local device", "window", "nitro", "phone")
        for n, setup in enumerate(setups):
            with self.subTest(setup=setup):
                self.ask_from(run, setup, f"dosya{n}")
                self.settled(run, n + 1)
                self.assertEqual(("sendDocument", 12345, f"rapor dosya{n}.md".encode(), f"dosya{n}.md"), self.sent[-1])
        self.assertEqual(len(setups), len(self.sent))
        self.assertEqual("stopped", run.host.stop(5.0))
        again = self.booted(self.telegram())  # the delivery records stay: a restart sends no file again
        self.settled(again, len(setups))
        self.assertEqual(len(setups), len(self.sent))

    def test_race_the_window_and_the_phone_ask_at_once(self):
        run, gate = self.booted(self.telegram()), threading.Barrier(2)

        def ask(setup, text):
            gate.wait(60)
            self.ask_from(run, setup, text)
        threads = [threading.Thread(target=ask, args=pair) for pair in (("window", "bir"), ("phone", "iki"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.settled(run, 2)
        self.assertEqual(["bir.md", "iki.md"], sorted(got[3] for got in self.sent))

    def test_neg_an_upload_that_raises_is_not_tried_again(self):
        def boom():
            raise RuntimeError("nobody knows whether it arrived")
        run = self.booted(self.telegram(boom))
        self.ask_from(run, "window", "bir")
        self.settled(run, 1)
        self.assertEqual(1, len(self.sent))

    def test_neg_a_file_with_a_key_stays_on_the_pc(self):
        run = self.booted(self.telegram())
        with mock.patch.object(talk_tg_wire.Documents, "send", autospec=True, side_effect=talk_tg_wire.Documents.send) \
                as send, mock.patch.object(Path, "write_text", lambda me, *_a, **_k: me.write_bytes(
                    b"anahtar sk-ant-api03-" + b"A" * 40)):
            self.ask_from(run, "phone", "bir")
            self.assertTrue(until(lambda: send.call_count >= 1))
        steps = run.host._counts["phone_steps"]
        self.assertTrue(until(lambda: run.host._counts["phone_steps"] >= steps + 3))
        self.assertEqual([], self.sent)
        self.assertIn("Dosya: bir[.]md", "".join(str(text) for _, text in self.texts))


class HoloCardSetupTests(unittest.TestCase):
    """E2WIRE1: the card of an answer's file on the service the host builds: this PC opens it, no other device does."""

    boot = LocalWindowPinTests.boot

    def setUp(self):
        self.root, self.saved, self.ticks = make_root(self), {}, itertools.count(1000, 10)
        self.out = Path(self.root) / "cards"
        self.out.mkdir()

    def booted(self):
        out = self.out

        class Writer(EchoBrain):
            def ask(me, text, *_a, **_k):
                (out / "rapor.md").write_text("# Rapor", encoding="utf-8")
                return brain_port.Reply("yazdim", False, brain_port.Counters(0, 0.0, 0, 0), outputs=("rapor.md",))

        def opener(current, kind, name):
            return holo_view.open_view(current, kind, name, str(out))
        run = self.boot(self.root, self.saved, self.ticks, brain=Writer, output_folder=os.path.realpath(out),
                        service=lambda *a, **k: LocalService(*a, holo_open=opener, **k))
        svc = run.host._service
        svc.send({"name": "send_text", "text": "yaz"}, port.LOCAL_DEVICE)
        self.assertTrue(until(lambda: any(r.text == "yazdim" for r in svc.view(port.LOCAL_DEVICE).rows)))
        entry = next(r for r in svc.view(port.LOCAL_DEVICE).rows if r.text == "yazdim").entry_id
        return run, {"name": "view_open", "entry_id": entry, "index": 0}

    def post(self, run, ask, key, peer=net_server.LOOPBACK):
        command = Command(ask["name"], **{k: v for k, v in ask.items() if k != "name"})
        status, body = run.ask(req("POST", "/command", wire.encode_command(command), key), peer)
        return status, wire.decode_command_response(body)[0]

    def shown(self, run, key, peer=net_server.LOOPBACK):
        status, body = run.ask(req("GET", "/view?since=0", key=key), peer)
        self.assertEqual(200, status)
        return wire.decode_view(body)[2].holo

    def test_this_pc_opens_and_closes_the_card_directly_and_over_the_gate(self):
        run, ask = self.booted()
        card = {"kind": "text", "title": "rapor.md", "text": "# Rapor"}
        svc = run.host._service
        self.assertIs(Command, type(svc.send(ask, port.LOCAL_DEVICE)))
        self.assertEqual(card, svc.view(port.LOCAL_DEVICE).holo)
        svc.send({"name": "view_close"}, port.LOCAL_DEVICE)
        self.assertIsNone(svc.view(port.LOCAL_DEVICE).holo)
        self.assertEqual((200, None), self.post(run, ask, self.saved["key"]))
        self.assertEqual(card, self.shown(run, self.saved["key"]))
        self.assertEqual((200, None), self.post(run, {"name": "view_close"}, self.saved["key"]))
        self.assertIsNone(self.shown(run, self.saved["key"]))

    def test_neg_a_hard_linked_file_is_no_card_directly_and_over_the_gate(self):
        run, ask = self.booted()
        os.link(self.out / "rapor.md", Path(self.root) / "other.md")
        svc = run.host._service
        self.assertEqual(port.Refusal("not_available"), svc.send(ask, port.LOCAL_DEVICE))
        self.assertEqual((200, port.Refusal("not_available")), self.post(run, ask, self.saved["key"]))
        self.assertIsNone(svc.view(port.LOCAL_DEVICE).holo)

    def test_neg_a_remote_device_neither_opens_nor_closes_nor_sees_the_card(self):
        run, ask = self.booted()
        registry = run.host._registry
        key = registry.pair(registry.issue_code(NOW), "phone", NOW).key
        svc = run.host._service
        self.assertEqual((200, port.Refusal("local_only")), self.post(run, ask, key, TAIL))
        self.assertIsNone(svc.view(port.LOCAL_DEVICE).holo)
        svc.send(ask, port.LOCAL_DEVICE)
        self.assertEqual((200, port.Refusal("local_only")), self.post(run, {"name": "view_close"}, key, TAIL))
        self.assertIsNone(self.shown(run, key, TAIL))
        self.assertEqual("rapor.md", svc.view(port.LOCAL_DEVICE).holo["title"])



class OwnWindowSetupTests(unittest.TestCase):
    """OWNWIN1 on service_host.build: "Başlat" for this PC's own window (its paired key over loopback) and
    port.LOCAL_DEVICE; a paired phone or Nitro is told no. It is a flag of the view, so it is no ROWS row."""

    boot = LocalWindowPinTests.boot

    def said(self, run, key, peer=net_server.LOOPBACK, extra="X-Face-Starts: 1\r\n", at=0):
        status, body = run.ask(req("GET", "/view?since=0", key=key, extra=extra), peer, at)
        return wire.decode_view(body)[2].can_start if status == 200 else status

    def test_only_this_pc_is_told_that_it_may_start(self):
        saved = {}
        run = self.boot(make_root(self), saved, itertools.count(1000, 10))
        own, nitro = saved["key"], run.host._registry.pair(run.host._registry.issue_code(NOW), "Nitro", NOW)
        service = run.host._service
        for can in (True, False):  # the host of this test has no start object: the flag is set where the host sets it
            for layer in (service, getattr(service, "_inner", service)):
                layer.can_start = can
            with self.subTest(can=can):
                self.assertIs(service.view(port.LOCAL_DEVICE).can_start, can)
                self.assertIs(self.said(run, own), can)
                self.assertIs(self.said(run, own, extra=""), False)  # a window of before OWNWIN1 gets the view it knows
                self.assertEqual([self.said(run, nitro.key, peer) for peer in (TAIL, net_server.LOOPBACK)], [False, False])
                self.assertEqual(self.said(run, own, TAIL), 401)

    def test_neg_the_remote_listener_refuses_the_own_key(self):
        """OWNWIN1FIX: the same rows at the listener of net.remote_bind; the loopback one works on beside it."""
        saved = {}
        run = self.boot(make_root(self), saved, itertools.count(1000, 10), remote_bind="100.64.0.1")
        own, nitro = saved["key"], run.host._registry.pair(run.host._registry.issue_code(NOW), "Nitro", NOW)
        service = run.host._service
        for layer in (service, getattr(service, "_inner", service)):
            layer.can_start = True
        self.assertIs(self.said(run, nitro.key, TAIL, at=1), False)
        self.assertEqual(self.said(run, own, TAIL, at=1), 401)
        for command in (Command("send_text", text="evet"), Command("work_go", job_id="item-x")):
            with self.subTest(name=command.name):
                raw = req("POST", "/command", wire.encode_command(command), own)
                self.assertEqual(run.ask(raw, TAIL, 1)[0], 401)
        self.assertEqual(service.view(port.LOCAL_DEVICE).rows, ())
        self.assertIs(self.said(run, own), True)


if __name__ == "__main__":
    unittest.main()
