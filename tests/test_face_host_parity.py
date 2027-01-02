"""HOSTPARITY1: the service service_host.build builds carries every window-facing component.

ROWS is the one list: a new window-facing component adds a row here. Each row says how the component is
reached, what "present" means in the view and what "absent (reason)" looks like. parity() checks every row
in the remote view (through the net server) and in the local window's view (port.LOCAL_DEVICE): each row
is present, or absent with the reason the table gives, never silently empty.
"""
from __future__ import annotations

import _winapi
import io
import itertools
import json
import os
import tempfile
import threading
import unittest
from unittest import mock
from collections import namedtuple
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS

os.environ["QT_QPA_PLATFORM"] = "offscreen"  # before PySide6: BRAINPICK4 builds the real FaceView
from PySide6.QtGui import QGuiApplication

from jarvis import brain_choice, brain_port, brain_runtime, day_summary, talk_redact, talk_tg_wire, telegram_client
from jarvis.face import keystore, local_service, md_blocks, net_client, net_server, port, service_config, service_host, wire
from jarvis.face.port import Command
from jarvis.face.local_service import _PHONE_OFF_AGAIN
from jarvis.face.view import FaceView, chip_dict
from tests.test_brain_menu import ROWS as MENU_ROWS, catalog_file
from tests.test_brain_runtime import FIXED_NOW, init_line, said_line
from tests.test_face_host_feed import FIRST_TOPICS, NOW, lane_ids, make_root
from tests.test_face_local_service import until
from tests.test_face_net_server import TAIL, FakeConn, live_run, req
from tests.test_face_service_host import Brain, IntakeLaunch, WorkLaunch, put_brief, room, start_parts
from tests.test_face_ui_gc import own_views
from tests.test_face_view import settle
from tests.test_remaining_add import INBOX, SHOWN, seed
from tests.test_talk_tg_out import CHART, PNG

APP = QGuiApplication.instance() or QGuiApplication([])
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


def act_warm(run, side):
    _command(run, side, Command("send_text", text="sıcak tut"))
    want = {"remote": 1, "local": 2}[side]
    until(lambda: probe_warm(run, side, run.local_view()) >= want)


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


def probe_warm(_run, _side, view):  # the answers, not view.warm: the table's clock leaps 10 s per read
    return sum(r.text.startswith("Sıcak mod açık; ") for r in view.rows)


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


def probe_work_cut(_run, _side, view):
    jobs = getattr(view, "jobs", None)
    return type(jobs) is dict and any(job.get("go", "").endswith("Devam etsin mi?") for job in jobs.get("queued", ()))


def probe_work_stuck(_run, _side, view):
    return "Bu iş takıldığı adımda bekliyor" in repr([row.text for row in view.rows])


def probe_phone_ready(_run, _side, view):
    return view.phone_ready is True


def probe_alert(_run, _side, view):
    return view.alert is not None


def probe_phone_pictures(run, _side, _view):
    return run.host._pictures is not None


def probe_work_page(_run, _side, view):
    return any(chip.name.startswith("teslim-") for row in view.rows for chip in row.chips)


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
    Row("warm", "local_service.WarmState over parts['clock'] behind the voice commands (E1WIRE2)",
        "each side's \"sıcak tut\" is answered with the open line, in both windows", None, act_warm,
        lambda run, side, view: probe_warm(run, side, view) == 2),
    Row("attachments", "file_blobs.FileBlobs + talk_attach_index.AttachIndex behind attach_blob (ATTINTAKE1S)",
        "an attached file is a draft chip with its attachment id", None, act_attach, probe_attach),
    Row("job_detail", "parts['work'] -> job_sources.WorkRuns.detail, polled by the service (AC3WIRE1)",
        "a live run's step row with its redacted preview", None, act_job_detail, probe_job_detail),
    Row("work_starts", "parts['starts'] over parts['cards'] -> WorkStarts: Başlat -> intake child -> plan card (AC2WIRE1)",
        "the one open plan card is a row of the view", None, act_start, probe_start),
    Row("work_go", "parts['starts'] -> WorkStarts.offers -> the queued row's question (VXMARK1); shown live, with the remote "
        "window's refusal, in test_live_mark", "an approved small plan's row carries its question",
        "this config names no live folders: no row offers a real run", None, probe_work_go),
    Row("work_cut", "parts['starts'] -> WorkStarts.offers -> the cut row's question (VZPACK1); shown live, with the refusal of "
        "the other windows, in test_live_resume, and over loopback in test_own_window", "a run that a restart cut offers Devam et",
        "this config names no live folders: no run was ever cut", None, probe_work_cut),
    Row("work_stuck", "parts['cards'] + parts['starts'] -> WorkStarts.answer -> the question of a stuck step (VZPACK1); shown "
        "live in test_live_resume, and over loopback in test_own_window", "a run at a stuck step asks him",
        "this config names no live folders: no run stands at a stuck step", None, probe_work_stuck),
    Row("card_line", "parts['starts'] -> the service's own log line before the card (AC2WIRE2)",
        "each open card has one card-line row of its own above it", None, None, probe_card_line),
    Row("output_file", "parts['output_folder'] + brain.outputs_for -> output_get -> the asking device's outbox (CHATFILEWIRE1)",
        "a reply's written file comes back on the asking window's own door", None, act_output, probe_output),
    Row("phone_ready", "PHONESENDSVC1: not on main, nothing sets phone_ready",
        "phone_ready is True", "not wired", None, probe_phone_ready),
    Row("alert", "parts['attention_mode'] -> _Attention -> AttnService (E3SERVICE1); shown live in test_e3_service, "
        "closed from both windows in test_e3_view.LadderTests",
        "view.alert is the open alert", "mode shadow shows nothing", None, probe_alert),
    Row("phone_pictures", "talk_tg_wire.Pictures over the Telegram side -> talk_tg_out.step (TGPHOTOWIRE1)",
        "the host holds the port; PhonePicturesTests: an answer to either side goes out as a picture",
        "telegram off in this harness", None, probe_phone_pictures),
    Row("work_page", "parts['work'] on_end -> WorkStarts -> WorkRuns.delivered_page -> the done row's page -> output_get "
        "(AC7ACCEPT2)", "WorkPageTests: the done row has the page's chip and the page comes back on the asking window's own door",
        "this config names no live folders: no run delivers", None, probe_work_page),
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
    def start(self, tts=_speaking_tts, inbox=INBOX, config=None, **more):
        """The real host over a temp root; fakes for the store, listener, brain, dictation engine and tts only.

        more: further parts of a caller (E1LOCALWIRE1), put over the ones below; config: a caller's own."""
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
        parts.update({"cards": starts["cards"], "starts": starts["starts"], **more})  # the runner stays the host's own
        root = make_root(self)
        out = root / "cikti"
        out.mkdir(exist_ok=True)
        (out / OUTPUT[0]).write_bytes(OUTPUT[1])
        parts.setdefault("output_folder", os.path.realpath(out))
        seed(root / "talk" / "inbox", inbox)  # deferred proposals: read by the host's own pane feed
        host = service_host.build(root, config or service_config.ServiceConfig(port=47123), parts)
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
                          "work_cut", "work_stuck",  # CHANGED ASSERT (VZPACK1): "Devam et" and the stuck step's question
                          "card_line", "phone_ready", "topics", "alert", "output_file", "phone_pictures",
                          "work_page", "warm"}, set(names))  # CHANGED ASSERT (AC7ACCEPT4-PS): the summary page of a delivered run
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


class PhonePicturesTests(ParityCase):
    """TGPHOTOWIRE1: with the phone on, a chart answer to the remote or the local window reaches it as a picture."""

    def test_ck10_remote_and_local_charts_at_once_go_out_once_each(self):
        photos, drawn, texts = [], [], []

        def runner(argv, stdin, timeout):
            asked = stdin if type(stdin) is bytes else str(stdin).encode()
            return 0, (CHART if b"grafik" in asked else CSV_ANSWER).encode(), "s-1", False

        def upload(method, chat_id, path, name):
            photos.append((method, chat_id, Path(path).read_bytes(), name))
            return telegram_client.Ok({})

        def call(method, body, **_k):
            texts.append(body.get("text"))
            return telegram_client.Ok({"message_id": len(texts)})

        def telegram(root, _config):
            return {"client": NS(call=call, upload=upload), "tg_inbox": NS(take=lambda _n: [], ack=lambda _v: None),
                    "delivery_log": local_service.KeyedFile(root / "talk" / "sent.jsonl"), "chat_id": 7,
                    "redact": talk_redact.redact}

        def render(block):
            drawn.append(block.kind)
            return PNG
        run = self.start(
            config=service_config.ServiceConfig(port=47123, telegram_enabled=True), telegram=telegram,
            phone_interval=0.01, picture_render=render, out_root=lambda *_a: None,
            brain=lambda: brain_port.BrainPort(runner, lambda *_a: ("brain",), object(), {}, lambda: 0.0, 30.0, 1000))
        for side in SIDES:
            self.assertTrue(probe_phone_pictures(run, side, None))
        gate, got = threading.Barrier(2), {}

        def ask(side):
            gate.wait(20)
            got[side] = _command(run, side, Command("send_text", text="grafik " + side))
        workers = [threading.Thread(target=ask, args=(side,)) for side in SIDES]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(30)
        self.assertEqual(set(got), set(SIDES))
        self.assertTrue(until(lambda: len(photos) >= 2))
        self.assertEqual(run.host.stop(20.0), "stopped")
        self.assertEqual(photos, [("sendPhoto", 7, PNG, "resim.png")] * 2)
        self.assertEqual(drawn, ["chart"] * 2)
        self.assertEqual(list((run.root / "data" / "talk_attachments" / "tgphoto").iterdir()), [])


class WorkPageTests(ParityCase):
    """AC7ACCEPT4 point 7: on a host with live folders a delivered run's summary page is in both windows and opens from both."""

    RUN, NAME, PAGE = "item-" + "a" * 16, "tarif-teslim-item-" + "a" * 16, "Teslim özeti: her şey yerinde."

    def live(self):
        """A host whose config names the three folders of a real run, and a delivery of RUN that waits in one of them."""
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        temp = Path(os.path.realpath(temp.name))
        names = ("live_stage_root", "live_work_root", "live_delivery_root")
        for name in (*names, "home"):
            (temp / name).mkdir()
        (temp / names[2] / self.NAME).mkdir()
        (temp / names[2] / self.NAME / "OZET.txt").write_text(self.PAGE, encoding="utf-8")
        # the real home holds TEMP, and a stage folder under the home is refused
        home = mock.patch.object(service_host.Path, "home", return_value=temp / "home")
        home.start()
        self.addCleanup(home.stop)
        return self.start(
            config=service_config.ServiceConfig(port=47123, **{name: str(temp / name) for name in names}),
            live_programs=lambda: None,  # with live folders the host hands its start object more than start_parts takes
            starts=lambda *args, **kw: service_host._work_starts(*args, spawn=IntakeLaunch(), sense=room, every=0.01, **kw))

    def ended(self, run, text, **got):
        """The runner tells the end of RUN the way it does after each child -> the row it brings into this PC's window."""
        run.host._work._ended(self.RUN, {"end": "done", "runs": [], **got})
        self.assertTrue(until(lambda: any(text in row.text for row in run.local_view().rows)))
        return next(row for row in run.local_view().rows if text in row.text)

    def fetched(self, run, side, job):
        if side == "remote":
            return run.ask(req("GET", f"/blob/out/output/{job}/0", key=run.key))
        return run.service.fetch("output", job, 0)

    def test_the_page_is_in_both_windows_and_opens_from_both(self):
        run = self.live()
        row = self.ended(run, "teslim edildi", delivery=self.NAME)
        views, jobs = {"remote": run.remote_view(), "local": run.local_view()}, {"remote": "a1" * 16, "local": "b2" * 16}
        for side in SIDES:
            with self.subTest(side):
                self.assertIs(probe_work_page(run, side, views[side]), True)
                seen = next(r for r in views[side].rows if r.entry_id == row.entry_id)
                self.assertEqual([chip.name for chip in seen.chips], [f"teslim-{self.RUN}.md"])
                _command(run, side, Command("output_get", entry_id=row.entry_id, index=0, job=jobs[side]))
                self.assertEqual(self.fetched(run, side, jobs[side]), (200, self.PAGE.encode()))
        for side, other in (("remote", "local"), ("local", "remote")):  # each on its own door only
            with self.subTest(side, job=other):
                self.assertNotEqual(self.fetched(run, side, jobs[other])[0], 200)

    def test_neg_an_end_without_a_delivery_has_no_page_in_either_window(self):
        run = self.live()
        self.assertEqual(self.ended(run, "teslim özeti yok").chips, ())
        for side, view in (("remote", run.remote_view()), ("local", run.local_view())):
            with self.subTest(side):
                self.assertIs(probe_work_page(run, side, view), False)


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
    port.LOCAL_DEVICE save the pick, and since HOSTPACK2 a paired remote window does too. BRAINPICK4: brain_pick() is no part of the view, so its row is
    test_brain_pick_reaches_each_side and not one of ROWS."""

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

    def paired(self, run, name="Nitro"):
        return run.host._registry.pair(run.host._registry.issue_code(NOW), name, NOW).key

    def test_a_paired_remote_window_chooses_the_model(self):
        """HOSTPACK2 (Salih 30 Ara 13:36), was test_neg_remote_device_cannot_change_brain: stored as this PC's pick is."""
        run = self.booted()
        nitro = self.paired(run)
        self.assertEqual(200, run.rows(nitro, TAIL)[0])  # control: this key is served from the tailnet
        for peer, effort in ((TAIL, "low"), (net_server.LOOPBACK, "high")):
            self.assertEqual((None, None), self.pick(run, "sonnet", effort, key=nitro, peer=peer))
            self.assertEqual(("sonnet", effort), brain_choice.load(self.root))
            there = self.file.read_bytes()
            self.assertEqual((None, None), self.pick(run, "sonnet", effort))
            self.assertEqual(there, self.file.read_bytes())  # the same bytes as this PC's window writes
            self.assertUnchanged(run, "unknown_model", "gpt", "max", key=nitro, peer=peer)
            self.assertUnchanged(run, "bad_effort", "sonnet", "max", key=nitro, peer=peer)

    def test_neg_an_unpaired_or_revoked_device_chooses_nothing(self):
        run = self.booted()
        nitro, registry = self.paired(run), run.host._registry
        self.assertEqual((None, None), self.pick(run, "sonnet", "low", key=nitro, peer=TAIL))  # control: paired
        self.assertTrue(registry.revoke(next(d.id for d in registry.list() if d.name == "Nitro")))
        before = self.file.read_bytes()
        raw = wire.encode_command(Command("brain_choice", family="opus", effort="max"))
        for who, key in (("no key", None), ("never paired", "x" * 43), ("revoked", nitro)):
            for peer in (TAIL, net_server.LOOPBACK):
                with self.subTest(who, peer=peer):
                    self.assertEqual(401, run.ask(req("POST", "/command", raw, key), peer)[0])
                    self.assertEqual(before, self.file.read_bytes())

    def test_race_both_windows_choose_at_once(self):
        """CK10: this PC and the Nitro save at the same moment: both are told yes, one whole pick stays."""
        run = self.booted()
        nitro, gate, got = self.paired(run), threading.Barrier(2, timeout=30), {}

        def choose(side, family, effort, **kw):
            gate.wait()
            got[side] = self.pick(run, family, effort, **kw)
        for _ in range(10):
            got.clear()
            threads = [threading.Thread(target=choose, args=("here", "opus", "high")),
                       threading.Thread(target=choose, args=("there", "sonnet", "low"),
                                        kwargs={"key": nitro, "peer": TAIL})]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            self.assertEqual({"here": (None, None), "there": (None, None)}, got)
            self.assertIn(brain_choice.load(self.root), (("opus", "high"), ("sonnet", "low")))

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

        def spy(root, settings, attachments=None, pick=None, *warm):
            made.append(pick)
            return make(root, settings, attachments, pick, *warm)
        with mock.patch.object(service_host, "make_brain", spy):
            run = self.boot(self.root, self.saved, self.ticks, catalog=self.catalog, brain=None)
        self.assertEqual([("opus", "max")], [pick.begin() for pick in made])
        self.assertEqual((None, None), self.pick(run, "haiku", ""))
        self.assertEqual([("haiku", None)], [pick.begin() for pick in made])  # the running host's next turn too

    def read(self, run, key=None, peer=net_server.LOOPBACK, header="X-Face-Brain: 1\r\n", query="?since=0"):
        """(status, body bytes) of one GET /view that asks for the pick, not for the view."""
        return run.ask(req("GET", "/view" + query, key=key, extra=header), peer)

    def test_brain_pick_reaches_each_side(self):
        run = self.booted()
        phone = run.host._registry.pair(run.host._registry.issue_code(NOW), "phone", NOW).key
        local = run.host._service.brain_pick()
        self.assertEqual(("opus", "max"), (local["family"], local["effort"]))
        self.assertIn("max", local["menu"]["opus"])
        for side, key, peer in (("window", self.saved["key"], net_server.LOOPBACK), ("second PC", phone, TAIL)):
            with self.subTest(side=side):
                status, body = self.read(run, key, peer)
                self.assertEqual(200, status)
                got = wire.decode_brain(body)
                self.assertEqual({**local, "menu": {k: list(v) for k, v in local["menu"].items()}},
                                 {**got, "menu": {k: list(v) for k, v in got["menu"].items()}})

    def test_neg_the_pick_needs_a_key_and_the_exact_header(self):
        run = self.booted()
        key = self.saved["key"]
        for bad, peer in ((None, net_server.LOOPBACK), ("x" * 43, net_server.LOOPBACK), (key, TAIL)):
            status, body = self.read(run, bad, peer)
            self.assertEqual(401, status)
            self.assertNotIn(b"opus", body)
        for header in ("", "X-Face-Brain: 0\r\n", "X-Face-Brain: true\r\n"):  # still the plain view
            status, body = self.read(run, key, header=header, query="?since=0")
            self.assertEqual(200, status)
            wire.decode_view(body)
        status, _ = run.ask(req("POST", "/view", b"{}", key, extra="X-Face-Brain: 1\r\n"))
        self.assertNotEqual(200, status)

    def test_neg_a_bad_view_query_is_malformed_with_the_header_too(self):
        """BRAINPICK4FIX F4: the header changes what is answered, not which query is a good one."""
        run = self.booted()
        key = self.saved["key"]
        phone = run.host._registry.pair(run.host._registry.issue_code(NOW), "phone", NOW).key
        for query in ("", "?", "?since=garbage", "?since=-1", "?since=", "?since=0&x=1", "?since=0&since=0"):
            for header in ("", "X-Face-Brain: 1\r\n"):
                for who, peer in ((key, net_server.LOOPBACK), (phone, TAIL)):
                    with self.subTest(query=query, header=header, peer=peer):
                        status, body = self.read(run, who, peer, header, query)
                        self.assertEqual(wire.STATUS_MALFORMED, status)
                        self.assertNotIn(b"opus", body)
            self.assertEqual(401, self.read(run, None, query=query)[0])  # the key is still asked for first

    def test_neg_no_pick_is_a_404(self):
        run = self.boot(self.root, self.saved, self.ticks)  # no catalog: no source
        self.assertIsNone(run.host._service.brain_pick())
        self.assertEqual(404, self.read(run, self.saved["key"])[0])
        run.host._service.brain_pick = mock.Mock(side_effect=RuntimeError("C:\\secret"))
        status, body = self.read(run, self.saved["key"])
        self.assertEqual((404, False), (status, b"secret" in body))

    def test_neg_no_path_reaches_the_window(self):
        """Neither side ever gets a path or a text of the two files, whatever they hold."""
        run = self.booted()
        good = self.file.read_bytes()
        hostile = [good, b"{\xff C:\\Users\\GIZLI", b"", json.dumps("C:/GIZLI/x").encode(),
                   good.replace(b"opus", b"C:/GIZLI/opus"), good.replace(b"max", b"C:/GIZLI/max")]
        rows = [{"id": "GIZLI C:/x", "efforts": ["C:/GIZLI"]}, *MENU_ROWS]
        for catalog in (MENU_ROWS, rows, None):
            for text in hostile:
                with self.subTest(catalog=catalog is not None and len(catalog), text=text[:24]):
                    self.file.write_bytes(text)
                    if catalog is None:
                        self.catalog.write_bytes(b"{GIZLI C:/x")
                    else:
                        catalog_file(self.catalog, catalog)
                    status, body = self.read(run, self.saved["key"])
                    seen = repr(run.host._service.brain_pick()) + body.decode("utf-8")
                    for word in ("GIZLI", ":/", "\\", str(self.root), self.catalog.name, self.file.name):
                        self.assertNotIn(word, seen)
                    self.assertEqual(200, status)


class HostOpener:
    """The opener of a real RemoteService, over the in-process server of a booted host: no socket."""

    def __init__(self, run, peer=net_server.LOOPBACK):
        self.run, self.peer, self.brain_reads, self.posts = run, peer, 0, []
        self.polls, self.readers = set(), []  # the threads that waited for a view; the thread of each brain read

    def open(self, request, timeout=None):
        body = request.data or b""
        lines = ["%s %s HTTP/1.1" % (request.get_method(), request.selector), "Host: x"]
        lines += ["%s: %s" % pair for pair in request.header_items()]
        if request.data is not None:
            lines.append("Content-Length: %d" % len(body))
            self.posts.append(body)
        brain = request.has_header(wire.VIEW_BRAIN_HEADER.capitalize())
        self.brain_reads += brain
        if brain:
            self.readers.append(threading.get_ident())
        elif request.selector.startswith("/view"):
            self.polls.add(threading.get_ident())
        return answer(*self.run.ask(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body, self.peer))


class answer(io.BytesIO):
    """One HTTP answer as net_client reads it."""

    def __init__(self, status, body):
        super().__init__(body)
        self.status, self.length = status, str(len(body))

    def getheader(self, name):
        return self.length if name == "Content-Length" else None


class FakeCli:
    """subprocess.Popen of brain_runtime: notes each argv, answers one result line; never a process."""

    def __init__(self):
        self.argvs = []

    def __call__(self, argv, **_kw):
        self.argvs.append(list(argv))
        line = json.dumps({"type": "result", "is_error": False, "result": "cevap", "session_id": "sess-1"})
        proc = mock.MagicMock(pid=4242, returncode=0)
        proc.__enter__.return_value = proc
        proc.__exit__.return_value = False
        proc.poll.return_value = proc.wait.return_value = 0
        proc.communicate.return_value = (line.encode(), b"")
        return proc


class BrainChoiceEndToEndTests(unittest.TestCase):
    """BRAINPICK4: menu -> RemoteService -> server -> host -> _Pick -> make_brain -> the argv of the CLI."""

    boot = LocalWindowPinTests.boot

    def setUp(self):
        own_views(self)
        self.root, self.saved, self.ticks = make_root(self), {}, itertools.count(1000, 10)
        self.catalog = catalog_file(self.root / "catalog.json", MENU_ROWS)
        self.cli, make = FakeCli(), service_host.make_brain

        def live(root, settings, attachments=None, pick=None, warm=None, wrote=None):  # the boot's settings have the brain off
            return make(root, replace(settings, brain_live=True), attachments, pick, warm, wrote)
        names = {"SYSTEMROOT": "C:\\Windows", "CLAUDE_CODE_OAUTH_TOKEN": "tok-SENTINEL"}
        for patch in (mock.patch.object(service_host, "make_brain", live),
                      mock.patch.object(brain_runtime.shutil, "which", return_value=str(self.root / "bin" / "claude.exe")),
                      mock.patch.object(brain_runtime.subprocess, "Popen", self.cli),
                      mock.patch.object(brain_runtime, "_resume", return_value=True),
                      mock.patch.object(brain_runtime, "_now", return_value=FIXED_NOW),
                      mock.patch.dict(os.environ, names)):
            patch.start()
            self.addCleanup(patch.stop)

    def window(self):
        """The host as production builds it (its own make_brain) and this PC's own window on it."""
        run = self.boot(self.root, self.saved, self.ticks, catalog=self.catalog, brain=None)
        opener = HostOpener(run)
        remote = net_client.RemoteService("127.0.0.1", 8765, self.saved["key"], opener=opener, jitter=lambda _d: 0)
        self.addCleanup(remote.close)
        face = FaceView(remote, lambda: 0.0)
        face.setConnection("local", "127.0.0.1")
        self.assertTrue(until(lambda: face.refresh() or bool(settle(face).brain)))
        return run, face, opener

    def second(self, run):
        """The second PC's window on the same host: its own paired key, over the tailnet."""
        key = run.host._registry.pair(run.host._registry.issue_code(NOW), "Nitro", NOW).key
        opener = HostOpener(run, TAIL)
        remote = net_client.RemoteService("100.64.0.7", 8765, key, opener=opener, jitter=lambda _d: 0)
        self.addCleanup(remote.close)
        face = FaceView(remote, lambda: 0.0)
        face.setConnection("remote", "100.64.0.7")
        self.assertTrue(until(lambda: face.refresh() or bool(settle(face).brain)))
        return face, opener

    def test_the_second_pc_draws_the_same_chip_and_menu(self):
        """BRAINPICK4FIX F1: the real host, one window per PC: one family and effort. HOSTPACK2 (Salih 30 Ara 13:36):
        the same menu too, and a choice there is stored."""
        run, here, _ = self.window()
        there, opener = self.second(run)
        self.assertIsNone(here.chooseBrain("opus", "high"))
        settle(here)
        there.setConnection("remote", "100.64.0.7")
        there.refresh()
        settle(there)
        self.assertEqual(("opus", "high"), (here.brain["family"], here.brain["effort"]))
        self.assertEqual(here.brain, there.brain)  # CHANGED ASSERT (HOSTPACK2, Salih 30 Ara 13:36)
        self.assertNotEqual([], here.brain["menu"])
        before, opener.posts = self.file_bytes(), []
        there.openBrain()
        settle(there)
        self.assertEqual(([], before), (opener.posts, self.file_bytes()))  # an open menu sends and stores nothing
        self.assertIsNone(there.chooseBrain("sonnet", "low"))
        settle(there)
        self.assertEqual(1, len(opener.posts))
        self.assertEqual(("sonnet", "low"), brain_choice.load(self.root))
        self.assertEqual(("sonnet", "low"), (there.brain["family"], there.brain["effort"]))

    def test_both_windows_show_the_choice_of_the_other(self):
        """HOSTPACK2: Predator and Nitro on one host; the other window's menu shows what was chosen here."""
        run, here, _ = self.window()
        there, _ = self.second(run)
        for chooser, other, family, effort in ((here, there, "opus", "high"), (there, here, "sonnet", "low"),
                                               (here, there, "haiku", "")):
            with self.subTest(family):
                self.assertIsNone(chooser.chooseBrain(family, effort))
                settle(chooser)
                other.openBrain()
                settle(other)
                self.assertEqual((family, effort), (other.brain["family"], other.brain["effort"]))
                self.assertEqual(chooser.brain, other.brain)
                self.assertEqual((family, effort or None), brain_choice.load(self.root))

    def test_neg_a_read_nobody_asked_for_opens_no_connection_beside_the_poll(self):
        """HOSTPACK2RL: the server answers MAX_CONNECTIONS at once and closes the next one unanswered, a start or a
        stop too; with a brain connection per window beside its long poll three open windows lost commands."""
        run, here, mine = self.window()
        there, other = self.second(run)
        for name, face, opener in (("this PC", here, mine), ("second PC", there, other)):
            with self.subTest(window=name):
                self.assertNotEqual({}, face.brain)
                self.assertEqual(1, len(opener.polls))
                self.assertTrue(opener.readers)
                self.assertEqual(opener.polls, set(opener.readers))  # the poll's own thread, between two waits
                before = len(opener.readers)
                face.openBrain()  # a person asked: read now, not after the wait of up to VIEW_TIMEOUT
                settle(face)
                self.assertEqual(before + 1, len(opener.readers))
                self.assertNotIn(opener.readers[-1], opener.polls)

    def test_the_second_pc_shows_a_new_choice_soon_after_it_was_made(self):
        """CDX F10: nobody opens a menu there. The next answer brings a new row, and the poll reads the pick again."""
        run, here, _ = self.window()
        there, other = self.second(run)
        self.assertNotEqual("opus", there.brain["family"])
        self.assertIsNone(here.chooseBrain("opus", "high"))
        settle(here)
        self.ask(here, "naber")

        def shown():
            there.refresh()
            return (settle(there).brain["family"], there.brain["effort"]) == ("opus", "high")
        self.assertTrue(until(shown), there.brain)
        self.assertEqual(other.polls, set(other.readers))  # on the poll's own thread, no connection beside it

    def file_bytes(self):
        return brain_choice.path(self.root).read_bytes()

    def ask(self, face, text):
        """The (model, effort) pairs of every CLI start that the ask made."""
        before = len(self.cli.argvs)
        face.textEdited(text)
        self.assertIsNone(face.send())
        self.assertTrue(until(lambda: any("-p" in a or "--print" in a for a in self.cli.argvs[before:])))
        return {(a[a.index("--model") + 1], a[a.index("--effort") + 1]) for a in self.cli.argvs[before:]
                if "--model" in a}

    def test_the_choice_reaches_the_argv_end_to_end(self):
        _run, face, opener = self.window()
        self.assertEqual("fable", face.brain["family"])
        face.openBrain()
        self.assertIsNone(face.chooseBrain("opus", "high"))
        self.assertEqual(("opus", "high"), brain_choice.load(self.root))
        face.openBrain()
        settle(face)
        self.assertEqual(("opus", "high"), (face.brain["family"], face.brain["effort"]))
        reads = opener.brain_reads
        self.assertEqual({("opus", "high")}, self.ask(face, "naber"))
        self.assertEqual(reads, opener.brain_reads)  # asked for, never polled

    def test_the_choice_survives_a_restart(self):
        run, face, _ = self.window()
        self.assertIsNone(face.chooseBrain("opus", "high"))
        self.assertEqual({("opus", "high")}, self.ask(face, "naber"))
        self.assertEqual("stopped", run.host.stop(5.0))
        _run, face, _ = self.window()
        self.assertEqual(("opus", "high"), (face.brain["family"], face.brain["effort"]))
        self.assertEqual({("opus", "high")}, self.ask(face, "tekrar"))


class BrainPickWireTests(unittest.TestCase):
    """BRAINPICK4: the pick's own wire form and the guards of RemoteService.brain_pick."""

    PICK = {"family": "opus", "effort": "high", "menu": {"opus": ["low", "high"], "haiku": []}}
    KEY = "k" * 43

    def client(self, status, body, key=KEY, view=NS(sent_ids=())):
        calls = []

        def opened(request, timeout=None):
            calls.append((request.get_method(), request.selector, timeout))
            return answer(status, body)
        remote = net_client.RemoteService("127.0.0.1", 8765, key, opener=NS(open=opened))
        self.addCleanup(remote.close)
        remote._view = view
        return remote, calls

    def test_neg_wire_refuses_what_is_no_pick(self):
        good = self.PICK
        bad = {"path family": {**good, "family": "C:/x"}, "no family": {**good, "family": ""},
               "alias id": {**good, "family": "opus-next"}, "long word": {**good, "effort": "h" * 17},
               "number": {**good, "effort": 1}, "none": {**good, "effort": None},
               "menu list": {**good, "menu": ["opus"]}, "menu none": {**good, "menu": None},
               "ladder text": {**good, "menu": {"opus": "high"}}, "menu name": {**good, "menu": {"C:/x": []}},
               "menu effort": {**good, "menu": {"opus": ["a b"]}}, "empty effort": {**good, "menu": {"opus": [""]}},
               "extra": {**good, "path": "x"}, "missing": {"family": "opus", "effort": "high"},
               "huge": {**good, "menu": {"opus": ["high"] * wire.MAX_BRAIN_BYTES}}}
        self.assertEqual(good, wire.decode_brain(wire.encode_brain(good)))
        self.assertEqual("", wire.decode_brain(wire.encode_brain({**good, "effort": ""}))["effort"])
        for name, pick in bad.items():
            with self.subTest(pick=name):
                with self.assertRaises(wire.WireError):
                    wire.decode_brain(json.dumps({"wire": wire.WIRE, **pick}).encode())
                if name not in ("extra", "missing"):
                    with self.assertRaises(wire.WireError):
                        wire.encode_brain(pick)

    def test_the_client_reads_one_pick_once(self):
        remote, calls = self.client(200, wire.encode_brain(self.PICK))
        self.assertEqual(self.PICK, remote.brain_pick())
        self.assertEqual([("GET", "/view?since=0", net_client.CONNECT_TIMEOUT)], calls)

    def test_neg_the_client_gives_no_pick_for_a_bad_answer(self):
        good = wire.encode_brain(self.PICK)
        for name, status, body in (("404", 404, good), ("500", 500, good), ("garbage", 200, b"{\xff"),
                                   ("a view", 200, b"{}"), ("huge", 200, b" " * (wire.MAX_BRAIN_BYTES + 1))):
            with self.subTest(answer=name), self.assertRaises(net_client.ServiceUnavailable):
                self.client(status, body)[0].brain_pick()

    def test_neg_an_unpaired_client_asks_nothing(self):
        remote, calls = self.client(200, wire.encode_brain(self.PICK), key=None)
        with self.assertRaisesRegex(net_client.ServiceUnavailable, "unpaired"):
            remote.brain_pick()
        self.assertEqual([], calls)

    def test_neg_a_service_with_no_view_or_an_older_one_is_not_asked(self):
        for view in (None, NS(sent_ids=None)):
            remote, calls = self.client(200, wire.encode_brain(self.PICK), view=view)
            with self.subTest(view=view), self.assertRaises(net_client.ServiceUnavailable):
                remote.brain_pick()
            self.assertEqual([], calls)

    def test_neg_a_refused_key_is_told_as_every_call_tells_it(self):
        remote, _ = self.client(401, b"{}")
        with mock.patch.object(remote, "_unpair", wraps=remote._unpair) as unpair, \
                self.assertRaises(net_client.ServiceUnavailable):
            remote.brain_pick()
        unpair.assert_called_once_with(self.KEY)


class BrainAheadTests(unittest.TestCase):
    """HOSTPACK2RL: the poll reads the pick between two waits (RemoteService.brain_ahead). Driven by hand: no poll runs,
    round() is one good round of it, and `during` runs while an answer is on its way."""

    KEY, OLD, NEW = BrainPickWireTests.KEY, BrainPickWireTests.PICK, {**BrainPickWireTests.PICK, "family": "haiku",
                                                                        "effort": ""}

    def setUp(self):
        self.status, self.pick, self.during, self.calls = 200, self.OLD, None, 0
        self.remote = net_client.RemoteService("127.0.0.1", 8765, self.KEY, opener=NS(open=self.opened))
        self.addCleanup(self.remote.close)

    def opened(self, _request, timeout=None):
        self.calls += 1
        status, body, (during, self.during) = self.status, wire.encode_brain(self.pick), (self.during, None)
        if during is not None:
            during()
        if status is None:
            raise OSError("no link")
        return answer(status, body)

    def view(self, *rows, sent_ids=()):
        """The view a window holds: made by the service, encoded and decoded like every answer of the poll."""
        shown = tuple(port.Row(row, "text", port.WHO["salih"], "", f"row {row}", "") for row in rows)
        return wire.decode_view(wire.encode_view("boot-1", 1, port.ViewModel(shown, "idle", "", "yazili", "large",
                                                                             sent_ids=sent_ids)))[2]

    def plan(self, view):
        with self.remote._lock:
            self.remote._plan_pick(view)
            if view is not None:
                self.remote._view = view
            self.remote._failed = False

    def round(self, view=None):
        self.plan(view)
        self.remote._read_ahead(self.KEY)

    def ahead(self):
        """(what a window gets, the requests it cost)."""
        before = self.calls
        try:
            got = self.remote.brain_ahead()
        except net_client.ServiceUnavailable:
            got = None
        return got, self.calls - before

    def test_neg_an_automatic_read_opens_no_connection_of_its_own(self):
        self.remote.follow_brain(False)
        self.round(self.view("a"))
        self.assertEqual(1, self.calls)
        self.assertEqual((self.OLD, 0), self.ahead())

    def test_neg_a_pick_the_poll_was_refused_is_not_asked_beside_it(self):
        self.remote.follow_brain(False)
        self.status = 404
        self.round(self.view("a"))
        self.assertEqual((None, 0), self.ahead())

    def test_a_window_by_rows_reads_on_a_new_row_and_this_pcs_window_per_link(self):
        for rows, wanted in ((True, [1, 1, 2, 2, 3]), (False, [1, 1, 1, 1, 2])):
            with self.subTest(rows=rows):
                self.setUp()
                self.remote.follow_brain(rows)
                seen = []
                for view in (self.view("a"), self.view("a"), self.view("a", "b"), None):
                    self.round(view)
                    seen.append(self.calls)
                self.remote._failed = True  # the link was down: 204 brings it back too
                self.round(None)
                self.assertEqual(wanted, seen + [self.calls])

    def test_a_refused_key_that_is_accepted_again_is_a_link_up(self):
        self.remote.follow_brain(False)
        self.round(self.view("a"))
        self.remote._key = None  # 401; the poll goes on with the refused key, and this round is its first good answer
        self.plan(None)
        self.remote._key = self.KEY
        self.remote._read_ahead(self.KEY)
        self.assertEqual(2, self.calls)

    def test_neg_without_a_following_window_the_poll_reads_nothing(self):
        self.round(self.view("a"))
        self.remote.follow_brain(True)
        self.remote._view = None
        self.round(None)
        self.round(self.view("a", sent_ids=None))  # an older service has no pick
        self.assertEqual(0, self.calls)
        self.assertTrue(self.remote._pick_ready.is_set())

    def test_before_the_first_ask_a_window_asks_itself(self):
        self.remote._view = self.view("a")
        self.assertEqual((self.OLD, 1), self.ahead())

    def test_neg_with_no_view_or_no_key_nothing_waits(self):
        self.remote._pick, self.remote._pick_read = self.OLD, True  # a pick kept from before is not shown either
        with mock.patch.object(self.remote, "_pick_ready", NS(wait=lambda _s: self.fail("waited"))):
            self.assertEqual((None, 0), self.ahead())
            self.remote._view = self.view("a", sent_ids=None)
            self.assertEqual((None, 0), self.ahead())
            self.remote._view, self.remote._key = self.view("a"), None
            self.assertEqual((None, 0), self.ahead())

    def test_neg_a_window_that_begins_again_gets_no_pick_from_before(self):
        self.remote.follow_brain(False)
        self.round(self.view("a"))
        self.pick = self.NEW
        self.remote.follow_brain(False)
        self.assertEqual((self.NEW, 1), self.ahead())

    def test_race_a_window_that_begins_again_during_an_ask_reads_anew(self):
        self.remote.follow_brain(False)
        self.during = lambda: self.remote.follow_brain(False)
        self.round(self.view("a"))  # its answer was made for the window before
        self.pick = self.NEW
        self.assertEqual((self.NEW, 1), self.ahead())

    def test_race_a_pick_for_the_window_before_stays_away_when_the_next_ask_fails(self):
        self.remote.follow_brain(False)
        self.during = lambda: self.remote.follow_brain(False)
        self.round(self.view("a"))
        self.status, self.remote._failed = 404, True
        self.round(None)
        self.assertEqual((None, 0), self.ahead())

    def test_race_an_ask_begun_before_a_newer_one_does_not_replace_it(self):
        self.remote.follow_brain(False)

        def saved():
            self.pick = self.NEW
            self.assertEqual(self.NEW, self.remote.brain_pick())  # a person chose and read while the poll's answer flew
        self.during = saved
        self.round(self.view("a"))
        self.assertEqual((self.NEW, 0), self.ahead())

    def test_neg_an_answer_to_an_older_key_is_not_kept(self):
        self.remote.follow_brain(False)

        def paired():
            with self.remote._lock:
                self.remote._key = "n" * 43
        self.during = paired
        self.round(self.view("a"))
        self.assertEqual((None, 0), self.ahead())

    def test_neg_a_new_key_forgets_the_pick(self):
        self.remote.follow_brain(False)
        self.round(self.view("a"))
        self.remote.take_key("n" * 43)
        self.assertIsNone(self.remote._pick)
        self.assertFalse(self.remote._pick_read)

    def test_a_failed_read_keeps_the_last_good_pick_and_the_poll_goes_on(self):
        for status in (500, None):
            with self.subTest(status=status):
                self.setUp()
                self.remote.follow_brain(True)
                self.round(self.view("a"))
                self.status = status
                self.round(self.view("a", "b"))  # never raises into the poll
                self.assertEqual(2, self.calls)
                self.assertTrue(self.remote._pick_ready.is_set())
                self.assertEqual((self.OLD, 0), self.ahead())

    def test_neg_a_read_that_hangs_is_given_up(self):
        self.remote.follow_brain(False)
        self.plan(self.view("a"))  # due, and never read
        with mock.patch.object(net_client, "CONNECT_TIMEOUT", 0.01):
            self.assertEqual((None, 0), self.ahead())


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


class SaidCli(FakeCli):
    """FakeCli with the CLI's own events: the answer's text says which model and effort that very argv asked for."""

    IDS = {"opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"}

    def __init__(self):
        super().__init__()
        self.plans, self.lock = [], threading.Lock()  # a plan per call: {"model", "code", "gate", "began"}

    def __call__(self, argv, **kw):
        with self.lock:
            proc, n = super().__call__(argv, **kw), len(self.argvs)
            plan = self.plans.pop(0) if self.plans else {}
        asked = {name: argv[argv.index("--" + name) + 1] if "--" + name in argv else "" for name in ("model", "effort")}
        model = plan.get("model") or self.IDS[asked["model"]]
        text = f"cevap{n} {model} {asked['effort']} son"
        out = b"\n".join((init_line(model), said_line(model), json.dumps(
            {"type": "result", "is_error": False, "result": text, "session_id": "sess-1"}).encode()))

        def communicate(*_a, **_k):
            plan.get("began", threading.Event()).set()
            plan.get("gate", NS(wait=lambda _s: None)).wait(60)
            return out, b""
        proc.communicate.side_effect = communicate
        proc.returncode = plan.get("code", 0)
        return proc


class PhoneLineSetupTests(unittest.TestCase):
    """TGMODELLINE2 on service_host.build: the phone copy of an answer ends with the model and effort that wrote it,
    whichever setup asked. It shows nothing in a window (the window has its own line), so it is no ROWS row."""

    boot, ask_from = LocalWindowPinTests.boot, DocumentsSetupTests.ask_from
    OPUS, SONNET = "Opus 5.6 · yüksek", "Sonnet 5.6 · düşük"

    def setUp(self):
        with mock.patch(f"{__name__}.FakeCli", SaidCli):
            BrainChoiceEndToEndTests.setUp(self)
        self.records, self.sent, self.inbox, self.lock = {}, [], [], threading.Lock()
        self.updates = itertools.count(900)
        self.wall, self.hold = [NOW + (12 * 60 - day_summary.local_minute(NOW)) * 60], None  # local noon

    def booted(self):
        def append(key, line):
            with self.lock:
                if key in self.records:
                    return "exists"
                self.records[key] = dict(line)
                return "ok"

        def call(method, body):
            if method == "sendMessage":
                if self.hold is not None and "cevap" in body["text"]:
                    self.hold.began.set()
                    self.hold.gate.wait(60)
                self.sent.append(body["text"])
            return telegram_client.Ok({})

        def take(_n):
            with self.lock:
                got, self.inbox[:] = list(self.inbox), []
            return got
        tg = {"client": NS(call=call), "chat_id": 12345, "redact": talk_redact.redact,
              "tg_inbox": NS(take=take, ack=lambda _h: True),
              "delivery_log": NS(append=append, read=lambda *_a: [dict(r) for r in list(self.records.values())])}
        run = self.boot(self.root, self.saved, self.ticks, catalog=self.catalog, brain=None, telegram=lambda *_a: tg,
                        phone_interval=0.01, out_root=lambda *_a: None, wall=lambda: self.wall[0])
        self.choose(run, "opus", "high")
        return run

    def choose(self, run, family, effort):
        run.host._service.send({"name": "brain_choice", "family": family, "effort": effort}, device=port.LOCAL_DEVICE)
        self.assertEqual((family, effort), brain_choice.load(self.root))

    def ask(self, run, setup, text):
        if setup == "telegram":
            with self.lock:
                n = next(self.updates)
                self.inbox.append({"id": f"tg.{n}", "kind": "text", "text": text, "handle": n})
        else:
            self.ask_from(run, setup, text)

    def answers(self, count):
        """{number of the CLI call: the plain text sent for it}, after the phone step sent that many answers."""
        def got():
            plain = [text.replace("\\", "").replace("[.]", ".") for text in list(self.sent) if "cevap" in text]
            return {int(text.split("cevap")[1].split()[0]): text for text in plain}
        self.assertTrue(until(lambda: len(got()) >= count), self.sent)
        return got()

    def assertLine(self, line, text):
        self.assertEqual(line, text.splitlines()[-1])
        self.assertEqual(1, text.count(" · "))

    def test_neg_a_second_question_at_work_does_not_change_the_line_of_the_first(self):
        run, first = self.booted(), {"gate": threading.Event(), "began": threading.Event()}
        self.addCleanup(first["gate"].set)
        self.cli.plans.append(first)
        self.ask(run, "window", "ilk soru")
        self.assertTrue(first["began"].wait(60))
        self.choose(run, "sonnet", "low")
        self.ask(run, "telegram", "ikinci soru")
        first["gate"].set()
        got = self.answers(2)
        self.assertLine(self.OPUS, got[1])
        self.assertLine(self.SONNET, got[2])

    def test_neg_a_setting_changed_after_the_answer_does_not_change_the_line(self):
        run = self.booted()
        self.hold = hold = NS(gate=threading.Event(), began=threading.Event())
        self.addCleanup(hold.gate.set)
        self.ask(run, "window", "sifirinci soru")
        self.assertTrue(hold.began.wait(60))  # the phone step stands still: the next answer is written, not yet sent
        self.ask(run, "nitro", "ilk soru")
        self.assertTrue(until(lambda: sum("cevap2" in row.text for row in run.host._service.view(None).rows) == 1))
        self.choose(run, "sonnet", "low")
        self.assertFalse(any("cevap2" in text for text in self.sent))
        hold.gate.set()
        self.assertLine(self.OPUS, self.answers(2)[2])

    def test_neg_the_evening_summary_and_a_receipt_have_no_line_on_the_built_service(self):
        run = self.booted()
        self.ask(run, "telegram", "uzun soru")
        self.assertLine(self.OPUS, self.answers(1)[1])  # control: the line is on in this very run
        self.ask(run, "window", "bugün ne yaptın")  # an instant answer: a row of the windows
        self.ask(run, "window", "sıcak tut")  # the service's own word on it is a reply in the record
        self.assertTrue(until(lambda: len(self.sent) > 1))
        self.wall[0] += (9 * 60 + 45) * 60  # 21:45
        self.assertTrue(until(lambda: any(key.startswith("sent:reply:daysum-") for key in list(self.records))))
        rest = [text for text in self.sent if "cevap1" not in text]
        self.assertTrue(any("Bugün" in text for text in rest), rest)
        self.assertEqual(2, len(rest), rest)
        self.assertIn("sıcak mod", rest[0])
        for text in rest:
            self.assertNotRegex(text, "Opus|Sonnet|yüksek|düşük")
        self.assertEqual(1, len(self.cli.argvs))

    def test_the_line_under_an_answer_of_the_built_service_is_that_of_its_record(self):
        run = self.booted()
        setups = (("local device", "opus", "high", self.OPUS), ("window", "sonnet", "low", self.SONNET),
                  ("nitro", "opus", "max", "Opus 5.6 · en yüksek"), ("phone", "sonnet", "medium", "Sonnet 5.6 · orta"),
                  ("telegram", "opus", "high", self.OPUS))
        for n, (setup, family, effort, line) in enumerate(setups, 1):
            with self.subTest(setup=setup):
                self.choose(run, family, effort)
                self.ask(run, setup, f"soru {n}")
                self.assertLine(line, self.answers(n)[n])
        self.assertFalse(any(" · " in row.text for row in run.host._service.view(None).rows))  # the log keeps the text

    def test_a_fallback_answer_names_the_model_that_wrote_it(self):
        run = self.booted()
        self.cli.plans += [{"code": 1}, {"model": "claude-sonnet-5-6"}]
        self.ask(run, "window", "soru")
        self.assertLine("Sonnet 5.6 · yüksek", self.answers(1)[2])
        self.assertEqual(2, len(self.cli.argvs))

    def test_race_two_setups_ask_while_a_third_changes_the_setting(self):
        run, gate = self.booted(), threading.Barrier(3)

        def go(work, *args):
            gate.wait(60)
            work(run, *args)
        threads = [threading.Thread(target=go, args=args) for args in (
            (self.ask, "window", "bir"), (self.ask, "nitro", "iki"), (self.choose, "sonnet", "low"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        for text in self.answers(2).values():  # whichever pick a call ran with, its text says it
            self.assertLine(self.SONNET if "claude-sonnet-5-6 low" in text else self.OPUS, text)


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
        run = self.boot(self.root, self.saved, self.ticks, brain=Writer, output_folder=os.path.realpath(out))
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

    def refused_here(self, run, ask, reason):
        svc = run.host._service
        self.assertEqual(port.Refusal(reason), svc.send(ask, port.LOCAL_DEVICE))
        self.assertEqual((200, port.Refusal(reason)), self.post(run, ask, self.saved["key"]))
        self.assertEqual((None, None), (svc.view(port.LOCAL_DEVICE).holo, self.shown(run, self.saved["key"])))

    def test_neg_a_second_pc_cannot_open_the_card(self):
        run, ask = self.booted()
        registry = run.host._registry
        nitro = registry.pair(registry.issue_code(NOW), "nitro", NOW).key
        for peer in (TAIL, net_server.LOOPBACK):
            with self.subTest(peer):
                self.assertEqual((200, port.Refusal("local_only")), self.post(run, ask, nitro, peer))
                self.assertIsNone(self.shown(run, nitro, peer))
        self.assertIsNone(self.shown(run, self.saved["key"]))
        self.assertEqual((200, None), self.post(run, ask, self.saved["key"]))  # control: this PC's own window may

    def test_neg_a_file_outside_the_output_root_is_not_opened(self):
        run, ask = self.booted()
        os.replace(self.out / "rapor.md", Path(self.root) / "rapor.md")  # the same name, one folder above
        self.refused_here(run, ask, "not_found")

    def test_neg_a_link_in_the_output_root_is_not_followed(self):
        run, ask = self.booted()
        away = Path(self.root) / "away"
        away.mkdir()
        os.replace(self.out / "rapor.md", away / "rapor.md")
        _winapi.CreateJunction(str(away), str(self.out / "rapor.md"))  # needs no right of its own, as a symlink does
        self.refused_here(run, ask, "outside_outputs")
        os.rmdir(self.out / "rapor.md")
        os.link(away / "rapor.md", self.out / "rapor.md")
        self.refused_here(run, ask, "not_available")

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


class RestartKeepSetupTests(unittest.TestCase):
    """V2RESTARTKEEP1: after a restart every window reads one kept line on the phone switch, which is off."""

    boot = LocalWindowPinTests.boot

    def setUp(self):
        self.root, self.saved, self.ticks = make_root(self), {}, itertools.count(1000, 10)

    def test_neg_the_switch_is_off_and_named_once_directly_and_over_the_gate(self):
        first = self.boot(self.root, self.saved, self.ticks)
        self.assertNotIsInstance(first.host._service.send({"name": "phone_approve_on"}, port.LOCAL_DEVICE), port.Refusal)
        before = [r.text for r in first.host._service.view(port.LOCAL_DEVICE).rows]
        first.host.stop(5.0)
        run = self.boot(self.root, self.saved, self.ticks)
        svc, line = run.host._service, _PHONE_OFF_AGAIN

        def seen(service):
            return [r.text for r in service.view(port.LOCAL_DEVICE).rows].count(line)
        self.assertTrue(until(lambda: seen(svc)))  # the first publish after the start draws it
        self.assertEqual((0, 1), (before.count(line), seen(svc)))
        registry = run.host._registry
        phone = registry.pair(registry.issue_code(NOW), "phone", NOW).key
        for key, peer in ((self.saved["key"], net_server.LOOPBACK), (phone, TAIL)):
            status, body = run.ask(req("GET", "/view?since=0", key=key), peer)
            self.assertEqual((200, 1), (status, [r.text for r in wire.decode_view(body)[2].rows].count(line)))
        self.assertFalse(svc._inner._phone_approve)
        run.host.stop(5.0)
        third = self.boot(self.root, self.saved, self.ticks).host._service
        self.assertTrue(until(lambda: seen(third)))
        self.assertEqual(1, seen(third))  # the kept receipt, not a second one


if __name__ == "__main__":
    unittest.main()
