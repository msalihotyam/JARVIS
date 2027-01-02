"""FACEHOST1: the service host process (locked design, Salih 2026-11-26).

One process holds the conversation core (LocalService), the merged inbox, the phone-copy
step and the port's network end. Start order: LocalService's single-instance lock -> device
registry -> local_pair.ensure -> LocalService -> loopback server (127.0.0.1, local device set)
-> the remote server when net.remote_bind is set (the own key is refused there). A failed step stops
what started, in reverse order, and returns StartFailure(step, reason).
SVCCTL4: the identity record belongs to the lock: main's on_lock callback writes it right after the lock is
won, before the slow steps, so a stop during the start finds this process; a failed start takes it away again.
LEDGERBIRTH1: then, still before anything that needs it, the work ledger is made when this PC has none
(job_sources.first_ledger); one that cannot be made is one line and the service runs on.
E7FRESH1: next to that record it writes the commit its code came from (app_version), read before the start; a
version that cannot be read or written is one line and the service runs on.
Telegram (K24) is built by talk_tg_wire only when telegram_live is true and telegram_chat is valid; the bot's
secret comes from the Windows secret store through it. Off for any other reason: one line with the reason word.
Every piece comes from parts, so tests inject fakes. Lines printed carry no keys, codes or text.
"""
from __future__ import annotations

import argparse
import secrets
import signal
import sys
import threading
import time
import weakref
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from shutil import disk_usage

from jarvis import (app_home, app_version, attn_events, attn_focus, attn_ledger, attn_plan, attn_run, attn_service, attn_tiers, brain_choice, brain_menu, brain_runtime, brain_standby, card_command, card_flow, clarify, cmd_run, contract_dialog, conv_job_source, conv_request, day_summary, dora_screen, job_sources, model_catalog, n6_sensors, run_registry, shell_card, talk_attach_index, talk_boundary,
                    talk_card, talk_card_source, talk_card_store, talk_tg_in, talk_tg_out, talk_tg_wire, talk_topics, talk_tts, tts_engine, ui_input, voice_decode, work_queue, work_supervisor, work_usage)
from jarvis.face import board, devices, dictation, file_blobs, holo_view, keystore, local_pair, local_service, md_blocks, net_server, service_config, tg_render

LOOPBACK = "127.0.0.1"
CODE = Path(__file__).resolve().parents[2]  # the checkout this code was loaded from
PICTURE_DIR = "tgphoto"  # inside the client's store root; a picture is a file there only while it is uploaded
PHONE_INTERVAL = 2.0  # no version hook beyond the view push: the loop also wakes on this interval
PHONE_BUDGET = 100
BACKOFF_START, BACKOFF_MAX = 0.5, 30.0
LISTEN_WAIT = 2.0
DAY_TICK_MINUTE = 21 * 60 + 30  # DAYTICK1: the evening day summary goes out once a day from 21:30 local
DAY_INTERVAL = 30.0  # DAYTICK2: how often the service's own timer looks at the clock when no phone loop runs


def _engine_close(tts):
    """F16: close the tts worker; engine_proc.Tts keeps it in .engine, a bare engine closes itself."""
    try:
        close = getattr(getattr(tts, "engine", tts), "close", None)
        if callable(close):
            close()
    except Exception:  # noqa: BLE001, S110 - a broken close never breaks the stop path
        pass
TELEGRAM_KEYS = ("client", "tg_inbox", "delivery_log", "chat_id", "redact")


@dataclass(frozen=True)
class StartFailure:
    step: str
    reason: str


def _refused(value) -> bool:
    return type(getattr(value, "reason", None)) is str


class _NoBrain:
    """The brain when it is off or cannot be built: every turn fails as a system row."""

    def ask(self, _packet):
        return None


class _Pick:
    """BRAINPICK1: the brain pick at the turn boundary; never raises.

    Every turn reaches the primary first (BrainStandby), so begin() on the primary's argv reads the file and
    snapshots it; the standby's current() reuses that snapshot, so a pick changed mid-turn waits for the next
    turn. No standby rebuild: brain_honey.prepare only writes the bait and the argv is built per ask.
    BRAINPICK4: begin() runs once per ask; the retry inside it keeps the pick (brain_runtime.adapter).
    BRAINPICK3A: catalog is the provider catalog's path (None: the four families with the whole ladder, no alias
    id); save() shares begin()'s lock, or a turn that starts during the replace could read no file on Windows.
    BRAINPICK4: ladder=True (the host) offers the four families with the whole ladder when the catalog offers none."""

    def __init__(self, root, catalog=None, ladder=False):
        self._root, self._catalog, self._turn = root, catalog, None
        self._ladder = ladder
        self._lock = threading.Lock()

    def _rows(self):
        rows = brain_menu.rows(self._catalog)
        if self._ladder and not brain_menu.menu(rows):
            return [{"id": family, "efforts": brain_menu.brain_override.EFFORT_LADDER}
                    for family in brain_menu.brain_override.FAMILIES]
        return rows

    def read(self):
        """BRAINPICK4: the saved pair (else the CLI defaults of the brain) and the menu, in the form the view reads.

        Not a turn: the snapshot of the turn that runs stays as it is."""
        with self._lock:
            rows = self._rows()
            family, effort = brain_choice.load(self._root, rows) or brain_choice.DEFAULT
        return {"family": family, "effort": effort or "", "menu": brain_menu.menu(rows)}

    def save(self, family, effort):
        """The pair once written, else a Refused and the file as it was; effort "" is the CLI's own default."""
        try:
            with self._lock:
                rows = self._rows()
                got = brain_menu.choose(family, None if type(effort) is str and effort == "" else effort, rows)
                return got if type(got) is not tuple else brain_choice.save(self._root, *got, rows)
        except Exception:  # noqa: BLE001 - OSError: a full disk, a locked file
            return brain_menu.Refused("save_failed")

    def begin(self):
        try:
            with self._lock:
                rows = self._rows()
                got = brain_choice.load(self._root, rows)
                if type(got) is tuple and self._catalog is not None and got[0] in brain_menu.brain_override.FAMILIES:
                    got = brain_menu.choose(*got, rows)  # E1WIRE2RL: today's menu decides, as in save; load did for an alias row
                got = got if type(got) is tuple else None  # a Refused pair is no pick
        except Exception:  # noqa: BLE001 - no pick, the config's defaults stay
            got = None
        self._turn = got  # one assignment: a reader sees the old pick or the new one, never a half
        return got

    def current(self):
        return self._turn


def _catalog(root):
    """BRAINPICK4: the provider catalog that the main app keeps, only for a host that serves this checkout (in a stored
    copy, E7HOME5: the one its marker names); else None.

    The path is built here because jarvis.ui is not loaded in the service; a test holds it equal to the app's own."""
    try:
        home = app_home.settled(CODE)
        if type(home) is not app_home.Home or Path(root).resolve() != home.path.resolve():
            return None
        return model_catalog.default_catalog_path(Path.home() / ".jarvis" / "ui-preferences.json")
    except (OSError, RuntimeError, TypeError, ValueError):  # no home folder: the choice is not available
        return None


def _record_place(root, session_id):
    """E1WIRE2RL: the file of one session's record for the config a brain run gets, or None. Asked only when one is owed."""
    return brain_runtime.record_path(brain_runtime.production_config({}, root), session_id)


class _Records:
    """E1WIRE2RL: the chat records the CLI wrote for warm sessions; each is removed once warm no longer holds it.

    E1WIRE2RLFIX: an id is owed on disk, synced, before its CLI starts (wrote), with the folder its record goes to;
    it leaves the list only when its file is gone or was never made, and never while its CLI runs. Only ids on the
    list are ever looked at, one exact path each: no folder is listed. A record that could not be removed is tried
    again at the next close and the next start."""

    CAP = 1048576  # bytes of the owed list that are read; a longer list is never written over

    def __init__(self, state, place, say):
        self._file, self._place, self._say = Path(state) / "warm_records.txt", place, say
        self._lock, self._owed, self._read, self._told = threading.Lock(), {}, False, []
        self._live, self._over, self._unsaved, self._said = set(), False, False, set()

    def _load(self):
        """Under the lock: the owed ids of an earlier process, once. A list that cannot be read is not written over.
        A line is "<id>" or "<id> TAB <folder>"; a folder of another form counts as none."""
        if self._read:
            return
        try:
            with open(self._file, "rb") as handle:
                raw = handle.read(self.CAP + 1)
        except FileNotFoundError:
            raw = b""
        self._over = len(raw) > self.CAP
        lines = raw.split(b"\n")
        for line in lines[:-1] if self._over else lines:  # the last line of a cut read may be half an id
            one, _, folder = line.strip(b"\r").partition(b"\t")
            one = one.decode("ascii", "replace").strip()
            try:
                folder = folder.decode("utf-8")
            except UnicodeDecodeError:
                folder = ""
            if "\x00" in folder or len(folder) > 1024 or not _is_record_folder(folder):
                folder = ""
            if one and len(one) <= 64 and one.replace("-", "").isalnum() and one not in self._owed:
                self._owed[one] = folder
        self._read = True

    def _save(self):
        """Under the lock: the list on disk, synced, or an OSError. A list that was read cut off is never written."""
        self._load()
        if self._over:
            raise OSError("owed list above its cap")
        spare = self._file.with_suffix(".new")
        text = "".join(one + ("\t" + folder if folder else "") + "\n" for one, folder in self._owed.items())
        local_service.write_synced(spare, text.encode("utf-8"))
        spare.replace(self._file)
        self._unsaved = False

    def _once(self, text):
        if text not in self._said:
            self._said.add(text)
            self._say(text)

    def wrote(self, session_id, ended=False):
        """ended False: a CLI is about to start with this id. True only when the id lies on disk with its folder;
        anything else and no warm session may start. ended True: that CLI ended (or the CLI named this id itself):
        its record may be removed from now on. Never raises."""
        try:
            with self._lock:
                if ended:
                    return self._ended(session_id)
                try:
                    self._load()
                except OSError:
                    self._once("sıcak oturum: kayıt listesi okunamadı, sıcak tut kapalı")
                    return False
                if self._over:
                    self._once("sıcak oturum: kayıt listesi çok büyük, sıcak tut kapalı")
                    return False
                fresh = session_id not in self._owed
                if fresh:
                    path = self._place(session_id)
                    folder = "" if path is None else str(path.parent)
                    if path is None or path.name != session_id + ".jsonl" or not _is_record_folder(folder):
                        self._say("sıcak oturum: kayıt yeri bilinmiyor, bu tur sıcak tutulmadı")
                        return False
                    self._owed[session_id] = folder
                if fresh or self._unsaved:
                    try:
                        self._save()
                    except OSError:
                        if fresh:
                            del self._owed[session_id]
                        self._say("sıcak oturum: kayıt listesi yazılamadı, bu tur sıcak tutulmadı")
                        return False
                self._live.add(session_id)
                return True
        except Exception:  # noqa: BLE001 - unknown is no: the turn runs without a kept session
            return False

    def _ended(self, session_id):
        self._live.discard(session_id)
        try:
            self._load()
        except OSError:
            return True
        if session_id not in self._owed and len(session_id) <= 64 and session_id.replace("-", "").isalnum():
            path = self._place(session_id)  # an id only the CLI named: owed where this process keeps records
            folder = "" if path is None else str(path.parent)
            self._owed[session_id] = folder if _is_record_folder(folder) else ""
            self._unsaved = True
        if self._unsaved:
            try:
                self._save()
            except OSError:  # owed in memory; every later close tries the save again
                if self._over:
                    self._once("sıcak oturum: kayıt listesi çok büyük, sıcak tut kapalı")
                else:
                    self._say("sıcak oturum: kayıt listesi güncellenemedi")
        return True

    def clear(self, kept=lambda: ""):
        """Remove every owed record but that of the session kept() names and of a CLI that still runs; None from
        kept(): a turn runs, its end calls again. Never raises; one line says that a record stayed or was not where
        the CLI keeps it."""
        try:
            with self._lock:
                try:
                    self._load()
                except OSError:
                    self._say("sıcak oturum: kayıt listesi okunamadı")
                keep = kept()
                if keep is None or not ([one for one in self._owed if one != keep] or self._unsaved):
                    return
                before, left, missing = dict(self._owed), {}, False
                for one, folder in before.items():
                    done = False if one == keep or one in self._live else self._remove(one, folder)
                    missing = missing or done is None
                    if done is False:
                        left[one] = folder
                self._owed = left
                stuck = [one for one in left if one != keep and one not in self._live]
                if stuck and stuck != self._told:
                    self._say("sıcak oturum: bir kayıt silinemedi, yeniden denenecek")
                if missing:
                    self._say("sıcak oturum: silinecek kayıt yerinde yoktu")
                self._told = stuck
                if left != before or self._unsaved:
                    self._unsaved = True  # a failed save is tried again at the next close
                    if self._over:
                        self._once("sıcak oturum: kayıt listesi çok büyük, sıcak tut kapalı")
                    else:
                        self._save()
        except Exception:  # noqa: BLE001 - the ids stay owed; the caller's close goes on
            self._say("sıcak oturum: kayıt listesi güncellenemedi")

    def _remove(self, session_id, folder=""):
        """True: gone; None: there was none; False: still there, or not a plain file of this very name. The file is
        looked for in the folder its session was started with; an id without one, where records go today."""
        try:
            path = Path(folder, session_id + ".jsonl") if folder else self._place(session_id)
            if path.name != session_id + ".jsonl":
                return False
            path.lstat()
            if path.parent.is_symlink() or path.parent.is_junction() or path.is_symlink() or path.is_junction():
                return False  # a link is not the CLI's record
            if not path.is_file():
                return False
            path.unlink()
            return True
        except FileNotFoundError:
            return None
        except Exception:  # noqa: BLE001 - no known place, held open, no right: tried again later
            return False


def _is_record_folder(folder):
    """E1WIRE2RLFIX: only an absolute folder right under a "projects" folder is one the CLI keeps records in."""
    try:
        path = Path(folder)
        return bool(folder) and path.is_absolute() and path.parent.name == "projects" and "\n" not in folder \
            and "\t" not in folder and "\r" not in folder
    except Exception:  # noqa: BLE001 - no folder
        return False


def make_brain(root, settings, attachments=None, pick=None, warm=None, wrote=None):
    """(brain, state): state is "on", "off", "config" or "unavailable"; never raises, starts no session.

    The one place a brain is built. Only settings.brain_live is True turns it on; the brain's read root is
    never taken from the settings file (no brain_root is passed on). attachments is the host's one index (K33).
    pick is the host's one _Pick, shared with the command that saves (BRAINPICK3A).
    warm is a callable, "is warm mode on?" (E1WIRE2): only the primary port gets it, so only the primary may
    keep and resume a session; the standby starts fresh every time."""
    if getattr(settings, "brain_live", None) is not True:
        return _NoBrain(), "off"
    try:
        config = brain_runtime.production_config({}, root)
        code = getattr(config, "code", None)
        if code is not None:
            return _NoBrain(), "unavailable" if code == "unavailable" else "config"
        pick = _Pick(root) if pick is None else pick
        warms = iter(() if warm is None else ({"warm": warm} if wrote is None else {"warm": warm, "wrote": wrote},))  # E1WIRE2: the primary's alone
        roles = iter((pick.begin,))  # BRAINPICK1: the primary (built first) reads the pick, the standby reuses it

        def build(**own):  # BRAINSTANDBY1: a warm second port, no ask
            own["choice"] = next(roles, pick.current)
            own.update(next(warms, {}))
            return (brain_runtime.build_port(
                config, root, attachments=attachments, out_root=job_sources.out_root, **own))
        port = brain_standby.pair(build)
        if getattr(port, "code", None) is not None or not callable(getattr(port, "ask", None)):
            return _NoBrain(), "config"
        return port, "on"
    except Exception:  # noqa: BLE001 - a broken brain is "config", the service still serves
        return _NoBrain(), "config"


class _Wake:
    """LocalService's view push: a new view version wakes the phone-copy loop."""

    def __init__(self):
        self.event = threading.Event()

    def show(self, _model):
        self.event.set()


class _Inbox:
    """put goes to the PC inbox; take / ack go through the merged one."""

    def __init__(self, pc, merged):
        self.put, self.take, self.ack = pc.put, merged.take, merged.ack


class _Now:
    def __init__(self, fn):
        self.now = fn


def _no_blob(*_args, **_kwargs):
    return net_server.port.Refusal("not_available")  # this slice stores no blob


def _usage_paths(root):
    """The two files the usage of a run is read from (status, ledger): one place for the queue's gate and for a run's child."""
    root = Path(root)
    return root / "build" / "conveyor" / "status.json", root / "build" / "ledger" / "slices.jsonl"


def _work_runs(jobs, root, state, boot, live=None, start_now=job_sources._utcnow):
    """AC3WIRE1: the WorkRuns with the real redactor; without one it shows no detail (no_redactor).
    live: the three folders of a real run (VXMARK1), or None = no real run. start_now: the clock of the click, so the start in its mark is told by the same one."""
    try:
        redact = talk_tg_wire.speech_redactor()
    except Exception:  # noqa: BLE001
        redact = None
    return job_sources.WorkRuns(jobs, root, state, boot, redact=redact, usage=_usage_paths(root), live=live,
                                start_now=start_now)


def _live_roots(config):
    """The folders of a real run out of the service config (service_config.live_roots), apart from his home and this code;
    from a stored copy (E7HOME3) apart from the checkout its marker names as well. No trusted marker: no real run."""
    home = app_home.settled(CODE)
    if type(home) is not app_home.Home:
        return "stage_root"
    found = None
    for code in (CODE, home.path):
        found = service_config.live_roots(config, apart=(Path.home(), CODE, home.path), code=code)
        if type(found) is not tuple:
            break
    return found


def _live_programs():
    """The word of the program a real run needs and this computer does not have, else None. Starts nothing."""
    if not getattr(brain_runtime.production_config({}, Path.cwd()), "command", None):
        return "no_program"
    return None if job_sources.reviewer_present() else "no_reviewer"


_GO_CLOSED = job_sources.LIVE_WHY["closed"]
# a Kalanlar row is known by its words: the same words again would be the same, taken job
_GO_EXPIRED = "Onayın süresi doldu; işi Kalanlar'a başka sözlerle yeniden ekle"
_GO_UNREAD = "Planın bilgileri okunamadı; işi Kalanlar'a başka sözlerle yeniden ekle"
_GO_LARGE = "Bu plan küçük değil; yalnız küçük bir plan gerçekten çalışır"
_GO_NO_FIX = "Bu plan düzeltme hakkı vermiyor; yeniden planlat."
_GO_NOW = "Gerçek çalıştırma başlatılıyor"
_GO_WHY = {"busy": "Başka bir gerçek çalıştırma sürüyor; bitince yeniden bas",
           "trial_taken": "Başka bir iş gerçek çalıştırma için sırada; bitince yeniden bas",
           "closed": _GO_CLOSED}
_GO_NOT_WRITTEN = "Çalıştırma izni yazılamadı; yeniden bas"
_GO_TAKEN = "Bu adda bir klasör zaten var; yeni bir klasör seçip işi yeniden ekle"
# VZPACK1: the row of a run that a restart cut, and the question of a run that stands at a stuck step
_CUT_ROW = "Yarım kaldı"
_CUT_NOW = "Kaldığı yerden başlatılıyor"
_CUT_ASK = "Claude bu işe kaldığı yerden devam edecek ve testlerini bu bilgisayarda çalıştıracak. Devam etsin mi?"
_CUT_AGAIN = frozenset(("busy", "lease_held", "trial_taken", "io", "cut_failed", "ledger_refused", "no_reviewer"))  # the button stays
STUCK_KIND = "stuck"
_STUCK_ASK = "Bu iş takıldığı adımda bekliyor"
# nothing was spent and the run still stands there: the question opens again
_STUCK_AGAIN = frozenset(("busy", "lease_held", "stop_failed", "trial_taken", "io", "no_reviewer", "ledger_refused", "bad text",
                          "the sentence says nothing new", "the inbox cannot be read", "the budget is spent", "approval refused",
                          "the time of the job ran out", "the brief is not ready", "the finding cannot be read",
                          "the slice cannot be tried again"))
_ROW_CHARS = 120  # == the port's longest job title

_TOLD_MOST = "10"  # == work_live_ports.MAX_SESSIONS, the most that click_facts tells


def _go_question(facts):
    """The question before a real run, from the facts of the approved plan. Its child tells at most _TOLD_MOST
    sessions, the limit of a small job; a larger plan told with that number may use more, and the question says so."""
    most = f"{facts['sessions']} oturum"
    if facts["size"] != "small" and facts["sessions"] == _TOLD_MOST:
        most = f"planında yazan sayıda oturum ({_TOLD_MOST} veya daha fazla)"
    return (f"Claude bu işi {facts['folder']} klasöründe yazacak ve testlerini bu bilgisayarda çalıştıracak. "
            f"En çok {most}, parça başına en çok {facts['corrections']} düzeltme. Başlasın mı?")


_random_bytes = secrets.SystemRandom().randbytes  # from the operating system
_QUEUED = weakref.WeakSet()  # the runners that have their queue
_QUEUED_LOCK = threading.Lock()
INTAKE_WAIT_S = 1800.0  # an intake child still running after this is closed
MAX_INTAKES = 3
PHONE_ON = b"on"  # what the switch file of a phone decision holds while the switch is on; the child's word for it
PHONE_SWITCH_FLAG = "--phone-switch"  # the child's flag for that file
PHONE_OFF_REPORT = b'{"end": "phone_off"}\n'  # all a child writes that found the switch off: it wrote nothing else
PHONE_POLL_S = 0.02  # how often the switch is copied into that file while the child of a phone decision runs
CARD_TTL_S = 86400.0
RESULT_TRIES = 3  # AC7ACCEPT2: so often the end of one run is started again without a new "Başlat"
PUMP_S = 5.0
COMMAND_POLL_S = 1.0  # how often the brain's command box is read
_SIZE = {"small": "küçük", "medium": "orta", "large": "büyük"}
_HOLD = {"usage_unknown": "kota okuması yok ya da eski", "usage_error": "kota okuması yok ya da eski", "reserve": "kota sınıra yakın",
         "slots_full": "üç iş zaten sürüyor", "live_unknown": "süren iş sayısı bilinmiyor", "closed": "servis kapanıyor"}
_WHY = {word: text for text, words in {  # every reason word a start or its plan card can end with; _why never says the word itself
    # the intake child
    "plan modeli bağlı değil": ("no_model",), "proje özeti geçersiz": ("bad_brief",),
    "bu iş daha önce alınmış; yeniden başlatmak için işi Kalanlar'a başka sözlerle yeniden ekle": ("already_taken",),
    "hedef proje yok": ("no_target",), "plan çıkarılamadı": ("plan_failed",), "plan zamanında bitmedi": ("timeout",),
    "sonuç okunamadı": ("no_report",), "plan kartı gösterilemedi": ("not_shown",), "iş kaydı açılamadı": ("no_db",),
    "iş kaydına yazılamadı": ("ledger_refused",), "onay iş kaydına işlenemedi": ("approval_refused",),
    "planın adımları eksik kaydedildi": ("tasks_incomplete",), "plan hâlâ onay bekliyor": ("awaiting_approval", "still_waiting"),
    "iş zaten onaylanmış": ("building", "approved"), "plan reddedilmiş": ("rejected",),
    "onayın alınıp alınmadığı bilinmiyor": ("not_known",),
    # the dialog of a row without a brief
    "soru zamanında hazırlanamadı": ("dialog_timeout",), "soru gösterilemedi": ("not_said", "not_offered"),
    "soru yanıtlanmadı": ("no_answer",), "sorunun sonucu okunamadı": ("child_failed", "bad_report"),
    "soru isteği geçersiz": ("bad_request", "bad_command", "bad_timeout", "bad_time"),
    "bu satır bir proje isteği olarak anlaşılmadı": ("not_project",), "soru için klasör açılamadı": ("no_work_dir",),
    "metin tek satıra sığmıyor; amacı, sınırları ya da teslimi kısaltıp yeniden başlat": ("too_long",),
    "özette görünmeyen ya da özel bir karakter var; onu çıkarıp yeniden başlat": ("hidden_char",),
    "satırın metni bu arada değişti; yeniden başlat": ("row_changed",),
    "kaydedilen özet onayladığın özet değil": ("brief_changed",), "yanıt dosyası okunamadı ya da yazılamadı": ("io",),
    "onaylanan özet kaydedilemedi (hedef klasör bu bilgisayarda bulunan tam bir yol olmalı)": ("not_saved",),
    # the queue and the runner
    "onayın süresi doldu": ("expired",), "iş bulunamadı": ("unknown_run", "bad run id"), "işlem başlatılamadı": ("spawn_failed", "start_failed", "start_error", "failed"),
    "sıra dolu": ("queue_full",), "iş artık sırada değil": ("not_waiting",), "iş zaten sırada": ("waiting",), "iş zaten başlamış": ("started",), "iş zaten sürüyor": ("busy",),
    "servis kapanıyor": ("closed",), "iş çalıştırma bu bilgisayarda hazır değil": ("not_available",),
    "iş listesine eklenemedi": ("no_jobs",), "istek geçersiz": ("bad argument", "bad_args"),
    # VZPACK1: a run that a restart cut, and a run that stands at a stuck step
    "iş artık takıldığı adımda beklemiyor": ("not_paused",), "iş durdurulamadı": ("stop_failed",),
    "işin eski süreci kaydı hâlâ tutuyor; en çok 30 dakika sonra yeniden dene": ("lease_held",),
    "iş yarım kalmış görünmüyor": ("not_cut",), "bu iş bir kez daha denendi": ("once",),
    "yarım kalan işler okunamadı": ("cut_failed",), "iş kaldığı yerden başlatılamadı": ("resume_failed",),
    "iş takıldığı adımda yanıtını bekliyor": ("at_pause",), "iş ikinci kez takıldı ve durdu": ("stuck_twice",),
    "denetçi program bu bilgisayarda yok": ("no_reviewer",),
    "başka bir iş gerçek çalıştırma için sırada": ("trial_taken",),
    "yazdığın cümle okunamadı; kısaltıp yeniden dene": ("bad text",),
    # the plan card
    "telefondan onay kapalı": ("phone_off", "phone_ended"), "kart henüz yanıtlanmamış": ("not_decided",),
    "kart bulunamadı": ("unknown card",), "kart zaten yanıtlanmış": ("already resolved",), "kartın süresi doldu": ("card expired",),
    "kart gösterilemedi": ("card not shown",), "plan metni okunamadı": ("no_text",),
    "plan metni karta sığmıyor": ("text too long to show",), "bu kart yalnız bilgisayardan yanıtlanır": ("security card needs the pc",),
    "çok fazla açık kart var": ("store_full",), "kart kaydı bozuk": ("corrupt log", "corrupt_log", "corrupt_file", "malformed card state"),
    "kart kaydı okunamadı ya da yazılamadı": ("bad_path", "not_plain_file", "unreadable", "too_large", "file_changed", "write_failed"),
    "kart işlenirken hata oldu": ("internal error", "internal_error"),
    "yanıt geçersiz": ("not a record", "not a tap record", "malformed card id", "invalid choice", "invalid view", "invalid sequence",
                       "invalid time", "tap before creation", "card mismatch", "view does not match source", "extra arguments refused",
                       "invalid card class", "tap cannot carry a class or override"),
}.items() for word in words}
_PLAN_WHY = {word: text for text, words in {  # JOBFAULTS1: the closed refusal codes of a plan (the "refusals" of the intake report)
    "plan modeli yanıt vermedi": ("model_error", "call_failed"), "modelin yanıtı bir plan değildi": ("schema", "bad_proposal"),
    "plan iş boyunun sınırını aşıyor": ("oversized", "too_many_children", "unknown_size"), "planda hiç adım yok": ("no_slices",),
    "bir adımın adı geçersiz": ("bad_slice_id",), "plan bir örneği karşılamıyor": ("uncovered_example",),
    "hedef klasör çözülemedi": ("root_unresolvable", "repo_root", "root_mismatch"),
    "hedef klasör JARVIS'in kendi klasörü": ("jarvis_ancestor", "self_target"),
    "plan bilinmeyen bir bilgiye dayanıyor": ("unknown_fact",), "ders kaydı geçersiz": ("lessons_invalid",),
    "plan hedef klasörün dışına çıkıyor": ("path_escape", "glob"), "plan korunan bir yola dokunuyor": ("protected_path",),
    "planın süresi geçersiz": ("bad_expires_at",), "plan programı bulunamadı": ("no_program",),
    "plan tanınmayan bir iş türü ya da denetim istiyor": ("unknown_class", "check_not_allowlisted", "unknown_check", "unknown_plan"),
    "planın girdisi geçersiz": ("input",), "işin hiç kabul örneği yok": ("no_examples",), "işin kabul örnekleri çok fazla": ("too_many_examples",),
    "bir kabul örneği bozuk": ("bad_example",), "planda aynı denetim iki kez var": ("duplicate_check",),
}.items() for word in words}


_FIRST = "Bunu proje olarak başlat: "  # before the row's text: the first message of its dialog
ANSWER_WAIT_S = 1800  # an open question ends then: a message much later is no answer to it
DOUBT_ASK = "Bu, iş sorusunun yanıtı mı?"  # V2DIALOGTEXT1: asked once for a text that may be another subject; it is held meanwhile
LAPSED_NOTE = ("Açık proje sorusu yanıt beklerken süresi dolduğu için kapandı; bu mesaj ona yanıt olarak alınmadı. "
               "İstersen işi Kalanlar'dan yeniden başlat.")  # said once, on the first text after a question ran out of time
HELD_LOST = "Beklettiğim mesajın sohbete gitmedi, çünkü iş sorusu kapandı. İstersen yeniden yaz."  # no quote: it may be private
GONE_NAMES = 3  # V2RESTARTKEEP1: so many rows are named in the one line of a restart, the others are counted
GONE_TRIES = 5  # the rows' texts come with the first feed: so many rounds are waited for them, then the line goes out without
_ASKING = frozenset("mı mi mu mü mısın misin musun müsün mıyım miyim muyum müyüm mıyız miyiz nasıl neden niye niçin kim kime "
                    "nerede nereye kaç hangi".split())  # a word of these without a "?" at the end: maybe his own question
_MARKS = {**dict.fromkeys(map(ord, "？﹖❓❔؟"), "?"), 0xFE0F: None}  # V2DIALOGTEXT1FIX F6: every question mark reads as "?"


def _subject(text):
    """V2DIALOGTEXT1: "other" for a text that ends with a question mark (his own question: it goes to the chat), "doubt" for one
    that holds a question mark or a question word elsewhere, None for a plain answer."""
    words = " ".join(text.translate(_MARKS).replace("İ", "i").replace("I", "ı").lower().split())
    if words.endswith("?"):
        return "other"
    return "doubt" if "?" in words or not _ASKING.isdisjoint(word.strip(".!,;:") for word in words.split()) else None


def _listed(text):
    """DIALOGDOUBT1: more than one line, or it starts with the number of a question."""
    if sum(map(bool, map(str.strip, text.split("\n")))) > 1:
        return True
    text = text.strip()
    rest = text.lstrip("0123456789")
    if not 1 <= len(text) - len(rest) <= 2:
        return False
    mark = rest.lstrip()
    if mark[:1] == "-":  # "5 -" and "5- "; not "5-6" or "3-boyutlu"
        return mark != rest or mark[1:2].isspace()
    said = mark.lstrip(".)")  # "1. ", "1)"; not "1.5"
    return said != mark and (said[:1].isspace() or said[:1].isalpha())


class _Talk:
    """The state of one open dialog, under the lock of WorkStarts. stage None: a turn runs and nothing is taken."""

    def __init__(self):
        self.stage, self.said, self.approves, self.ends, self.ready = None, None, False, False, threading.Event()
        self.mark = None  # job_sources.start_mark of the read-back on screen: the one thing an "evet" approves
        self.doubts, self.began = [], 0.0  # the texts DOUBT_ASK was asked for, oldest first; when the open question began
        self.again = False  # V2DIALOGTEXT1FIX2: the taken text goes to no turn; the read-back is shown again instead
        self.asked = False  # HOSTPACK3: DOUBT_ASK may stand in the chat though its text went there: no "evet" approves meanwhile

    @property
    def held(self):
        """V2DIALOGTEXT1FIX F2: the oldest text DOUBT_ASK still asks about; only a yes makes it the answer, nothing drops it."""
        return self.doubts[0] if self.doubts else None


_LOST = ("timeout", "no_report", "tasks_incomplete", "failed", "phone_ended")  # an approve child may end so after it wrote the yes
_REFUSED = ("ledger_refused", "approval_refused", "unknown_run")  # the ledger kept nothing: the card store takes it back


def _checked(got, run, plan_hash):
    """What a check child read in the ledger for this run and plan; "not_known" when its report does not say."""
    return got["end"] if type(got) is dict and got.get("run") == run and got.get("plan_hash") == plan_hash else "not_known"


def _why(word):
    return _WHY.get(word, "beklenmeyen bir hata oldu")


def one_queue(runs, gate, memory, titles=None, began=None, may=None):
    """The one place that builds a WorkQueue, once per runner: each queue has its own lock, so a second one would count its own
    free places (Refused second_queue). The queue holds its lock over all its callbacks (runs.start, runs.live_count, gate,
    memory, may), so none of them may call back into the queue. titles: {run id: the title its running row carries}.
    may(run): the last question right before a start; its Refused is the answer of that start.
    began: {run id: job id}, written by the start itself, so under the queue's lock: who is told "not_waiting" finds the job."""
    def to_start(run):
        no = None if may is None else may(run)
        if no is not None:
            return no
        got = begin(run) if titles is None else begin(run, titles.get(run, "İş"))
        if began is not None and type(got) is str and got:
            began[run] = got
        return got
    try:
        with _QUEUED_LOCK:
            if runs in _QUEUED:
                return job_sources.Refused("second_queue")
            begin = runs.start  # read here: a runner without it is refused now, not at its first run
            queue = work_queue.WorkQueue(to_start, runs.live_count, gate, memory)
            _QUEUED.add(runs)
            return queue
    except Exception:  # noqa: BLE001 - not a runner
        return job_sources.Refused("bad_runner")


def _is_item(value):
    return type(value) is str and len(value) == 16 and set(value) <= set("0123456789abcdef")


def _phone_title(title_of, card_id):
    """The title title_of gives for this card, else None: a title nobody can read is no card for the phone."""
    try:
        title = title_of(card_id)
    except Exception:  # noqa: BLE001
        return None
    return title if type(title) is str else None


def _names(titles, count):
    """The jobs a line after a restart is about. titles: those that are known, each a text, or (text, how many jobs it stands for);
    count: all jobs."""
    named = [(one, 1) if type(one) is str else one for one in titles[:GONE_NAMES]]
    names = [f"“{title}”" + (f" ({number} iş)" if number > 1 else "") for title, number in named]
    more = count - sum(number for _title, number in named)
    return ", ".join(names) + (f" ve {more} iş daha" if names and more else "" if names else f"{more} iş")


def _waited_line(titles, count):
    """The one line about the approved runs that waited for the real run when the service ended."""
    return (f"Jarvis yeniden başladı; onayladığın ama henüz çalışmayan iş listeden düştü: {_names(titles, count)}. Onayın süresi "
            "dolana kadar duruyor: Kalanlar'da aynı satırda “Başlat” onu geri getirir, sonra yine “Gerçekten çalıştır” gerekir.")


def _lapsed_line(titles, count):
    """The same for those whose yes has run out since."""
    return (f"Jarvis yeniden başladı; onayladığın iş çalışmadan onayının süresi doldu: {_names(titles, count)}. "
            "İstersen işi Kalanlar'a başka sözlerle yeniden ekle.")


def _cut_line(titles, count):
    """DAYKEEP1: the one line about the jobs the end of the service cut. The sweep also closes one that only stood in the queue."""
    return (f"Jarvis yeniden başladı; onayladığın iş yarım kaldı ya da hiç başlamadı: {_names(titles, count)}. "
            "Kendiliğinden yeniden başlamaz. İstersen işi Kalanlar'a başka sözlerle yeniden ekle.")


def _cut_live_line(titles, count):
    """The same where a cut run can go on."""
    return (f"Jarvis yeniden başladı; çalışan iş yarım kaldı: {_names(titles, count)}. Kendiliğinden yeniden başlamaz. "
            "Kalanlar'da “Devam et” görünüyorsa iş kaldığı yerden sürer; yoksa işi Kalanlar'a başka sözlerle yeniden ekle.")


# DAYKEEP1: the faults of a start that take something away from him, each one row in the chat; all others stay on the console
_START_FAULTS = {
    "topics": "Konular okunamadı; konu listesi şu an boş.",
    "journal": "Dünün ve bugünün iş kaydı okunamadı; biten işler listede görünmüyor.",
}


def _gone_line(titles, count):
    """V2RESTARTKEEP1: the one line about the cards and questions a restart closed. titles: the texts of those that are known."""
    return (f"Jarvis yeniden başladı; yanıtını bekleyen plan kartı ya da proje sorusu kapandı: {_names(titles, count)}. "
            "Beklettiğim mesaj varsa o da gitmedi. Kalanlar'da “Başlat” onu yeniden sorar.")


def _reason(got):
    return got if type(got) is str else getattr(got, "reason", "") or "bilinmeyen"


def _row_why(word):
    """A refusal of a cut or stuck run as the one sentence of its row."""
    known = _GO_WHY.get(word) or job_sources.PAUSED_WHY.get(word) or job_sources.RESUME_WHY.get(word)
    text = known or _why(word)
    return text[:1].replace("i", "İ").upper() + text[1:]


def _stands(folder):
    """Something has this name; only "not there" is no."""
    try:
        Path(folder).lstat()
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return True


class WorkStarts:
    """AC2WIRE1: Kalanlar "Başlat" -> intake child -> plan card -> approve child -> queue -> work run.
    Everything waits in memory only: after a restart nothing starts by itself. A row whose card or question waits for him has
    an empty file start_waits/<row id>, so the next run can say that it is gone. For an approved run that waits for the real run
    that file holds which yes it was: "Başlat" asks the ledger about it again. No public call raises."""

    def __init__(self, runs, folder, db, boot, usage, *, wall, clock, cards, redact, spawn=local_service.start_owned,
                 sense=n6_sensors.sense, every=PUMP_S, commands=None, command_every=COMMAND_POLL_S,
                 roots=None, programs=_live_programs, trial_passed=False, out_root=None):
        self._folder, self._db, self._boot, self._usage = Path(folder), str(db), boot, usage  # usage: (status_path, ledger_path)
        self._wall, self._clock, self._redact, self._sense, self._every = wall, clock, redact, sense, every
        self._spawn_child = spawn
        self._lock, self._shown_lock, self._halt = threading.Lock(), threading.Lock(), threading.Event()
        self._talker = None  # the child of the dialog's last turn
        self._phone_lock = threading.Lock()  # held for one whole phone decision
        self._press = threading.local()  # .still on the thread that decides a phone press: is the phone switch on now?
        self._switches = {}  # switch file -> child (None before its start) of every phone decision that may run now (under _lock)
        self._stopped = set()  # switch files that could not be set off: their child was ended instead (under _lock)
        self._pc_only = set()  # runs whose plan text fits a card only unmarked: no phone card for them (under _lock)
        self._closed, self._busy, self._tapping, self._open, self._seq = False, set(), set(), set(), 0
        self._procs, self._threads, self._titles, self._since, self._shown = [], [], {}, {}, ()
        self._asked = {}  # card id -> (run, plan hash, wall time its card ends): what a rejection is recorded for
        self._kept = {}  # row id -> its approved run that did not start: the next "Başlat" queues that run, with no new plan or card
        self._unsure = {}  # row id -> (run, plan hash) whose yes may stand in the ledger though no answer said so: asked again
        self._talk = None  # the one open dialog of a row without a brief
        self._lapsed = False  # V2DIALOGTEXT1: a question ran out of time and the next text has not been told so yet
        self._freed = []  # V2RESTARTKEEP1: held texts that were another subject, until the service takes them for the chat
        self._doubted = None  # the dialog whose DOUBT_ASK was said last
        self._mark_lock, self._dialogs = threading.Lock(), set()  # taken before _lock, never inside it; the rows in a dialog
        self._texts = {}  # run -> the text of its plan card, for a fresh card of the same plan
        self._rows = {}  # card id -> the row of a card that is shown and open: what the phone may see
        self._ok_since, self._held = None, False  # only _memory uses them, under the queue's lock
        self._ui = None  # (say, show_card, changed, row_text) of the service
        self._commands, self._command_every = commands, command_every  # CARDSHELL1: None = no command card at all
        self._command_row = None  # the open command card as it was shown
        # AC7ACCEPT2: a finished run waits for his yes; the page of its delivery is kept in out_root, where "Aç" reads
        self._out_root, self._accepts = out_root, job_sources.Accepts(self._folder)
        self._results = {}  # run -> what the ledger says of a result that waits for his answer or its delivery
        self._answers = {}  # accept card id -> (run, ref hash, wall time its card ends)
        self._stuck = {}  # VZPACK1: stuck card id -> (run, plan hash, wall time its card ends)
        self._said_more = {}  # stuck card id -> the sentence he wrote with "bir daha dene"
        self._halted = {}  # run that stands at a stuck step -> the words of its question
        self._ask_lock = threading.Lock()  # one question per run: look and create are one step
        self._answering = {}  # run -> the words of its stuck question, from the step that closes the card until the run was told
        self._unread = None  # a mark while the last scan of the waiting results failed; None: the facts are those of the ledger
        self._resumed, self._later = {}, set()  # run -> how often its end was started again; runs that wait for another run's end
        store, card_api, check_tap = cards
        self._store = store  # asked to take a decision back when its ledger write did not happen
        self._flow = card_flow.CardFlow(store=store, card_api=card_api, check_tap=check_tap, write_row=self._show,
                                        actions={"plan": self._approve, job_sources.accept_card.KIND: self._accepts.approve,
                                                 STUCK_KIND: self._stuck_ok,
                                                 **({} if commands is None else {card_command.KIND: self._command})}, clock=wall,
                                        random_bytes=_random_bytes, ttl=CARD_TTL_S)
        # VXMARK1: with folders for real runs an approved plan waits here for his click; None = it is queued at once, as ever
        self._runs, self._roots, self._programs = runs, roots, programs
        self._live = None if roots is None else roots()  # None, the word of a bad folder, or the three folders
        # VYSIZE1: the sizes a click may start, fixed for the life of this service; only the plain True opens the other two
        self._go_sizes = ("small", "medium", "large") if trial_passed is True else ("small",)
        self._yes = {}  # row id -> what its file in start_waits keeps of an approved run that did not start
        self._used = {}  # run -> the yes its start under way has taken out of _yes
        self._sizes = {}  # run -> (plan hash, size word), as read before its project folder existed
        self._facts = {}  # approved run -> plan_hash, size and what the question names (job_sources.INTAKE_MORE)
        self._waits = {}  # approved run that waits for the click -> why its last click started nothing, or ""
        self._clicked = {}  # run -> its row's sentence; claimed by one click, given back only when nothing happened
        self._offers = {}  # run -> the question of its button; no entry = no button
        self._cut = set()  # VZPACK1: the waiting runs that a restart cut: their button is "Devam et"
        self._folders = {}  # approved run -> the project folder its brief names, or None
        self._began = {}  # run -> its job id, written by the start under the queue's lock
        self._queue = one_queue(runs, self._gate, self._memory, self._titles, self._began, self._may)  # no callback touches the queue
        self.can_start = type(self._queue) is work_queue.WorkQueue
        if callable(getattr(runs, "own_rows", None)):  # LIVEROWS1: one job, one row; asked from a window's thread, so no lock
            runs.own_rows(lambda key: any(job_sources.run_job_prefix(run) == key for run in tuple(self._waits)))
        if type(self._live) is tuple:
            runs.on_end(self._run_ended)

    def bind(self, say, show_card, changed, row_text):
        self._ui = (say, show_card, changed, row_text)
        gone, waited, lapsed, said = [], {}, [], set()  # said: the runs a line of this start is about
        marks = self._marks()
        for item_id in marks:  # read before anything of this run can wait
            rec = job_sources.waiting_yes(self._folder / "start_waits" / item_id)
            if rec is None:
                gone.append(item_id)
            elif self._live is None:  # nothing approved can start here: its file stays for a service that has the folders
                self._yes[item_id] = rec
            elif self._wall() >= int(rec["until"]):
                lapsed.append(item_id)
                said.add(rec["run"])
            else:  # nothing waits again by itself: "Başlat" asks the ledger for this yes, as for one whose answer was lost
                self._yes[item_id] = rec
                self._unsure[item_id] = (rec["run"], rec["plan_hash"])
                self._sizes[rec["run"]] = (rec["plan_hash"], rec["size"])
                if not rec["told"]:
                    waited[item_id] = rec
                    said.add(rec["run"])
        if gone:
            self._spawn(self._tell_gone, gone)
        if waited:
            self._spawn(self._tell_gone, waited, _waited_line)
        if lapsed:
            self._spawn(self._tell_gone, lapsed, _lapsed_line)
        cut = {}  # DAYKEEP1: row id -> how many of its runs were cut; a closed card of the same row says nothing about them
        for run in dict.fromkeys(getattr(self._runs, "cut", ())):
            if _is_item(run[5:21]) and run not in said:
                cut[run[5:21]] = cut.get(run[5:21], 0) + 1
        if cut:
            self._spawn(self._tell_gone, cut, _cut_line if self._live is None else _cut_live_line)
        if self._spawn(self._pumps) is not None:
            self.can_start = False  # without the pump a queued run would wait for ever
        if self._commands is not None:
            self._spawn(self._commands_loop)
        if type(self._live) is tuple:
            self._spawn(self._results_read)  # the cards that were open before the restart
            self._spawn(self._cuts_read)

    # -- called by the service; none of these waits for a child ------------------------------------------------

    def start(self, item_id, title):
        """None when an intake or the dialog of a row without a brief began for this Kalanlar row, or its approved run goes to the queue again, or the
        ledger is asked whether its yes was taken; else Refused."""
        if not self.can_start:
            return job_sources.Refused("not_available")
        if not _is_item(item_id) or type(title) is not str:
            return job_sources.Refused("bad_item")
        brief = self._folder / "work_briefs" / f"{item_id}.json"
        try:
            ask = item_id not in self._kept and item_id not in self._unsure and not brief.is_file()
            if ask and (brief.exists() or brief.is_symlink()):  # something that is no file has its name: no brief could go there
                return job_sources.Refused("no_brief")
        except (OSError, ValueError):
            return job_sources.Refused("no_brief")
        with self._lock:
            if self._closed:
                return job_sources.Refused("closed")
            ended = next((run for run in self._results if run[5:21] == item_id), None)  # its result waits: no new plan
            ask = ask and ended is None
            if ended is not None and self._result_asked(ended):
                return job_sources.Refused("busy")
            halted = next((run for run in self._halted if run[5:21] == item_id), None)  # VZPACK1: its question again, no new plan
            ask = ask and halted is None
            if halted is not None and self._stuck_asked(halted):
                return job_sources.Refused("waiting")
            if ask and self._talk is not None:
                return job_sources.Refused("dialog")  # two open questions: nobody could say which one "evet" answers
            if item_id in self._busy or any(run[5:21] == item_id for run in self._answering) or self._still_asked(f"item-{item_id}"):
                return job_sources.Refused("busy")
            held = None if halted is not None else next(
                (run for run in self._waits if run[5:21] == item_id), None)  # VXMARK1: approved, its own row has the button
            if held is not None:
                return job_sources.Refused("expired" if self._no_go(held) == _GO_EXPIRED else "waiting")
            if len(self._busy) >= MAX_INTAKES:
                return job_sources.Refused("full")
            self._busy.add(item_id)
            self._titles[f"item-{item_id}"] = " ".join(title.split())[:80] or "İş"
            kept, unsure = self._kept.pop(item_id, None), self._unsure.get(item_id)
            talk = self._talk = _Talk() if ask else self._talk
            lapsed = self._lapsed
            self._lapsed = self._lapsed and not ask  # a new dialog is open: the old one is no longer what a text could mean
        if ended is not None:
            no = self._spawn(self._result_again, item_id, ended)
        elif halted is not None:
            no = self._spawn(self._stuck_again, item_id, halted)
        elif ask:
            no = self._spawn(self._dialog, item_id, brief, talk, title)
        elif kept is not None:
            no = self._spawn(self._again, item_id, kept)
        elif unsure is not None:
            no = self._spawn(self._check, item_id, str(brief), *unsure)
        else:
            no = self._spawn(self._intake, item_id, str(brief))
        if no is not None:  # no thread runs: the row is as it was before the press
            with self._lock:
                self._busy.discard(item_id)
                if ask:
                    self._talk, self._lapsed = None, lapsed
                if kept is not None:
                    self._kept[item_id] = kept
        return no

    def answer(self, text, word, screen):
        """What the open dialog does with a message typed at this computer: None (not for it), "taken", "wait" (a turn runs:
        its question was not seen yet), "screened" (never sent to a model) or "held" (DOUBT_ASK was said: it goes nowhere until
        that is answered; released() then has it when it was another subject). word: only a yes, a no or a cancel is offered."""
        if type(text) is not str or not callable(screen):
            return None
        stuck = None if word else self.answer_stuck(text, screen)
        if stuck is not None:
            return stuck
        yes, stop = clarify.parse_yes_no(text), clarify.parse_cancel(text)
        note = self._taken(text, word, screen, yes, stop)
        if note in (DOUBT_ASK, LAPSED_NOTE):  # said here, before the next text can come, and outside the lock of this class
            said = self._tell(0, note)
            with self._lock:
                if note == DOUBT_ASK:  # False: the row was added and he finds it when he pages on, so the text stays held
                    if said is not None or not any(held is text for held in self._doubted.doubts):
                        return "held"  # not there: its dialog just ended and said that this text is lost
                    self._doubted.doubts = [held for held in self._doubted.doubts if held is not text]  # no row that is known of:
                    self._doubted.asked = True  # the text goes to the chat; the next yes or no may still mean that question
                elif said is not True:  # it is still owed, unless a new dialog is what a text means now
                    self._lapsed = self._talk is None and not self._closed
            return None
        return note

    def released(self):
        """V2RESTARTKEEP1: a held text he said is no answer, given out once for the chat; else None."""
        with self._lock:
            return self._freed.pop(0) if self._freed else None

    def _taken(self, text, word, screen, yes, stop):
        """answer() under the lock; DOUBT_ASK or LAPSED_NOTE: not taken, and this line is to be said."""
        with self._lock:
            talk = self._talk
            if self._closed:
                return None
            if talk is None:  # V2DIALOGTEXT1 F9: the question ended while nobody was there; he is told once, on this text
                lapsed, self._lapsed = self._lapsed, False
                return LAPSED_NOTE if lapsed else None
            if talk.stage is not None and self._clock() - talk.began > ANSWER_WAIT_S:  # the time ran out before the poll saw it
                self._talk = talk.stage = None
                talk.ready.set()
                return LAPSED_NOTE
            asks = yes is not None and not stop and talk.stage != "ask" and "?" in text.translate(_MARKS)  # "evet?": no yes
            if word and (yes is None or asks) and not stop:
                return None
            if talk.stage is None:
                return "wait"
            if talk.stage == "ask" and yes is None and not stop:  # another subject: it goes to the chat and starts nothing
                self._talk = talk.stage = None
                talk.ready.set()
                return None
            again = False
            if talk.doubts and yes is not None and not asks and not stop:  # the answer to the oldest DOUBT_ASK, never to
                held = talk.doubts.pop(0)  # the read-back: while a text is held, an "evet" approves nothing
                if yes == "no":
                    self._freed.append(held)
                    return "taken"  # it was another subject: the question stays open
                text, yes = held, None
                # V2DIALOGTEXT1FIX2: the dialog would read a held "evet?" as the yes to the read-back; it never gets it
                again = talk.stage == "readback" and clarify.parse_yes_no(held) == "yes"
            elif talk.asked and yes is not None and not asks and not stop:
                talk.asked = False
                if talk.stage == "readback" and yes == "yes":  # to which of the two questions, nobody knows: only a new one approves
                    yes, again = None, True
            elif (yes is None or asks) and not stop:  # V2DIALOGTEXT1 F4: questions and read-back take only what is meant for them
                kind = "doubt" if asks else _subject(text)
                if kind == "other":
                    return None
                if kind == "doubt" and not (talk.stage == "questions" and not asks and _listed(text)):
                    talk.doubts.append(text)  # another text never answers or replaces it
                    self._doubted = talk
                    return DOUBT_ASK
            if screen(text) is not True:
                if talk.stage == "readback":  # it was meant to change the shown brief: a later "evet" must not approve that one
                    self._talk = talk.stage = talk.mark = None
                    talk.ready.set()
                return "screened"
            talk.approves = talk.stage == "readback" and yes == "yes" and talk.mark is not None
            talk.ends = bool(stop) or (talk.stage == "ask" and yes == "no")
            talk.stage, talk.said, talk.again = None, text, again
            talk.ready.set()
            return "taken"

    def tap(self, card_id, choice):
        """None when the tap of an open card is being handled, else Refused. The service takes taps from this PC only."""
        seq = self._reserve(card_id, choice)
        if type(seq) is not int:
            return seq
        no = self._spawn(self._tap, card_id, choice, seq)
        if no is not None:  # the card stays open
            with self._lock:
                self._tapping.discard(card_id)
        return no

    def phone_tap(self, request, title_of, still):
        """PHONETOGGLE1: None when the phone may not make this press; else the card is reserved and go(answer) is returned.
        go decides on a thread of its own, one press at a time, then calls answer((verdict, title, False)), or
        answer(None) when it was no decision. title_of(card_id): the title of a card the phone may decide now, else
        None; it is asked at the press and again right before the decision, and it reads the phone switch last.
        still(): the switch alone, read once more right before the child that writes the answer to the ledger."""
        if type(request) is not dict:
            return None
        origin, card_id, choice = request.get("origin"), request.get("card_id"), request.get("choice")
        if type(origin) is not str or origin != "phone" or type(card_id) is not str:
            return None
        if card_id in self._stuck:  # VZPACK1: a stuck step is answered at the PC only
            return None
        if _phone_title(title_of, card_id) is None:
            return None
        if self._reserve(card_id, choice, take=False) is not None:
            return None
        # the card is reserved only when its turn comes (under the phone lock): a queued press keeps no card from the PC
        return lambda answer: self._phone_go(card_id, choice, title_of, still, answer)

    def _phone_go(self, card_id, choice, title_of, still, answer):
        if self._spawn(self._phone_decide, card_id, choice, title_of, still, answer) is not None:
            answer(None)  # no thread to be had: nothing was decided

    def _phone_decide(self, card_id, choice, title_of, still, answer):
        verdict = title = None
        off = []

        def on():
            if still() is not True:
                off.append(True)
            return not off
        self._press.still = on  # this thread ends with the press
        try:
            with self._phone_lock:
                # asked again: while this press waited the switch may have gone off, the card closed or the host stopped
                title = _phone_title(title_of, card_id)  # the switch is read last in there: no wait from here to the tap
                # reserved only now, when its turn has come: a press that waits for the lock keeps no card from the PC
                seq = None if title is None or self._halt.is_set() else self._reserve(card_id, choice)
                if type(seq) is int:  # else closed, gone, or the PC decides this card right now: nothing was decided
                    verdict = self._tap(card_id, choice, seq, "telegram").verdict
        except Exception:  # noqa: BLE001 - nobody knows what was done: the flow keeps the card used, the phone hears no decision
            verdict = None
        saved = not off and not getattr(self._press, "unsaved", True)  # the phone hears only what the ledger holds
        answer((verdict, title, False) if verdict in ("approved", "rejected") and saved else None)

    def _reserve(self, card_id, choice, take=True):
        """The tap number once this card is taken for one tap, else Refused: PC and phone meet here.
        take=False only asks: None when the card could be taken now."""
        if type(card_id) is not str or type(choice) is not str or choice not in ("approve", "reject"):
            return job_sources.Refused("bad_tap")
        with self._lock:
            if self._closed:
                return job_sources.Refused("closed")
            if card_id not in self._open:
                return job_sources.Refused("unknown card")
            if card_id in self._tapping:
                return job_sources.Refused("busy")
            if not take:
                return None
            self._tapping.add(card_id)
            self._seq += 1
            return self._seq

    def go(self, run_id):
        """His click on "Gerçekten çalıştır", taken from this PC's own window only (the service checks that): None when this one
        approved run is being started for real, else Refused. A run is claimed here before anything is asked or written."""
        if type(run_id) is not str:
            return job_sources.Refused("not_offered")
        at = self._wall()  # the moment of the click: the wall time of the run counts from it
        with self._lock:
            if self._closed:
                return job_sources.Refused("closed")
            if run_id in self._clicked:
                return job_sources.Refused("going")
            if run_id not in self._waits and self._runs.lives(run_id):  # OWNWIN1: the first click's child is at work
                return job_sources.Refused("running")
            if run_id not in self._waits or self._no_go(run_id) is not None:
                return job_sources.Refused("not_offered")
            cut = run_id in self._cut
            self._clicked[run_id] = _CUT_NOW if cut else _GO_NOW
        no = self._spawn(self._go_on if cut else self._go, run_id, at)
        if no is not None:
            with self._lock:
                self._clicked.pop(run_id, None)
        return no

    def offers(self):
        """{run id: the question before its real run} of the rows whose button may stand; takes no lock, like waiting()."""
        return self._offers

    def cancel(self, run_id):
        """Take this one waiting run out of the queue and say so: None, or Refused when it waits no more. Its approval is kept."""
        with self._lock:
            held, over = type(run_id) is str and run_id in self._waits and self._clicked.get(run_id) not in (_GO_NOW, _CUT_NOW), False
            cut = held and run_id in self._cut  # VZPACK1: it only leaves the list; the ledger keeps the run where it stands
            gone = cut and not self._runs.lives(run_id)
            if gone:
                self._leave(run_id)
            spent = held and not cut and run_id in self._clicked  # its click raised: the claim stays for ever, the row and the mark need not
            if held and not spent and not cut:
                over = self._no_go(run_id) == _GO_EXPIRED
                del self._waits[run_id]
        if gone:
            self._refresh()
            self._tell(0, f"“{self._name(run_id)}” listeden çıkarıldı; kaldığı yerde duruyor.")
            self._tell(2)
            return None
        if spent and self._give_up(run_id):
            return None
        no = None if held and not spent and not cut else self._queue.cancel(run_id)
        if no is not None:
            self._tell(0, "Bu iş artık sırada değil; sıradan çıkarılmadı.")
            return job_sources.Refused(_reason(no))
        if self._live is not None:
            self._runs.drop_trial(run_id)  # the next "Başlat" waits for a new click
            self._yes_now(run_id)  # he took it out himself: no restart names it
        if not over:  # a yes that ran out is worth nothing more
            self._keep(run_id)
        self._refresh()
        self._tell(0, f"“{self._name(run_id)}” sıradan çıkarıldı; hiç başlamadı.")
        self._tell(2)
        return None

    def _give_up(self, run):
        """Close the row of a run whose click raised, and drop its mark: True when that is done, False when its child lives."""
        self._queue.cancel(run)  # takes the queue's lock: from here on the run lives or will never start
        with self._lock:
            gone = not self._runs.lives(run) and self._waits.pop(run, None) is not None
        if gone:
            self._runs.drop_trial(run)
            self._refresh()
            self._tell(0, f"“{self._name(run)}” sıradan çıkarıldı.")
            self._tell(2)
        return gone

    def running(self, run_id):
        """The job id of a run this queue started, else None: what a stop asks for when cancel said the run waits no more.
        HOSTPACK1: None too for a run whose click raised: its own row stays (VXMARK1), and the job has a row of its own."""
        if type(run_id) is not str:
            return None
        with self._lock:
            if run_id in self._waits:
                return None
        got = self._began.get(run_id)
        return got if type(got) is str else None

    def waiting(self):
        """((run id, title with the reason, waiting since), ...) of the last pump; takes no lock, so a redraw never waits for a start."""
        return self._shown

    def close(self):
        """Nothing starts after this; the intake children are killed. True when every thread ended."""
        with self._lock:
            self._closed = True
            self._halt.set()
            procs, threads = list(self._procs), list(self._threads)
        for proc in procs:
            _quiet(proc.close)
        if self._commands is not None:
            _quiet(self._commands.close)
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(5.0)
        return not any(t.is_alive() for t in threads)

    # -- worker threads ----------------------------------------------------------------------------------------

    def _spawn(self, target, *args):
        """None when the thread runs, else Refused; the caller then takes its marks back."""
        thread = threading.Thread(target=target, args=args, name="work-starts", daemon=True)
        with self._lock:
            if self._closed:
                return job_sources.Refused("closed")
            try:
                thread.start()  # under the lock: close() never sees a thread that has not started
            except Exception:  # noqa: BLE001 - no room for a thread
                return job_sources.Refused("not_available")
            self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        return None

    def _tell(self, part, *args):
        """One call into the service; nothing is said once closed."""
        try:
            return None if self._ui is None or self._halt.is_set() else self._ui[part](*args)
        except Exception:  # noqa: BLE001
            return None

    def _dialog(self, item_id, brief, talk, work):
        """The dialog of a row without a brief, then its intake. This thread is the only writer of the conversation."""
        with self._lock:
            self._dialogs.add(item_id)
        self._keep_mark(item_id)
        try:
            self._talk_through(item_id, brief, talk, work)
        finally:  # after the intake: an approved brief whose card is not up yet waits too
            with self._lock:
                self._dialogs.discard(item_id)
            self._keep_mark(item_id)

    def _talk_through(self, item_id, brief, talk, work):
        why = "failed"
        try:
            why = self._turns(item_id, brief, talk, work)
        finally:
            with self._lock:
                if self._talk is talk:
                    self._talk = None
                if why is not None:
                    self._busy.discard(item_id)
                left, talk.doubts = talk.doubts, []
            if left:
                self._tell(0, HELD_LOST)
            if why:
                self._tell(0, f"“{self._titles[f'item-{item_id}']}” başlatılamadı: {_why(why)}.")
        self._intake(item_id, str(brief)) if why is None else None

    def _marks(self):
        """The rows whose card or question waited when the last run ended, sorted; [] when that cannot be read."""
        try:
            return sorted(p.name for p in (self._folder / "start_waits").iterdir() if _is_item(p.name) and p.is_file())
        except (OSError, ValueError):  # not there, or unreadable: then the files stay for the next start
            return []

    def _keep_mark(self, item_id):
        """Make the file of this row say whether something of it waits for him now. A closed service changes no file: what
        waited when it ended is what the next one names. A file that cannot be written costs only that line."""
        with self._mark_lock:
            with self._lock:
                if self._closed or item_id in self._yes:  # the file of a kept yes is _yes_now's
                    return
                waits = item_id in self._dialogs or any(
                    card in self._open and asked[0][5:21] == item_id for card, asked in self._asked.items())
            mark = self._folder / "start_waits" / item_id
            try:
                if waits:
                    mark.parent.mkdir(parents=True, exist_ok=True)
                    mark.touch()
                else:
                    mark.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass

    def _yes_now(self, run, rec=None, was=None):
        """The file of this run's row keeps rec, or no yes any more; was: only when the row still has that one. Also when closed:
        a run that started leaves no yes behind."""
        item_id = run[5:21]
        path = self._folder / "start_waits" / item_id
        with self._mark_lock:
            with self._lock:
                if was is not None and self._yes.get(item_id) is not was:
                    return
                if rec is not None:
                    self._yes[item_id] = rec
                elif self._yes.pop(item_id, None) is None:
                    return
            if rec is not None:
                return job_sources.keep_yes(path, rec)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        self._keep_mark(item_id)  # a card of this row may wait

    def _tell_gone(self, gone, line=_gone_line):
        """V2RESTARTKEEP1: one line for all rows of _marks, tried once: each failed try would add another row to the chat.
        Not shown: the files stay, and the next start says it. gone: the row ids; for _waited_line with the record of each,
        for the lines about cut runs with their number."""
        cut = line in (_cut_line, _cut_live_line)
        count = sum(gone.values()) if cut else len(gone)
        for _try in range(GONE_TRIES):
            texts = [(self._tell(3, item_id), gone[item_id] if cut else 1) for item_id in gone]
            known = [(" ".join(text.split())[:80], number) for text, number in texts if type(text) is str and text.strip()]
            if len(known) == len(gone) or self._halt.wait(self._every):  # once closed _tell says nothing more
                break
        if self._tell(0, line(known, count)) is True and not cut:  # the file of a cut run's row belongs to another line
            for item_id in gone:
                if line is _waited_line:  # the yes stays for "Başlat", the line is said once
                    self._yes_now(gone[item_id]["run"], {**gone[item_id], "told": True}, gone[item_id])
                else:
                    self._keep_mark(item_id)  # stays when this run asks the row again

    def _turns(self, item_id, brief, talk, work):
        """None: the approved brief is in its file. "": it ended and that was said. Else the reason it ended."""
        box = job_sources.row_dialog(self._db, self._folder, item_id, self._boot, self._dialog_child, INTAKE_WAIT_S)
        name, text, turn = f"start-{item_id}-{_random_bytes(8).hex()}", _FIRST + work, 0
        while box is not None:
            turn += 1
            if talk.approves and self._mark(item_id, talk.mark[2]) != talk.mark:
                return "" if self._halt.is_set() else "row_changed"
            got = box.turn(name, text, turn)
            if self._halt.is_set():
                return ""
            if type(got) is not contract_dialog.Answer:
                return "dialog_timeout" if got.code == "timeout" else got.code
            if talk.approves and job_sources.saved_brief_hash(brief) == talk.mark[2]:  # not just any brief file
                return None if self._mark(item_id, talk.mark[2]) == talk.mark else "row_changed"
            if talk.approves and got.brief_hash is None:
                return "not_saved"
            if got.reply is None:
                return "not_project"
            left_out = [e.check.strip() for e in got.examples if e.manual and e.check.strip()]  # saved, yet not in the reply
            asked = "\n- Elle kontrol notu: ".join([got.reply, *left_out])
            row = f"“{self._titles[f'item-{item_id}']}”\n{asked}"
            if got.brief_hash is not None and len(row) > net_server.port.MAX_TEXT_CHARS:
                return "too_long"  # the window would cut it: never ask for an "evet" to a part of the text
            if got.brief_hash is not None and net_server.port.clean(asked) != asked:
                return "hidden_char"  # the window would show another text than the one that is saved
            if not self._said(row):
                return "not_said"  # a question nobody saw is never answered
            if talk.ends:
                return ""
            if got.brief_hash is not None and box.shown(name, got.brief_hash) is not True:
                return "not_offered"
            talk.mark = job_sources.start_mark(item_id, work, got.brief_hash)  # None unless this is a read-back
            stage = "readback" if got.brief_hash else "ask" if got.reply == clarify.CONFIRM_PROMPT else "questions"
            text = self._answered(talk, stage)
            while text is not None and talk.again:  # a held yes was confirmed: he sees the read-back again, only a new
                if not self._said(row):  # "evet" approves it
                    return "not_said"
                text = self._answered(talk, stage)
            if text is None:
                return "no_answer"
        return "no_work_dir"

    def _answered(self, talk, stage):
        """The next message for the open question; None when it was closed or nobody answered in time."""
        with self._lock:
            talk.ready.clear()
            talk.said, talk.stage, talk.began = None, stage, self._clock()
        while not talk.ready.wait(0.1):
            with self._lock:  # an answer and the end of the time cannot both win
                if talk.stage is not None and (self._halt.is_set() or self._clock() - talk.began > ANSWER_WAIT_S):
                    self._lapsed = not self._halt.is_set()  # the time ran out (a night of sleep): the next text is told so
                    self._talk = talk.stage = None
                    return None
        return talk.said

    def _mark(self, item_id, brief_hash):
        """The mark of a brief with the text the row has now; None when the row is gone."""
        return job_sources.start_mark(item_id, self._tell(3, item_id), brief_hash)

    def _said(self, text):
        """True only when the window shows the text."""
        try:
            return self._ui is not None and not self._halt.is_set() and self._ui[0](text) is True
        except Exception:  # noqa: BLE001
            return False

    def _dialog_child(self, argv):
        with self._lock:  # close() cannot miss a child that is being started
            if self._closed:
                raise OSError("closed")
            proc = self._spawn_child(argv)
            if not callable(proc.alive) or not callable(proc.close):
                raise OSError("no child")
            self._procs = [p for p in self._procs if p is not self._talker] + [proc]  # the turn before has ended
            self._talker = proc
            return proc

    def _child(self, mode, *extra):
        """The facts of one intake child's report, or a reason string."""
        return self._report(mode, job_sources.read_intake_report, job_sources.INTAKE_CODE, "--mode", mode, "--db", self._db,
                            "--boot", self._boot, *extra)

    def _contract(self, run, plan_hash, brief):
        """The contract text of the plan for its card, or None: then no card is shown."""
        got = self._report("text", job_sources.read_card_text, job_sources.DIALOG_CODE, "--text-of", run, "--plan-hash", plan_hash,
                           "--db", self._db, "--brief", brief)
        return got["text"] if type(got) is dict and (got["run"], got["plan_hash"]) == (run, plan_hash) else None

    def _report(self, mode, read, code, *extra):
        report = self._folder / "work_intake" / f"{mode}-{_random_bytes(8).hex()}.json"
        argv = [sys.executable, "-I", "-c", code, *extra, "--report", str(report)]
        still = getattr(self._press, "still", None) if mode in ("approve", "reject") else None  # None: the PC needs no switch
        # A phone decision: the child reads the switch itself, last before its ledger write. The switch lives in this
        # process, so its state is kept in a file for the child: "on" while it is on, emptied the moment it is seen off.
        switch = None if still is None else report.with_name(f"switch-{report.stem}.on")
        if switch is not None:
            argv += [PHONE_SWITCH_FLAG, str(switch)]
        proc = None
        try:
            with self._lock:  # close() cannot miss a child that is being started
                if self._closed:
                    if mode in ("approve", "reject"):
                        self._press.undone = True  # no child, nothing in the ledger: the stored answer is taken back
                    return "closed"
                try:
                    report.parent.mkdir(parents=True, exist_ok=True)
                    if switch is not None:
                        try:
                            switch.write_bytes(PHONE_ON)
                        except Exception:  # noqa: BLE001
                            self._press.undone = True  # no child, nothing in the ledger: the stored answer is taken back
                            return "spawn_failed"
                        self._switches[switch] = None  # from here on phone_off() empties it
                        if not still():
                            return "phone_off"  # read here, after every wait of the card flow: no child is started
                    proc = self._spawn_child(argv)  # None: this process cannot own a child
                    if not callable(proc.alive) or not callable(proc.close):
                        raise OSError("no child")
                except Exception:  # noqa: BLE001
                    if mode in ("approve", "reject"):
                        self._press.undone = True  # no child, nothing in the ledger: the stored answer is taken back
                    return "spawn_failed"
                self._procs.append(proc)
                if switch is not None:
                    self._switches[switch] = proc
            return self._await(proc, report, read, switch, still)
        finally:
            with self._lock:
                self._switches.pop(switch, None)
                self._stopped.discard(switch)
            _switch_off(switch)

    def phone_off(self):
        """The phone switch was set off: the switch file of every phone decision that runs is emptied before this
        returns, so a child that reads it from now on reads "off". A file is written "on" and the switch is read under
        the same lock, so a decision either saw the off itself or its file is emptied here. The poll in _await stays as
        the second guard; a ledger write that has begun is the limit. A file that can be neither emptied nor removed
        (another program holds it) would still read "on": the child of that decision is ended instead, the way close()
        ends a child, before this returns. When it left no report, its decision ends as "phone_ended": it may have
        written before it was ended, so the ledger is asked what stands."""
        with self._lock:
            held = [(path, proc) for path, proc in self._switches.items() if not _switch_off(path)]
            self._stopped.update(path for path, _proc in held)
        for _path, proc in held:
            if proc is not None:
                _quiet(proc.close)

    def _await(self, proc, report, read, switch, still):
        try:
            began = self._clock()
            while proc.alive():
                if switch is not None and not still() and not _switch_off(switch):  # the child reads this before it writes
                    with self._lock:
                        self._stopped.add(switch)
                    _quiet(proc.close)  # the file still reads "on": the child is ended instead
                if self._clock() - began > INTAKE_WAIT_S:
                    return "timeout"
                if self._halt.wait(0.1 if switch is None else PHONE_POLL_S):
                    return "closed"
            got = read(report)
            if got is None and switch is not None:
                if _said_phone_off(report):
                    return "phone_off"  # the child's own word: it wrote nothing
                with self._lock:
                    if switch in self._stopped:
                        return "phone_ended"  # ended by this process: only the ledger knows whether it had written
            return "no_report" if got is None else got  # a good report may be empty: nothing waits
        except Exception:  # noqa: BLE001
            return "no_report"
        finally:
            _quiet(proc.close)
            with self._lock:
                self._procs = [p for p in self._procs if p is not proc]
            _quiet(lambda: report.unlink(missing_ok=True))

    def _intake(self, item_id, brief):
        run = f"item-{item_id}"
        try:
            got = self._child("intake", "--item", item_id, "--brief", brief)
            why = got["end"] if type(got) is dict else got
            if why == "already_taken":  # its run may wait for its card since before a restart: the same card again, no new plan
                got = self._child("show", "--item", item_id, "--brief", brief)
                why = got["end"] if type(got) is dict else got
            if why == "awaiting_approval":
                why = "no_report"
                if got["run"] == run or got["run"].startswith(run + "-"):  # a run of this row, never another's
                    title = self._titles[got["run"]] = self._titles[run]
                    text = self._contract(got["run"], got["plan_hash"], brief)
                    if text is None:
                        why = "no_text"
                    else:
                        self._sizes.setdefault(got["run"], (got["plan_hash"], got["plan_size"]))  # the first reading stands
                        # made once, in the form that may leave: the PC and the phone show and bind this same text
                        given = f"{title}\nİş boyu: {_SIZE[got['plan_size']]}\n\n{text}"
                        self._texts[got["run"]] = talk_tg_wire.card_text(given)
                        made = self._flow.create("plan", self._texts[got["run"]], got["run"], got["plan_hash"])
                        if made.reason == "text too long to show" and self._texts[got["run"]] != given:
                            # the marked form is the longer one: the PC shows the given text, and the phone gets no card
                            with self._lock:
                                self._pc_only.add(got["run"])
                            self._texts[got["run"]] = given
                            made = self._flow.create("plan", given, got["run"], got["plan_hash"])
                        if made.verdict == "created":
                            return
                        why = "text too long to show" if made.reason == "text too long to show" else "not_shown"
            codes = got.get("refusals") if type(got) is dict and why == "plan_failed" else None
            first = codes[0] if type(codes) is list and codes else None
            more = _PLAN_WHY.get(first) if type(first) is str else None  # an unknown code: the plain line
            self._tell(0, f"“{self._titles[run]}” başlatılamadı: {_why(why)}{'' if more is None else f' ({more})'}.")
        finally:
            with self._lock:
                self._busy.discard(item_id)

    def _card(self, run, plan_hash):
        return self._flow.create("plan", self._texts[run], run, plan_hash).verdict == "created"

    def _tap(self, card_id, choice, seq, source="pc"):
        self._press.undone = self._press.unsaved = False  # this thread's press: stopped by the switch / not in the ledger
        result = self._answers.get(card_id)  # AC7ACCEPT2: (run, hash, until) of an accept card
        stuck, said, refused, got = self._stuck.get(card_id), None, False, None
        try:
            got = self._flow.tap({"card_id": card_id, "choice": choice, "source": source, "sequence": seq})
            if got.verdict == "refused":
                self._tell(0, f"Kart işlenemedi: {_why(got.reason)}.")
            elif got.verdict == "rejected" and card_id in self._asked and self._reject(*self._asked[card_id][:2]) is not True:
                self._press.unsaved = True
            elif got.verdict == "failed" and result is not None:
                self._tell(0, f"“{self._name(result[0])}” için yanıtın kaydedilemedi; “Başlat” kartı yeniden açar.")
            elif got.verdict == "failed" and stuck is not None:
                self._tell(0, f"“{self._name(stuck[0])}” için yanıtın kaydedilemedi; “Başlat” soruyu yeniden açar.")
            if self._press.undone:  # the store holds an answer the ledger never got: taken back, so the card store is true
                self._press.unsaved = True
                try:
                    back = self._store.take_back(card_id, self._wall())
                    kept = back.reason if back.verdict == "REFUSED" else None
                except Exception:  # noqa: BLE001
                    kept = "write_failed"
                if kept is not None:  # the card store still holds the answer: said, never silent
                    self._tell(0, f"Kart işlenemedi: {_why(kept)}.")
            if result is not None and got.verdict == "rejected":
                refused = self._result_refused(*result[:2])  # on disk before the card gives its place up
        finally:
            with self._lock:
                self._tapping.discard(card_id)
                said = self._said_more.pop(card_id, None)
                if card_id not in self._open:
                    self._asked.pop(card_id, None)
                    self._answers.pop(card_id, None)
                    self._stuck.pop(card_id, None)
                if stuck is not None and got is not None and got.verdict in ("approved", "rejected"):
                    self._answering[stuck[0]] = self._halted.pop(stuck[0], "")  # with the card: no press comes in between
        if result is not None and got.verdict == "approved":
            self._next(result[0])
        elif refused:
            self._resume(result[0])  # the child ends the run with his no and delivers nothing
        elif stuck is not None and got.verdict in ("approved", "rejected"):
            self._stuck_answer(stuck[0], got.verdict == "approved", said)
        return got

    def _show(self, row):
        """CardFlow's write_row: True only when the service shows the row. The phone needs "secret" (and "reply_to", which the
        service adds) to answer a card; a text the redactor flags, or one it cannot read, is secret. So is every command row:
        it stays on the PC, its later states too."""
        try:
            secret = self._redact(row["text"]).flagged is not False
        except Exception:  # noqa: BLE001
            secret = True
        pending = row["state"] == "PENDING"
        head = row["text"].split("\n", 2)  # "plan <run>", the plan hash, then the text (card_flow writes it so)
        command = card_command.ref_of(row["text"])
        accept = head[0].partition(" ")[0] == job_sources.accept_card.KIND
        stuck = head[0].partition(" ")[0] == STUCK_KIND
        if accept or stuck:
            secret = True  # a result is accepted, and a stuck step answered, at the PC only
        if command is not None:
            secret = True
            if self._commands is not None:
                self._commands.seen(command, row["card_id"], row["state"])  # before it is shown, like _open
        with self._lock:
            if pending and accept:
                self._answers[row["card_id"]] = (head[0].partition(" ")[2], head[1], self._wall() + CARD_TTL_S)
            elif pending and stuck:
                self._stuck[row["card_id"]] = (head[0].partition(" ")[2], head[1], self._wall() + CARD_TTL_S)
            elif pending and command is None:
                self._asked[row["card_id"]] = (head[0].partition(" ")[2], head[1], self._wall() + CARD_TTL_S)
            elif pending:
                self._command_row = row
            else:
                self._rows.pop(row["card_id"], None)
            (self._open.add if pending else self._open.discard)(row["card_id"])  # before it is shown: a tap may follow at once
        item_id = head[0].partition(" ")[2][5:21]
        if command is None and _is_item(item_id):
            self._keep_mark(item_id)
        own = {"own_only": True} if accept or stuck else {}  # AC7ACCEPT4: another paired window never sees the card of a result
        shown = self._tell(1, {**row, "secret": secret, **own}) is True
        if pending:
            with self._lock:
                if not shown:
                    self._open.discard(row["card_id"])
                    self._asked.pop(row["card_id"], None)
                    self._answers.pop(row["card_id"], None)
                    self._stuck.pop(row["card_id"], None)
                elif row["card_id"] in self._open and not accept and not stuck:  # not answered while it was being shown
                    self._rows[row["card_id"]] = {**row, "secret": secret}
            if not shown and command is None and _is_item(item_id):
                self._keep_mark(item_id)
        return shown

    def card_rows(self):
        """PHONETOGGLE1: copies of the rows of the cards that are shown and open now."""
        with self._lock:
            now = self._wall()  # a card past its end is no card for the phone: the store would refuse its press
            return [dict(row) for card_id, row in self._rows.items()
                    if card_id in self._asked and now < self._asked[card_id][2]
                    and self._asked[card_id][0] not in self._pc_only]

    # -- AC7ACCEPT2: the end of a run that waits for his yes ----------------------------------------------------

    def _name(self, run):
        return self._titles.get(run, "İş")

    def _result_asked(self, run):
        """Under _lock: an accept card of this run is open and has not ended, or its answer is being recorded."""
        now = self._wall()
        return any(asked == run and (card in self._tapping or card in self._open and now < until)
                   for card, (asked, _hash, until) in self._answers.items())

    def _run_ended(self, run, got):
        """Told by the runner after each child; its thread is not kept."""
        self._spawn(self._after_run, run, got)

    def _after_run(self, run, got):
        read = type(got) is not dict  # a child without a report asks for no scan
        with self._lock:
            owed = self._unread  # a scan that failed before this end
        try:
            if not read:
                read = self._ended(run, got) is not False
        finally:
            with self._lock:
                again = read and owed is not None and self._unread is owed
                later = sorted(self._later) if read and self._unread is None else []  # old facts start nothing
                self._later.difference_update(later)
            if again:
                self._results_read()  # a good one goes on with those of _later itself
            for other in later:
                self._next(other)

    def _ended(self, run, got):
        """Say how the child ended and ask for what it left open; False only when the results could not be read."""
        why = str(got.get("reason") or "")
        if got["end"] == "done":
            page = None if self._out_root is None else self._runs.delivered_page(run, got, self._out_root)
            if page is not None:
                self._tell(0, f"“{self._name(run)}” teslim edildi.", None, None, page)
            else:  # no page: a row with nothing to open
                self._tell(0, f"“{self._name(run)}” bitti; gösterilecek bir teslim özeti yok.")
        elif why.startswith(job_sources.LIVE + "needs_input: rejected"):
            return  # his no: the row of the job names the example
        elif why.startswith(job_sources.LIVE + "stuck_twice"):  # the run is over: nothing is left to ask, also with a "stuck"
            self._tell(0, f"“{self._name(run)}”: {job_sources.LIVE_WHY['stuck_twice']}.")
        elif "waiting" in got:
            return self._results_read(run, got["waiting"])
        elif why.startswith(job_sources.LIVE + "not_delivered"):
            return self._results_read(run)
        elif "stuck" in got:
            self._ask_stuck(run, job_sources.stuck_words(got["stuck"]))

    def _results_read(self, only=None, numbers=()):
        """Ask the ledger, with a child, which results wait, and go on with each (only: with this one). False: unread.

        The first good scan after a failed one also goes on with what the failed one left: the runs that were put
        off and those nobody was told of. One it does not name waits no more, unless the report is full."""
        with self._lock:
            owed, tried = self._unread, dict(self._resumed)
        got = self._report("waiting", job_sources.read_waiting_report, job_sources.WORK_CODE, *self._runs.waiting_args())
        read = type(got) is dict
        found, left = dict(got) if read else {}, {}
        with self._lock:
            if not read:
                self._unread = object()
            elif owed is not None and self._unread is owed:  # no newer scan failed meanwhile
                self._unread = None
                known = self._results if len(found) == job_sources.WAITING_CAP else {}
                left = {run: found.get(run, known.get(run))
                        for run in sorted(self._later | found.keys() - self._results.keys()) if run != only}
                self._later.clear()
        if only is not None:
            facts = found.get(only)
            found = left if facts is None else {only: facts, **left}
            if facts is None or not set(numbers) <= set(facts["numbers"]):
                found = left
                self._tell(0, f"“{self._name(only)}” sonucu sorulamadı: {_why(got if type(got) is str else 'no_report')}.")
        elif owed is not None:
            found = left
        for run, facts in found.items():
            with self._lock:
                if self._runs.lives(run) or self._resumed.get(run, 0) > tried.get(run, 0):
                    continue  # its child began after the question: these facts are old, and its end tells the new ones
                if facts is None:  # it waits no more
                    self._results.pop(run, None)
                else:
                    self._results[run] = facts
            self._next(run)
        return read

    def _next(self, run):
        """Show the next card of this result, or, when nothing is missing, let its child go on."""
        with self._lock:
            facts = self._results.get(run)
            if facts is None or self._result_asked(run):
                return
        card = None if facts["state"] == "integrating" else self._accepts.next_card(facts)
        if card is None:
            self._resume(run)
        elif type(card) is job_sources.Refused:
            self._tell(0, f"“{self._name(run)}” sonucu sorulamadı: {_why(_reason(card))}. “Başlat” yeniden dener.")
        elif (made := self._flow.create(card.kind, card.text, card.ref, card.ref_hash)).verdict != "created":
            self._tell(0, f"“{self._name(run)}” sonuç kartı gösterilemedi: {_why(made.reason)}. “Başlat” yeniden dener.")

    def _resume(self, run):
        """The one way on without his click: the child that only finishes. His answers are on disk, or the delivery is open."""
        with self._lock:
            facts, tried = self._results.get(run), self._resumed.get(run, 0)
            if facts is None:
                return
            if tried < RESULT_TRIES:
                self._resumed[run] = tried + 1
                self._results.pop(run)  # before the start: the end of this child may bring newer facts
                self._later.add(run)  # and this too: a child that ends while this one is refused is not missed
        if tried >= RESULT_TRIES:
            self._tell(0, f"“{self._name(run)}” bitirilemedi; “Başlat” yeniden dener.")
            return
        no = self._runs.finish(run, self._name(run), answered=facts["state"] == "accepting")
        word = None if type(no) is str else _reason(no)
        with self._lock:
            missed = run not in self._later
            if word in ("busy", "trial_taken"):
                self._resumed[run] = tried
            elif word is not None or run not in self._results:  # else this child ended already, and its end waits there
                self._later.discard(run)
            if word is not None:
                self._results.setdefault(run, facts)
        if word is None:
            self._tell(2)
            return
        if missed and word in ("busy", "trial_taken"):
            self._next(run)  # the child it had to wait for ended in between
            return
        self._tell(0, f"“{self._name(run)}” başka bir işin bitmesini bekliyor." if word in ("busy", "trial_taken") else
                   f"“{self._name(run)}” bitirilemedi: {_why(word)}. “Başlat” yeniden dener.")

    def _result_refused(self, run, ref_hash):
        """His no goes to the store: True when it is there."""
        said = self._accepts.reject(run, ref_hash)
        if said is None:
            self._tell(0, f"“{self._name(run)}” için yanıtın kaydedilemedi; “Başlat” kartı yeniden açar.")
            return False
        self._tell(0, f"“{self._name(run)}” teslim edilmeyecek. {said}.")
        return True

    def _result_again(self, item_id, run):
        """The "Başlat" of a row whose result waits: its card again, or its end again."""
        try:
            with self._lock:
                self._titles[run] = self._titles[f"item-{item_id}"]
                self._resumed.pop(run, None)
            self._next(run)
        finally:
            with self._lock:
                self._busy.discard(item_id)

    def _still_asked(self, run):
        """Under _lock: a card of this row is open and has not ended, or its answer is being recorded."""
        now = self._wall()
        return any((asked == run or asked.startswith(run + "-"))
                   and (card in self._tapping or card in self._open and now < until)
                   for card, (asked, _hash, until) in self._asked.items())

    def _reject(self, run, plan_hash):
        """Record the operator's No in the ledger, so that this row can start anew with a new plan."""
        got = self._child("reject", "--run", run, "--plan-hash", plan_hash)
        if got == "phone_ended":  # the child may have written the No before it was ended
            said = _checked(self._child("check", "--run", run, "--plan-hash", plan_hash), run, plan_hash)
            got = {"end": said, "run": run, "plan_hash": plan_hash} if said != "still_waiting" else "phone_off"
            self._press.undone = said == "approved"  # an earlier yes stands: this No is not in the ledger
        if got == "phone_off":
            self._press.undone = True
            self._reopen(run, plan_hash)
            return False
        if type(got) is not dict or got["end"] != "rejected" or got["run"] != run or got["plan_hash"] != plan_hash:
            why = got if type(got) is str else "no_report" if got["end"] == "rejected" else got["end"]
            if why in _REFUSED:
                self._press.undone = True  # the ledger said no: the stored answer is taken back
            self._tell(0, f"“{self._name(run)}” reddi kaydedilemedi: {_why(why)}.")
            return False
        with self._lock:
            self._unsure.pop(run[5:21], None)  # the No stands: the next "Başlat" makes a new plan
        if self._live is not None:
            self._runs.drop_trial(run)
        return True

    def _approve(self, run, plan_hash):
        """The plan card's action: True only when the ledger says this run is building this plan; then it is queued. When the
        child's answer is lost, the ledger itself is asked, once."""
        got = self._child("approve", "--run", run, "--plan-hash", plan_hash)
        if got == "phone_off":
            self._press.undone = True
            self._reopen(run, plan_hash)
            return False
        if type(got) is not dict or got["end"] != "building" or got["run"] != run or got["plan_hash"] != plan_hash:
            why = got if type(got) is str else "no_report" if got["end"] == "building" else got["end"]
            if why in _LOST or run[5:21] in self._unsure:
                said = self._ask(run, plan_hash, why)
                if said == "approved":
                    self._press.undone = False  # an earlier yes stands in the ledger: this answer is kept
                elif why in _REFUSED or why == "phone_ended" and said in ("still_waiting", "rejected"):
                    self._press.undone = True  # the ledger holds no yes: the stored answer is taken back
                return said == "approved"
            if why in _REFUSED:
                self._press.undone = True  # the ledger said no: the stored answer is taken back
            self._tell(0, f"“{self._name(run)}” onayı işlenemedi: {_why(why)}.")
            return False
        with self._lock:
            self._unsure.pop(run[5:21], None)
        self._ready(run, got)
        return True

    def _reopen(self, run, plan_hash):
        """The answer to this plan is not in the ledger. An answered card is closed for good, so the plan gets a fresh one."""
        title = self._name(run)
        if self._card(run, plan_hash):
            self._tell(0, f"“{title}” için yanıtın kaydedilmedi; plan kartı yeniden açıldı.")
        else:
            self._tell(0, f"“{title}” için yanıtın kaydedilmedi: {_why('not_shown')}. “Başlat” kartı yeniden açar.")

    def _ask(self, run, plan_hash, why=None):
        """Ask the ledger, with a child that only reads, whether the yes to this run and plan stands, and act on it: the run
        is queued, or its card is shown afresh, or nothing starts and the next "Başlat" asks again. What the ledger said.
        why: how the yes just given failed, when one was."""
        with self._lock:
            self._unsure[run[5:21]] = (run, plan_hash)
        got = self._child("check", "--run", run, "--plan-hash", plan_hash)
        said = _checked(got, run, plan_hash)
        title = self._name(run)
        refused = why is not None and (said == "rejected" or said == "still_waiting" and why not in _LOST)  # no lost answer
        if said in ("approved", "rejected") or refused:
            with self._lock:
                self._unsure.pop(run[5:21], None)  # before it is queued: this yes is used once
        if said in ("rejected", "still_waiting"):
            self._yes_now(run)  # the ledger has no such yes
        if said == "approved":
            self._ready(run, got)
        elif refused:
            self._tell(0, f"“{title}” onayı işlenemedi: {_why(why)}.")
        elif said == "still_waiting" and run in self._texts:
            self._reopen(run, plan_hash)
        elif said == "still_waiting":  # a yes kept over a restart: this process has no card to show again, _check asks for it
            with self._lock:
                self._unsure.pop(run[5:21], None)
            said = "no_card"
        elif said != "rejected":
            self._tell(0, f"“{title}” başlatılmadı: {_why('not_known')}. “Başlat” iş kaydına yeniden sorar.")
        return said

    def _check(self, item_id, brief, run, plan_hash):
        """The "Başlat" of a row whose yes may stand in the ledger."""
        said = None
        try:
            self._titles[run] = self._titles[f"item-{item_id}"]
            said = self._ask(run, plan_hash)
        finally:
            if said not in ("rejected", "no_card"):
                with self._lock:
                    self._busy.discard(item_id)
        if said in ("rejected", "no_card"):  # a new plan, or the card of the waiting one; _intake drops the busy mark
            self._intake(item_id, brief)

    def _again(self, item_id, run):
        """Queue the approved run of this row again: the ledger and the card are not asked a second time."""
        try:
            self._titles[run] = self._titles[f"item-{item_id}"]
            self._ready(run)
        finally:
            with self._lock:
                self._busy.discard(item_id)

    def _ready(self, run, got=None):
        """The approved run goes to the queue; with folders for real runs it waits for his click instead. got: the child's report
        of the yes, None for a run whose facts are known since then."""
        if self._live is None:
            return self._submit(run)
        if got is not None:
            plan_hash = got["plan_hash"]
            asked = self._report("go", job_sources.read_intake_report, job_sources.GO_CODE, "--run", run,
                                 "--plan-hash", plan_hash, "--db", self._db)  # a child: this process opens no ledger
            if type(asked) is not dict or (asked["end"], asked.get("run"), asked.get("plan_hash")) != ("approved", run, plan_hash):
                asked = {}
            folder = job_sources.brief_folder(self._folder / "work_briefs" / f"{run[5:21]}.json")
            with self._lock:
                self._folders[run] = folder
                known, size = self._sizes.get(run, (None, None))
                self._facts[run] = {"plan_hash": plan_hash, "size": size if known == plan_hash else None,
                                    **{name: asked[name] for name in job_sources.INTAKE_MORE if name in asked}}
        self._since[run] = int(self._wall())
        facts = self._facts[run]
        if "until" in facts:  # without it there is no button, and nothing to get back
            self._yes_now(run, {**{key: facts[key] for key in ("plan_hash", "size", "until")}, "run": run, "told": False})
        self._wait(run)
        if run in self._offers:
            self._tell(0, f"“{self._name(run)}” onaylandı; “Gerçekten çalıştır” ile başlar.")

    def _wait(self, run, note=""):
        """The run waits (again) for a click; note: why the last one started nothing."""
        with self._lock:
            self._waits[run] = note
        self._refresh()
        self._tell(2)

    def _no_go(self, run):
        """Why the row of this waiting run has no button, or None when it has one."""
        facts = self._facts.get(run, {})
        if run in self._clicked:
            return self._clicked[run]
        if run in self._cut:
            return None
        if "until" not in facts:
            return _GO_UNREAD
        if self._wall() >= int(facts["until"]):
            return _GO_EXPIRED
        if type(self._live) is not tuple:
            return job_sources.live_why(f"live: root_invalid: {self._live}")
        folder = self._folders.get(run)
        if folder is None:
            return _GO_UNREAD
        if _stands(folder):  # the child would refuse it (project_folder_taken), whatever its size
            return _GO_TAKEN
        if facts["size"] is None:
            return _GO_UNREAD
        if facts["size"] not in self._go_sizes:
            return _GO_LARGE
        return _GO_NO_FIX if facts["corrections"] == "0" else None

    def _not_ready(self):
        """What a real run needs and does not have now, as a sentence, or None: folders first, then the programs."""
        roots = self._roots()
        if type(roots) is not tuple:
            return job_sources.live_why(f"live: root_invalid: {roots}")
        word = self._programs()
        return None if word is None else job_sources.live_why(f"live: {word}")

    def _go(self, run, at):
        """The claimed click of the moment at: check, write the one mark, queue the run. The claim stays when the writing or queueing raises."""
        try:
            note = self._not_ready()
        except Exception:  # noqa: BLE001 - nothing was written yet
            note = job_sources.LIVE_OTHER
        if note is None:
            try:
                no = self._runs.open_trial(run, self._facts[run]["plan_hash"], self._facts[run]["size"],
                                           datetime.fromtimestamp(at, timezone.utc))
                if no is None:
                    with self._lock:
                        self._waits.pop(run, None)
                    self._submit(run)
                else:
                    note = _GO_WHY.get(_reason(no), _GO_NOT_WRITTEN)
            except Exception:  # noqa: BLE001 - it may have begun: never a second time in this service
                with self._lock:
                    self._clicked[run] = job_sources.LIVE_OTHER
                self._yes_now(run)  # nor in the next one
                return self._wait(run)
        with self._lock:
            self._clicked.pop(run, None)
            if note is not None:
                self._waits[run] = note
        self._refresh()
        self._tell(2)
        for item in self._queue.waiting():
            if item.run_id == run:  # the gate was asked just now and did not let it start
                self._tell(0, f"“{self._name(run)}” şimdi başlayamıyor: {self._why_waits(item)}. Jarvis açık kaldıkça ve "
                              "onayın geçerli oldukça sırası gelince kendiliğinden başlar.")

    # -- VZPACK1: a run that a restart cut, and a run that stands at a stuck step -------------------------------

    def _cuts_read(self):
        """Ask the ledger once, with a child, which runs a restart cut: each is a row that waits for his click."""
        got = self._runs.cut_runs()
        if type(got) is not list:
            if _reason(got) != "closed":
                self._tell(0, f"Yarım kalan işler listelenemedi: {_why(_reason(got))}.")
            return
        for one in got:
            run = one["run"]
            goal = job_sources.brief_goal(self._folder / "work_briefs" / f"{run[5:21]}.json")
            with self._lock:
                if run in self._waits or run in self._began:
                    continue
                self._facts[run] = {"plan_hash": one["plan_hash"], "size": one["size"]}
                self._since[run] = int(self._wall())
                # the child names "small" and "medium" only for the brief he approved; "large" also for another one
                self._titles.setdefault(run, goal if goal and one["size"] in ("small", "medium") else "İş")
                self._cut.add(run)
                self._waits[run] = ""
                if goal is None:  # the child could not go on without its brief
                    self._clicked[run] = _GO_UNREAD
        if got:
            self._refresh()
            self._tell(2)

    def _leave(self, run):
        """Under _lock: the row of a cut run ends; the run goes on, is over, or only leaves the list."""
        self._waits.pop(run, None)
        self._clicked.pop(run, None)
        self._cut.discard(run)

    def _go_on(self, run, at):
        """The claimed click on "Devam et": the one resume child. The claim stays when the call raises."""
        word = None
        self._refresh()  # the row says at once that it is being started: the child may take a minute
        self._tell(2)
        try:
            note = self._not_ready()
        except Exception:  # noqa: BLE001 - nothing was asked yet
            note = job_sources.LIVE_OTHER
        if note is None:
            try:
                got = self._runs.resume_trial(run, datetime.fromtimestamp(at, timezone.utc), self._name(run))
            except Exception:  # noqa: BLE001 - it may have begun: never a second time in this service
                with self._lock:
                    self._clicked[run] = job_sources.LIVE_OTHER
                return self._wait(run)
            if type(got) is str:
                with self._lock:
                    self._began[run] = got
                    self._leave(run)
                self._refresh()
                return self._tell(2)
            word = _reason(got)
            note = _row_why(word)
        with self._lock:
            if word is None or word in _CUT_AGAIN:
                self._clicked.pop(run, None)
                self._waits[run] = note
            else:
                self._clicked[run] = note  # it cannot go on: the sentence stays, the button does not
        self._refresh()
        self._tell(2)
        if word == "at_pause":
            self._ask_stuck(run)

    def _stuck_asked(self, run):
        """Under _lock: the question of this stuck run is open and has not ended, or its answer is being recorded."""
        now = self._wall()
        return any(asked == run and (card in self._tapping or card in self._open and now < until)
                   for card, (asked, _hash, until) in self._stuck.items())

    def _stuck_again(self, item_id, run):
        """The "Başlat" of a row whose run stands at a stuck step: its question again."""
        try:
            self._ask_stuck(run, self._halted.get(run, ""), again=True)
        finally:
            with self._lock:
                self._busy.discard(item_id)

    def _ask_stuck(self, run, words="", again=False):
        """One open question per run; "Onayla" is one more round, "Reddet" ends the run. again: only while it still stands."""
        with self._ask_lock:
            with self._lock:
                if self._closed or self._stuck_asked(run) or again and run not in self._halted:
                    return
                self._halted[run] = words
                plan_hash = self._facts.get(run, {}).get("plan_hash", "")
            text = (f"“{self._name(run)}”\n{words or _STUCK_ASK}"[:1500]
                    + "\n\nOnayla: bir daha dene (yalnız bir tur daha). Reddet: durdur.\n"
                    "Yazarak da olur: “bir daha dene”, “bir daha dene: <cümle>” ya da “durdur”.")
            got = self._flow.create(STUCK_KIND, text, run, plan_hash)
            if got.verdict != "created":
                self._tell(0, f"“{self._name(run)}” takıldı ama sorusu açılamadı: {_why(got.reason)}.")

    def _stuck_ok(self, run, plan_hash):
        """The card's action: True only for the plan this run stands at. The round itself starts after the tap."""
        return run in self._halted and self._facts.get(run, {}).get("plan_hash") == plan_hash

    def answer_stuck(self, text, screen):
        """A typed answer to the one open stuck question: "taken", "screened" or "wait" (an answer is at work);
        None = it is not for it."""
        flat = " ".join(text.split())
        low = flat.replace("İ", "i").casefold().strip(" .!")
        head, _colon, more = flat.partition(":")
        more = more.strip()
        long = bool(more) and head.replace("İ", "i").casefold().strip() == "bir daha dene"
        again = long or low == "bir daha dene"
        if not again and low != "durdur":
            return None
        with self._lock:
            now = self._wall()
            cards = [card for card, (_run, _hash, until) in self._stuck.items()
                     if card in self._open and card not in self._tapping and now < until]
            if self._talk is not None:
                return None
            if self._stuck_busy():
                return "wait"
            if len(cards) != 1:
                return None
        if long and screen(more) is not True:
            return "screened"
        card, choice = cards[0], "approve" if again else "reject"
        seq = self._reserve(card, choice)
        if type(seq) is not int:
            with self._lock:
                return "wait" if self._stuck_busy() else None  # another answer took the card in between
        if long:
            with self._lock:
                self._said_more[card] = more
        if self._spawn(self._tap, card, choice, seq) is not None:
            with self._lock:
                self._tapping.discard(card)
                self._said_more.pop(card, None)
            return None
        return "taken"

    def _stuck_busy(self):
        """Under _lock: one stuck question is being answered."""
        return bool(self._answering) or any(card in self._tapping for card in self._stuck)

    def _stuck_answer(self, run, again, said):
        """After the tap, on its thread: "durdur" ends the run, "bir daha dene" is one more round."""
        name, item, word, over = self._name(run), run[5:21], None, False
        with self._lock:
            words = self._answering.setdefault(run, self._halted.pop(run, ""))
            self._busy.add(item)  # no new plan for this row meanwhile
        try:
            note = self._not_ready() if again else None
            if note is None:
                if again:
                    facts = self._facts[run]
                    got = self._runs.again_paused(run, facts["plan_hash"], facts["size"],
                                                  datetime.fromtimestamp(self._wall(), timezone.utc), said, name)
                else:
                    got = self._runs.stop_paused(run)
                if type(got) is str:
                    with self._lock:
                        if again:
                            self._began[run] = got
                        self._leave(run)
                        over = self._answering.pop(run, None) is not None
                    self._refresh()
                    self._tell(0, f"“{name}” bir kez daha deneniyor." if again else f"“{name}” durduruldu.")
                    return self._tell(2)
                word = _reason(got)
                note = _row_why(word)
        except Exception:  # noqa: BLE001 - nobody knows how far it came: not asked again
            note, word = job_sources.LIVE_OTHER, "raised"
        finally:
            with self._lock:
                self._busy.discard(item)
                self._answering.pop(run, None)
                if not over and (word is None or word in _STUCK_AGAIN):
                    self._halted[run] = words  # it still stands: a press now asks again and makes no new plan
        self._tell(0, f"“{name}”: {note.rstrip('.')}.")
        if word is None or word in _STUCK_AGAIN:
            return self._ask_stuck(run, words)
        with self._lock:
            if run in self._waits:
                self._clicked[run] = note
        self._refresh()
        self._tell(2)

    def _may(self, run):
        """The yes is asked once more right before the start, and its record is taken away in the same step: None, or Refused when it
        ran out or its record cannot go. Under the queue's lock."""
        if self._live is not None and self._wall() >= int(self._facts[run]["until"]):
            return job_sources.Refused("expired")
        item_id = run[5:21]
        with self._mark_lock:
            with self._lock:
                rec = self._yes.get(item_id)
            if rec is None:
                return None
            try:
                (self._folder / "start_waits" / item_id).unlink(missing_ok=True)
            except OSError:  # it would say after a restart that the job still waits
                return job_sources.Refused("not_available")
            with self._lock:
                self._used[run] = self._yes.pop(item_id)
        self._keep_mark(item_id)  # a card of this row may wait
        return None

    def _submit(self, run):
        self._since[run] = int(self._wall())  # a Job takes whole seconds only
        no = self._queue.submit(run)
        if no is not None:
            self._not_started(run, _reason(no), "onaylandı ama sıraya alınamadı")
        self._pump()

    def _keep(self, run):
        with self._lock:
            self._kept[run[5:21]] = run  # "item-<row id>", then maybe "-<n>"

    def _not_started(self, run, why, what):
        """Say it, and keep the approved run for the next "Başlat", unless it is queued or alive and could run twice."""
        if why not in ("started", "waiting", "busy"):
            if self._live is None:
                self._keep(run)
            else:
                self._runs.drop_trial(run)  # the click is over: the run waits for a new one
                self._wait(run)
        self._tell(0, f"“{self._name(run)}” {what}: {_why(why)}.")

    def _command(self, ref, digest):
        """The command card's action, on the tap's thread: True only when the command ran and ended."""
        got = self._commands.approve(ref, digest)
        self._tell(0, got.line)
        return got.done

    def _command_ended(self, card_id):
        """The closing row of a command card nobody tapped: its ask ran out, or the process that asked is gone."""
        with self._lock:
            row, self._command_row = self._command_row, None
        if row is not None and row["card_id"] == card_id:
            self._show({**row, "state": "EXPIRED", "replaces": card_id})

    def _commands_loop(self):
        while not self._halt.is_set():
            self._commands.poll(self._flow.create, self._command_ended)
            self._halt.wait(self._command_every)

    # -- the queue ---------------------------------------------------------------------------------------------

    def _pumps(self):
        while not self._halt.wait(self._every):
            if self._shown:
                _quiet(self._pump)  # a failed round is tried again; this thread stays

    def _pump(self):
        if self._live is not None:
            for run in [w.run_id for w in self._queue.waiting()]:
                if self._wall() >= int(self._facts[run]["until"]) and self._queue.cancel(run) is None:
                    self._runs.drop_trial(run)  # the yes ran out in the queue, and the mark with it
                    self._wait(run)
        done = self._queue.pump()
        changed = self._refresh()
        for run, got in done:
            rec = self._used.pop(run, None)
            if type(got) is not str:
                if rec is not None and _reason(got) not in ("start_error", "busy", "started"):  # those may run: their yes is used
                    self._yes_now(run, rec)
                self._not_started(run, _reason(got), "başlatılamadı")
        if changed or done:
            self._tell(2)

    def _refresh(self):
        """Take the queue's list over; True when it changed."""
        with self._shown_lock:  # one at a time: an older list never replaces a newer one
            before = self._shown, self._offers
            rows, offers = [(w.run_id, self._line(w), self._since[w.run_id]) for w in self._queue.waiting()], {}
            with self._lock:
                rows = [row for row in rows if row[0] not in self._waits]  # one row per run, also when the queueing raised late
                for run, note in self._waits.items():
                    why = self._no_go(run)
                    if why is None:
                        offers[run] = _CUT_ASK if run in self._cut else _go_question(self._facts[run])
                    text = why or note or (_CUT_ROW if run in self._cut else _GO_CLOSED)
                    name = self._name(run)
                    room = _ROW_CHARS - len(text) - 3
                    rows.append((run, f"{name if len(name) <= room else name[:room - 1] + '…'} · {text}", self._since[run]))
            self._shown, self._offers = tuple(rows), offers
            return (self._shown, self._offers) != before

    def _why_waits(self, item):
        why = item.reason or ""
        return "bellek ya da disk boşluğu bekleniyor" if why.startswith("mem.") else _HOLD.get(why, "boş yer bekleniyor")

    def _line(self, item):
        return f"{self._name(item.run_id)} · {self._why_waits(item)}"

    def _gate(self):
        if self._halt.is_set():
            return work_supervisor.Refused("closed")
        now = self._wall()
        return work_supervisor.e6_gate(work_usage.read_usage(*self._usage, now=now), now)

    def _memory(self):
        now, seen = self._clock(), self._sense()
        self._ok_since, ok_for = n6_sensors.release_timer(self._ok_since, seen, now)
        got = work_supervisor.memory_hold(work_supervisor.DEFAULT_POLICY, seen.free_ram_gb, self._held, ok_for,
                                          commit_pct=seen.commit_pct, disk_free_gb=seen.free_disk_gb)
        self._held = got.action == "wait"
        return got


def _quiet(call):
    try:
        call()
    except Exception:  # noqa: BLE001
        return


def _command_broker(root, folder, wall, clock):
    """CARDSHELL1: the brain's command asks over this service root. The service root and the user's own store are no
    working folder for a command; both are only compared, never opened. Neither is the copy this program runs from (E7HOME3)."""
    copy = [] if getattr(app_home.settled(CODE), "marked", None) is False else [str(CODE)]
    return card_command.Broker(
        str(folder / "command_box"), str(folder / "command_grants.jsonl"), [str(root), str(Path.home() / ".jarvis"), *copy],
        card=shell_card.card, run=shell_card.run_card, spawn=cmd_run._spawn_owned, screen=dora_screen.screen,
        alive=card_command.alive, wall=wall, clock=clock, random_bytes=_random_bytes)


def _switch_off(path):
    """The switch file says off from now on: emptied first (a reader that has it open sees no "on"), then removed.
    False when it could be neither emptied nor removed: then it may still read "on"."""
    done = False
    if path is not None:
        for step in (lambda: path.write_bytes(b""), lambda: path.unlink(missing_ok=True)):
            try:
                step()
                done = True
            except Exception:  # noqa: BLE001
                continue
    return done or path is None


def _said_phone_off(report):
    """True when this report is exactly the line of a child that found the switch off. Read as bytes, capped, not parsed."""
    try:
        with open(report, "rb") as handle:
            return handle.read(len(PHONE_OFF_REPORT) + 1) == PHONE_OFF_REPORT
    except OSError:
        return False


def _work_starts(runs, root, folder, boot, wall, clock, cards, **more):
    """The start object over this service root, or None without the card pieces: then Başlat stays not_available.
    cards(path) gives (store, card api, tap check), by default _card_pieces."""
    try:
        redact = talk_tg_wire.speech_redactor()
        usage = _usage_paths(root)
        more.setdefault("commands", _command_broker(root, folder, wall, clock))
        more.setdefault("sense", lambda: n6_sensors.sense(disk=lambda: disk_usage(root).free / 1e9))  # E7HOME3: not the copy's drive
        made = WorkStarts(runs, folder, root.joinpath(*job_sources.WORK_DB), boot, usage, wall=wall, clock=clock,
                          cards=cards(folder / "plan_cards.jsonl"), redact=redact, **more)
        return made if made.can_start else None
    except Exception:  # noqa: BLE001 - no store or a bad piece: nothing can be started
        return None


def _card_pieces(path):
    """AC2WIRE1RL: (store, card api, tap check) over the one card file; None when it cannot open, so nothing can start."""
    store = talk_card_store.open_store(path)
    return None if _refused(store) else (store, talk_card, talk_card_source.check_tap)


def _ordinary(call):
    """E3SERVICE1: call, with an exit (SystemExit, CancelledError) turned into an ordinary error: the loop names it and
    goes on; as it is, it would end the thread of the loop without a word."""
    def asked(*args):
        try:
            return call(*args)
        except Exception:
            raise
        except BaseException as why:  # noqa: BLE001
            raise RuntimeError(type(why).__name__) from None
    return asked


def _ended_ms(key):
    """The end of the job in its alert id (attn_events: "<kind>:<job id>:<milliseconds>"); 0 when there is none."""
    last = key.rpartition(":")[2]
    return int(last) if last.isascii() and last.isdigit() and len(last) < 20 else 0


class _Attention:
    """E3SERVICE1: the alert ladder of this service: attn_service.AttnService with the real facts and the paths under root.

    close() waits for the running pass, so it is never called under a lock that the clock, a source or redraw takes.
    In shadow nothing is shown, sent or listed: the ledger alone records what would have happened. VXALERT1: "live" comes
    from attention_live of service.json alone, and then with a ledger file of its own: the silent one says "told" for
    alerts that nobody heard (attn_run)."""

    def __init__(self, root, parts, jobs, tg, say=None):
        base, tg, mode = Path(root).resolve(), tg or {}, parts["attention_mode"]
        ring = parts.get("pushover_live")  # PUSHRING2: the switch of service.json as the Host hands it, nothing else
        self._p, self._jobs, self._draw = parts, jobs, None
        self._pano, self._ledger = base / "build" / "pano", base / "talk" / "state" / parts.get("attention_ledger", "attention.jsonl")
        self.live = type(mode) is str and mode != "shadow" and mode in attn_run.MODES
        self._lock, self._alerts = threading.Lock(), {}  # alert id -> the alert of the view
        self._asked = self._applied = 0  # order of the reads of _alerts: an older one never replaces a newer one
        self._titles, self._runs, self._say = {}, None, say  # event id -> title; see _ask_runs
        self.facts_of = None  # the host sets WorkRuns.attention before start(): asked when attention_runs has nothing of its own
        self._seen_at, self._pass_at = {}, 0  # alert id -> the number (_asked) of his "seen"; the number when the pass began
        self._groups_at = base / "talk" / "state" / "attention_groups.json"
        self._groups, self._before = attn_run.load_groups(self._groups_at), None  # told job -> the others of its line; see _job_rows
        self._stored, self._unread = dict(self._groups), attn_run.groups_unread(self._groups_at)
        self._commanded = parts["clock"]()  # until the first command: the start of the service
        self._focus = attn_focus.FocusCalls(*map(_ordinary, (*parts["attention_focus"], self._command_age)))
        self._loop = attn_service.AttnService(
            self._ledger, _ordinary(self._now),
            attn_service.Sources(*map(_ordinary, (self._job_rows, self._run_rows, self._waiting, self._quota))), self._focus,
            attn_run.Outputs(self._ring, self._toast, lambda _notice: True, tg.get("chat_id"), tg.get("redact"),
                             getattr(tg.get("client"), "call", None), attn_run.AT_ONCE),
            _ordinary(self._dora), mode=mode if self.live else "shadow",
            # PUSHRING2: only the switch of service.json gives a ringer; it rings in a live pass only (attn_service)
            ringer=attn_service.ringer(parts.get("secret_reader"), parts.get("push_transport")) if ring is True else None)

    def bind(self, redraw):
        self._draw = redraw if callable(redraw) else None

    def start(self):
        self._reload()
        return self._loop.start()

    def changed(self):
        """The host's timer: an alert that the ladder has closed leaves the view, then the loop looks again."""
        self._reload()
        self._loop.changed()

    def close(self):
        self._loop.close()

    def command(self):
        """A valid command came from a window: he is at one of the two PCs."""
        self._commanded = self._p["clock"]()

    def shown(self):
        """The alert for the view, the most urgent and then the oldest first; memory only (called under the view lock)."""
        with self._lock:
            return min(self._alerts.values(), key=lambda alert: alert["tier"], default=None)

    def seen(self, alert_id):
        got = self._loop.seen(alert_id)
        if got is True:
            with self._lock:
                self._asked = self._applied = self._seen_at[alert_id] = self._asked + 1
                self._alerts.pop(alert_id, None)
        return got

    def unseen_lines(self, wall):
        """The words of the open alerts for the evening summary. In shadow none: nobody was shown one to see it."""
        if not self.live:
            return ()
        rows = self._loop.unseen(int(wall))
        if _refused(rows):
            return ("Uyarı listesi okunamadı.",)
        held = sum(row.held for row in rows)
        if held < 2:
            return tuple(self._text(row.alert_id) for row in rows)
        return (*(self._text(row.alert_id) for row in rows if not row.held),
                f"{held} uyarı daha açık; telefona tek tek gönderilmedi.")  # one line for all of them

    def _now(self):
        return int(self._p["wall"]())

    def _command_age(self):
        return int((self._p["clock"]() - self._commanded) * 1000)

    def _text(self, key):
        if key.startswith("job_"):
            others = self._groups.get(key)
            if others is None:
                return "İş bitti."  # nobody knows any more how many were told with it
            if others:
                return f"{1 + len(others)} iş bitti."
        return attn_tiers.alert_for(key.partition(":")[0], self._dora(key)).text

    def _dora(self, key):
        """False only for a job whose title the Dora screen passes; everything else counts as Dora."""
        title = self._titles.get(key)
        try:
            return title is None or self._p["screen"](title) != (True, "")
        except BaseException:  # noqa: BLE001 - a screen that ends or fails passes nothing
            return True

    def _show(self, key, tier, step):
        if self._draw is None:
            return False  # no view: it surely did not happen
        with self._lock:
            if self._seen_at.get(key, 0) > self._pass_at:
                return False  # he saw it after this pass had begun: it does not come back
            self._asked = self._applied = self._asked + 1
            self._alerts[key] = {"id": key, "tier": tier, "text": self._text(key), "step": step}
        self._draw()
        return True

    def _ring(self, notice):
        return self._show(notice.alert_id, notice.tier, "ring")

    def _toast(self, notice):
        return self._show(notice.alert_id, notice.tier, "toast")

    def _reload(self):
        """The shown alerts as the ledger has them: open and rung. So a restart keeps the ring and a closed alert goes."""
        with self._lock:
            self._asked = mine = self._asked + 1
        known = attn_ledger.load(self._ledger) if self.live else {}
        if _refused(known):
            return  # not readable now: what is shown stays
        fresh = {}
        for key, alert in known.items():
            steps = {step for step, _ in alert.steps}
            if alert.state == "open" and steps & {"ring", "toast"}:
                fresh[key] = {"id": key, "tier": alert.tier, "text": self._text(key),
                              "step": "toast" if "toast" in steps else "ring"}
        with self._lock:
            if mine < self._applied:
                return  # something newer is shown already; the timer reads again
            self._applied = mine
            changed, self._alerts = fresh != self._alerts, fresh
        if changed and self._draw is not None:
            self._draw()

    def _ask_runs(self):
        """(runs, waiting ids, ids of the jobs not to tell or None) of this pass; waiting None: the source says that nobody
        knows; None: it failed or is odd."""
        self._runs = None
        try:
            got = _ordinary(self._p["attention_runs"])()
            if got is None and self.facts_of is not None:
                got = _ordinary(self.facts_of)()
            if got is None:
                self._runs, say, self._say = ((), None, None), self._say, None
                if say is not None:
                    say("uyarılar: iş koşularının bilgisi yok")  # once per start of the service
                return
            runs, waiting, *quiet = got
            if type(runs) in (list, tuple) and len(quiet) < 2 and all(
                    type(ids) in (list, tuple, set, frozenset) and all(type(one) is str for one in ids)
                    for ids in (waiting, *quiet)):
                self._runs = (tuple(runs), tuple(waiting), frozenset(quiet[0]) if quiet else None)
        except Exception:  # noqa: BLE001 - _run_rows names it
            pass

    def _job_rows(self):
        """The jobs of this pass (asked first). Several finished jobs are told as one: only the newest is given, with their
        number, and only when a ring may happen now; until then they wait here and stay in the day summary."""
        with self._lock:
            self._pass_at = self._asked
        self._runs = None  # never those of the pass before
        jobs = () if self._jobs is None else self._jobs.jobs()  # before the runs: a run's facts are there before its job ends
        self._ask_runs()
        _, waits, quiet = self._runs or ((), None, None)
        now = self._now()
        known = attn_ledger.load(self._ledger)
        if _refused(known):
            return ()  # the pass itself names a broken ledger
        if self._unread:  # the start could not read the groups: until then nobody knows which jobs were told
            groups = attn_run.load_groups(self._groups_at)
            if attn_run.groups_unread(self._groups_at):
                raise RuntimeError("groups")  # no job is told and nothing is written; attn_run names the file once
            self._groups, self._stored, self._unread = groups, dict(groups), False
        rows, fresh, titles = [], [], {}
        for job in jobs:
            if getattr(job, "kind", None) == "work_run" and job.ended is not None and (
                    job.id in quiet if quiet is not None else waits is None or job.title in waits
                    or any(job.id.startswith(job_sources.run_job_prefix(r)) for r in waits)):
                continue  # it waits for him (or nobody knows): only that sentence goes out
            events = getattr(attn_events.job_events([job], now), "events", ())
            if not events and getattr(attn_events.job_events([job], now + 60), "events", ()):
                continue  # it ended after this pass took its time: the next one groups it
            for event in events:
                if job.kind != "work_run":
                    titles[event.id] = job.title
            if events and events[0].id not in known and events[0].at > now - attn_run.OLD_S:
                fresh.append((job.ended, events[0].id, job))
            else:
                rows.append(job)
        self._titles = titles
        if self._before is None:  # the first pass after a start: a told job without its group (older build, lost file)
            alone = [(_ended_ms(key), key) for key in known if key.startswith("job_") and key not in self._groups]
            self._before = {key for ended, key, _ in fresh if alone and (ended, key) < max(alone)}
        covered = self._before.union(*(others for lead, others in self._groups.items() if lead in known))
        fresh = sorted((item for item in fresh if item[1] not in covered), key=lambda item: item[:2])
        groups = {lead: others for lead, others in self._groups.items() if lead in known
                  and (known[lead].state == "open" or _ended_ms(lead) // 1000 > now - attn_run.OLD_S)}
        if fresh and attn_plan.sound("A", "toast", attn_focus.read_focus(self._focus).state, now):  # he is here, not at night
            _, lead, job = fresh[-1]
            groups[lead] = [key for _, key, _ in fresh[:-1]]
            rows.append(job)
        self._groups = groups  # a new dict: other threads read it
        if groups != self._stored:  # before the pass writes the told job down
            if attn_run.save_groups(self._groups_at, groups):
                self._stored = groups
            elif any(self._stored.get(lead) != others for lead, others in groups.items()):
                raise OSError("groups")  # told only when its group is on disk: after a restart a late older job would count as told
        return tuple(rows)

    def _run_rows(self):
        if self._runs is None:
            raise RuntimeError("runs")
        return self._runs[0]

    def _waiting(self):
        if self._runs is None:
            raise RuntimeError("runs")
        return self._runs[1] or ()

    def _quota(self):
        got = board.read(self._pano / local_service.BOARD_NAME, datetime.fromtimestamp(self._now(), timezone.utc),
                         pano_dir=self._pano)
        return got.usage_pct, got.reset_at, got.stale


def default_parts() -> dict:
    return {"lock": local_service.InstanceLock.take, "registry": devices.Registry, "store": keystore.default,
            "pair": local_pair.ensure, "service": local_service.LocalService, "serve": net_server.serve,
            "brain": None, "telegram": None, "secret_reader": None, "push_transport": None, "phone_step": talk_tg_out.step, "clock": time.monotonic,
            "wall": time.time, "interfaces": None, "server_options": {}, "phone_interval": PHONE_INTERVAL,
            # E3SERVICE1: "shadow" unless attention_live of service.json is true (VXALERT1). attention_runs: (WorkRun rows, waiting run ids[, ids of the jobs that
            # another alert or nobody tells]); None: ask the part "work" (WorkRuns.attention). When that has no answer either,
            # nobody knows the runs: a finished work_run job is then not told, its row in the window shows it
            "attention_mode": "shadow", "attention_runs": lambda: None,
            "attention_focus": (ui_input.last_input_ms, attn_focus.read_locked, attn_focus.read_notification_state),
            "day_interval": DAY_INTERVAL,
            "phone_budget": PHONE_BUDGET, "listen_wait": LISTEN_WAIT, "dictation": dictation.default_transcriber,
            "voice": voice_decode.for_phone, "tts": tts_engine.make_tts, "work": _work_runs, "starts": _work_starts, "ledger": job_sources.first_ledger, "live_roots": _live_roots, "live_programs": _live_programs, "cards": _card_pieces,
            "screen": dora_screen.screen, "tz": local_service.local_offset,
            "output_folder": None,  # CHATFILEWIRE1: the file folder of an injected brain; None refuses output_get
            # BRAINPICK3A: the provider catalog's path, or root -> path; None refuses brain_choice "not_available"
            "catalog": _catalog,
            "record_place": _record_place,  # E1WIRE2RL: (root, session id) -> the CLI's record file, or None
            "out_root": job_sources.out_root,  # TGDOCWIRE1: (root, home) -> the folder JARVIS writes files to, or None
            "picture_parse": md_blocks.parse, "picture_render": tg_render.render}  # TGPHOTOWIRE1


def build(root, config, parts=None) -> Host:
    """A Host that has not started; parts overrides the default pieces by name."""
    return Host(root, config, {**default_parts(), **(parts if type(parts) is dict else {})})


class Host:
    def __init__(self, root, config, parts):
        self._root, self._config, self._p = root, config, parts
        self._mutex = threading.Lock()
        self._running, self._step = False, ""
        self._lock = self._service = self._log = self._tg = self._thread = self._registry = self._attach = None
        self._documents = None
        self._day_thread, self._day_lock = None, threading.Lock()  # DAYTICK2: the timer; one tick at a time
        self._pictures = self._picture_store = None  # TGPHOTOWIRE1: talk_tg_out's pictures port, None = the text alone
        self._speaker = self._outbox = None
        self._tts = self._closer = None  # F16: the Speaker's engine and the one thread that closes it
        self._boot = ""
        self._starts = None
        self._records = self._warm = None  # E1WIRE2RL: the owed chat records and the warm state they follow
        self._attention = self._attn_closer = None  # E3SERVICE1: the alert ladder and the one thread that closes it
        self._work = None  # JOBPROC1: the work-run children (job_sources.WorkRuns)
        self._new_ledger = False  # LEDGERBIRTH1: True when this start made the ledger
        self._servers = {}
        self._wake, self._halt = _Wake(), threading.Event()
        self._undo = None  # SVCCTL4: takes back what on_lock wrote, for a start that fails after the lock
        self._devices = 0
        self._counts = {"phone_steps": 0, "phone_errors": 0, "phone_refusals": 0, "telegram_no_client": 0,
                        "telegram_failed": 0, "day_tick_errors": 0,
                        **{name: int(getattr(config, name, False) is True) for name in (
                            "brain_live_ignored", "telegram_live_ignored", "telegram_chat_ignored", "pushover_live_ignored",
                            "trial_passed_ignored", "attention_live_ignored")}}

    def start(self, say=None, on_lock=None):
        """None once everything listed above runs, else StartFailure; nothing stays half-running.

        on_lock() runs once, right after this process has won the lock, and returns None or an undo; a start
        that fails later calls the undo while the lock is still held, so it can never hit a successor's record."""
        with self._mutex:
            if self._running:
                return StartFailure("lock", "already_running")
            say = say if callable(say) else (lambda _line: None)
            self._undo = None
            try:
                got = self._start(say, on_lock)
            except Exception:
                got = StartFailure(self._step or "config", "raised")
            if got is not None:
                try:
                    if callable(self._undo):
                        self._undo()
                except Exception:  # noqa: BLE001, S110  # nosec B110 - a broken undo never keeps the lock
                    pass
                self._unwind()
                return got
            self._running = True
            return None

    def _begin(self, step, say):
        self._step = step
        say("start: " + step)

    def _start(self, say, on_lock=None):
        p, cfg = self._p, self._config
        if type(cfg) is not service_config.ServiceConfig:
            return StartFailure("config", "bad_config")
        root = Path(self._root)
        self._halt.clear()
        self._begin("lock", say)
        self._boot = f"{time.time_ns() & (2**64 - 1):016x}"  # a per-start id, not a secret
        lock = p["lock"](root / "talk" / "state", self._boot)
        if _refused(lock):
            return StartFailure("lock", "already_running" if lock.reason == "busy" else lock.reason)
        self._lock = lock
        if callable(on_lock):  # still the lock step: before any step that can take long
            self._undo = on_lock()
        self._first_ledger(root, say)
        self._begin("registry", say)
        registry = self._registry = p["registry"](root)
        listed = registry.list()
        if type(listed) is not tuple:
            return StartFailure("registry", "unreadable")
        self._devices = sum(1 for d in listed if d.revoked is False)
        self._begin("local_pair", say)
        store = p["store"]()
        if _refused(store):
            return StartFailure("local_pair", "store_unavailable")
        device = p["pair"](registry, store, cfg.port, p["wall"]())
        if _refused(device):
            return StartFailure("local_pair", device.reason)
        if type(getattr(device, "device_id", None)) is not str:
            return StartFailure("local_pair", "bad_device")
        listed = registry.list()  # recount: ensure may just have paired the local device
        if type(listed) is tuple:
            self._devices = sum(1 for d in listed if d.revoked is False)
        self._begin("local_service", say)
        self._faults = set()  # DAYKEEP1: keys of _START_FAULTS
        got = self._make_service(root, say, device.device_id)
        if got is not None:
            return got
        self._begin("loopback", say)
        server = self._serve(LOOPBACK, cfg.port, device.device_id)
        if _refused(server):
            return StartFailure("loopback", server.reason)
        self._servers["loopback"] = server
        if not server.listening.wait(p["listen_wait"]):
            return StartFailure("loopback", "bind")
        if cfg.remote_bind:
            self._begin("remote", say)
            server = self._serve(cfg.remote_bind, cfg.port, device.device_id)  # own key: 401; no address: retry
            if _refused(server):
                return StartFailure("remote", server.reason)
            self._servers["remote"] = server
        if self._tg is not None:
            self._begin("phone_copy", say)
            self._thread = threading.Thread(target=self._phone, name="face-phone-copy", daemon=True)
            self._thread.start()
        self._begin("day_timer", say)  # last: from here on it can see whether a phone loop runs
        timer = threading.Thread(target=self._day_loop, name="face-day-tick", daemon=True)
        timer.start()  # kept only once it runs: _stop_all joins it, and an unstarted thread cannot be joined
        self._day_thread = timer
        self._attn("start", say)
        return None

    def _first_ledger(self, root, say):
        """LEDGERBIRTH1: under the instance lock, once per start; whatever goes wrong there never stops the service."""
        try:
            word, left = self._p["ledger"](root)
        except Exception:  # noqa: BLE001
            word, left = "raised", ()
        for name in left:
            say("iş kaydı: yarım kalmış dosya kullanılmadı: " + name)
        if word not in ("there", "made"):
            say("iş kaydı oluşturulamadı: " + word)
        self._new_ledger = word == "made"

    def _attn(self, name, say=None):
        """E3SERVICE1: one call of the ladder; whatever goes wrong there never stops the service."""
        try:
            if self._attention is not None:
                if getattr(self._attention, name)() is False and say is not None:
                    say("uyarılar başlatılamadı")
        except Exception:  # noqa: BLE001
            if say is not None:
                say("uyarılar başlatılamadı")

    def _make_service(self, root, say, own_device):
        p, talk = self._p, root / "talk"
        log = local_service.KeyedFile(talk / local_service.LOG_NAME)
        lines = talk_boundary.KeyedLog(log).read()  # as LocalService.default(): a bad log refuses to start
        if type(lines) is not tuple:
            return StartFailure("local_service", "log_unavailable")
        after = max((line.time for line in lines), default=0)
        if after > local_service.MAX_AFTER_MS:
            return StartFailure("local_service", "log_time")
        # TGMEDIAINDEX1 / K33: the one attachment index; the media worker adds, the brain's turn manifest reads
        # TGMEDIAINDEX1FIX: intake refuses a missing store root, so it is made here; cannot -> no index (fail closed)
        store = root / "data" / "talk_attachments"
        try:
            store.mkdir(parents=True, exist_ok=True)
        except OSError:
            store = None
        self._attach = None if store is None else talk_attach_index.AttachIndex(
            store, talk / "state" / "attachments.jsonl", p["wall"])
        # one in-memory file store per service process; the sink puts "file" uploads into it
        # one queue for PC dictation and phone voice notes (one busy rule); no engine -> refused "no_engine"
        stt = p["dictation"](talk)
        try:
            # JOBSRC1 / K41-b: ONE Sources, made before the phone so the wire and the service share it
            # JOBSRCCONV1R: plus the conveyor board's slices (read-only, not stoppable)
            self._jobs = conv_job_source.attach(job_sources.make(talk / "state"),
                                                root / "build" / "pano" / local_service.BOARD_NAME)
            jobs = self._jobs if isinstance(self._jobs, job_sources.Sources) else None  # refused: no jobs anywhere
            self._log, self._tg = log, self._telegram(say, stt, jobs)
            phone = talk_tg_wire.phone_wiring(self._attach, self._tg, p["wall"], self._root, jobs=jobs)  # K39: K24 only
            # TGDOCWIRE1: one port per start; the phone step sends the files a reply names through it
            self._documents = talk_tg_wire.documents_wiring(self._tg, p["out_root"], self._root, self._halt, jobs=jobs)
            self._sweep_left(store)
            self._pictures = self._picture_port(jobs)
            pc = local_service.Inbox()
            inbox = pc if self._tg is None else _Inbox(pc, talk_tg_in.MergedInbox(pc, self._tg["tg_inbox"]))
            # the lock passes to the service here: its worker releases it when it stops
            catalog = p["catalog"](root) if callable(p["catalog"]) else p["catalog"]
            pick = _Pick(root, catalog, ladder=True)  # BRAINPICK3A: one pick, read by the brain and saved by the window
            warm = local_service.WarmState(p["clock"])  # E1WIRE2: one state, asked by the brain, moved by the service
            records = self._records = _Records(talk / "state", lambda one: p["record_place"](root, one), say)
            self._warm = warm
            records.clear()  # E1WIRE2RL: what an earlier process could not remove
            if p["brain"] is None:  # default: built through make_brain, off unless the settings say brain_live
                brain, state = make_brain(root, self._config, self._attach, pick, warm.is_open, records.wrote)
                say("beyin: " + state)
                out_root = job_sources.out_root(root, root) if state == "on" else None  # the folder build_port was given
            else:
                brain, out_root = p["brain"](), p["output_folder"]
            if brain is not None and jobs is not None:  # JOBSRC1: a refused engine leaves the brain unwrapped
                brain = job_sources.BrainTurns(local_service.Refeed(brain), jobs)  # N5REFEED1FIX2: job keeps the question
            # RECOVERWIRE1R: once, before the core takes a command; a failure skips recovery, never the start
            live = brain is not None and getattr(self._config, "brain_live", None) is True
            try:
                done = job_sources.turn_jobs.recover_at_start(  # via job_sources: the import allowance stays exact
                    log, pc, talk / "state", live)
            except Exception:
                done = None
            if type(done) is not list:
                say("kurtarma: atlandı")
            elif jobs is not None:  # UNKVIS2R2: UNKNOWN turns with a readable link -> "unknown_outcome" rows
                roots = job_sources.turn_jobs.unknown_roots(talk / "state", done)
                if roots:
                    jobs.recovered(roots)
            if jobs is not None and p.get("work") is not None:  # JOBPROC1: once, after recover_at_start
                try:  # a failed work recovery is said and skipped, never the start
                    live = p["live_roots"](self._config) if p.get("live_roots") is not None else None  # VXMARK1
                    self._work = p["work"](jobs, root, talk / "state", self._boot, **({} if type(live) is not tuple else {
                        "live": live, "start_now": lambda: datetime.fromtimestamp(p["wall"](), timezone.utc)}))
                    got = [] if self._new_ledger else self._work.recover()  # LEDGERBIRTH1: a new ledger holds no run
                except Exception:  # noqa: BLE001
                    got = None
                if type(got) is not list:
                    say("work_run kurtarma: atlandi")
                if self._work is not None and p.get("starts") is not None:  # AC2WIRE1: the one queue over this runner
                    self._starts = p["starts"](self._work, Path(root), talk / "state", self._boot, p["wall"], p["clock"], p.get("cards"),
                                                **({} if live is None else {"out_root": out_root, "roots": lambda: p["live_roots"](self._config),
                                                                            "programs": p["live_programs"],
                                                                            "trial_passed": getattr(self._config, "trial_passed", False)}))
            said = []  # SPEAKPORT1U / K41-b: the list the service fills and the one Speaker reads
            self._speaker = self._make_speaker(say, said, jobs)
            files = file_blobs.FileBlobs()  # ATTINTAKE1R: one store, filled by the sink and taken by the service
            topics = talk_topics.open_store(talk / "state" / "topics.json")  # TOPICWIRE1: one store, pane and service
            if type(topics) is talk_topics.Refused:
                topics = None  # as before the store: one conversation, topic_switch stays False
            if topics is None or topics.problem is not None:
                say("konular: unavailable")
                self._faults.add("topics")
            feed = local_service.default_feed(root, p["clock"], topics)
            if feed is None:
                say("pano: unavailable")
            self._port_brain = local_service._PortBrain(brain)  # BRAINOUTCHIP1: the phone copy asks it for names
            self._port_brain.restore(log)  # DAYKEEP1: the files under the replies of the record
            if jobs is not None and _refused(jobs.read_before(p["wall"]())):  # DAYKEEP1: the job list keeps yesterday
                say("iş günlüğü: unavailable")
                self._faults.add("journal")
            try:
                attention = self._attention = _Attention(
                    root, {**p, "pushover_live": getattr(self._config, "pushover_live", None),
                           # VXALERT1: the one switch of the ladder; absent or not exactly true leaves the silent mode
                           **({"attention_mode": "live", "attention_ledger": "attention_live.jsonl"}
                              if getattr(self._config, "attention_live", None) is True else {})}, jobs, self._tg, say)
                attention.facts_of = getattr(self._work, "attention", None)
            except Exception:  # noqa: BLE001 - the service works without the ladder
                attention = self._attention = None
                say("uyarılar başlatılamadı")
            inner = self._service = p["service"](inbox, log, self._port_brain,
                                                 local_service._Clock(p["clock"], after),
                                                 view=self._wake, lock=self._lock, boot=self._boot, jobs=jobs,
                                                 speaker=self._speaker, said=said,
                                                 requests=conv_request.Writer(talk / "state"), wall=p["wall"],
                                                 files=files, feed=feed, feed_clock=p["clock"], focus=topics,
                                                 **{"attachments": self._attach, "runs": self._work, "tz": p["tz"],
                                                    "day_text": self.day_text, "out_root": out_root,
                                                    "holo_open": None if out_root is None else (  # E2HOST1: reads under this service's folder only
                                                        lambda current, kind, name: holo_view.open_view(current, kind, name, str(out_root))),
                                                    "own_device": own_device,  # OWNWIN1: the same id the loopback server gets
                                                    "brain_choice": None if catalog is None else pick.save,
                                                    "brain_pick": None if catalog is None else pick.read,
                                                    **phone,
                                                    "warm": None if brain is None else warm,
                                                    "warm_tell": self._warm_line,
                                                    "warm_clean": None if brain is None else records.clear,
                                                    **({} if self._starts is None else {"starts": self._starts}),
                                                    **({} if attention is None else {"attention": attention})})
            if attention is not None:
                attention.bind(getattr(inner, "redraw", None))
            tell = getattr(inner, "_say_row", None)  # DAYKEEP1: the program has no console
            for key, line in _START_FAULTS.items():
                if key in self._faults and callable(tell):
                    tell(line)
            self._outbox = getattr(inner, "outbox", None)  # the net servers serve the service's own outbox
            self._words = getattr(inner, "fail_word_for", None)  # FAILSHOW1: the phone's failed-turn word
            self._models = getattr(inner, "model_for", None)  # TGMODELLINE2: the line under an answer on the phone
            self._switch = getattr(inner, "phone_approve_on", None)  # PHONETOGGLE1: the dictation wrapper has none
            send = getattr(inner, "send", None)
            if self._starts is not None and callable(self._switch) and callable(send):
                def switched(command, device="", _send=send):
                    """The step that sets the switch off returns only after every running phone decision's file is empty."""
                    got = _send(command, device=device)
                    if not self._phone_on():
                        self._starts.phone_off()
                    return got
                inner.send = switched
        except BaseException:
            close = getattr(stt, "close", None)  # a failed service leaves no queue
            if callable(close):
                close()
            raise
        if callable(getattr(stt, "submit", None)) and isinstance(self._jobs, job_sources.Sources):
            stt = job_sources.Dictations(stt, self._jobs, dictation._TRACKED)  # JOBSRC1FIX: upload = job
        self._service = dictation.DictationService(inner, stt, files=files)
        self._service.can_start = getattr(inner, "can_start", None) is True  # the view reads it on the outer service
        self._service.brain_pick = getattr(inner, "brain_pick", None)  # BRAINPICK4: the view and the net door ask here
        return None

    def _make_speaker(self, say, said, jobs):
        """K41-b: the one PC Speaker, or None with one "ses: <reason>" line; the service starts either way.
        read is the list LocalService(said=) fills; redact is the phone redactor, Telegram on or off."""
        try:
            redact = talk_tg_wire.speech_redactor()
        except Exception:  # noqa: BLE001 - a missing or broken accessor builds no Speaker
            redact = None
        if not callable(redact):
            say("ses: no_redactor")
            return None
        speaker = engine = None
        try:
            engine, reason = self._p["tts"]()
            if engine is None:
                say("ses: " + (reason if type(reason) is str and reason else "no_engine"))
                return None
            speaker = talk_tts.Speaker(engine, lambda: said, redact, clock=self._p["clock"], jobs=jobs)
            if not isinstance(speaker, talk_tts.Speaker):
                say("ses: " + (speaker.reason if _refused(speaker) else "refused"))
            elif jobs is not None and jobs.register("speech", job_sources.speech_stopper(speaker, jobs)) is not None:
                speaker.close(0)  # the jobs panel could not stop it: no Speaker
                say("ses: register")
            else:
                self._tts = engine  # F16: _stop_all closes it after the Speaker
                return speaker
        except Exception:  # noqa: BLE001 - a broken engine part is one line, the service still starts
            if isinstance(speaker, talk_tts.Speaker):
                try:
                    speaker.close(0)
                except Exception:  # noqa: BLE001
                    pass
            say("ses: error")
        _engine_close(engine)  # F16: an engine no kept Speaker owns is closed here (no job ever used it)
        return None

    def _picture_folder(self):
        """The one check of the picture folder, asked at every write and every sweep: the folder inside the store root of
        this start, or None when it is missing, leads elsewhere or cannot be read."""
        try:
            folder = self._picture_store / PICTURE_DIR
            return folder if folder.is_dir() and folder.resolve() == folder else None
        except Exception:  # noqa: BLE001 - no store root, or a path that cannot be read
            return None

    def _sweep_left(self, store):
        """At the start, pictures on or off: remove every picture file an earlier host could not. store: the store root."""
        try:
            self._picture_store = store.resolve()
            talk_tg_wire.sweep_pictures(self._picture_folder())
        except Exception:  # noqa: BLE001 - no store or an unreadable folder: the service starts all the same
            pass

    def _picture_port(self, jobs):
        """TGPHOTOWIRE1: the one Pictures of this start, or None (the text goes out alone); the raw client, not a Gate:
        like PhoneSender, Pictures checks halt and asks the job gate itself."""
        client, parse, render = (self._tg or {}).get("client"), self._p["picture_parse"], self._p["picture_render"]
        if not (callable(getattr(client, "upload", None)) and callable(parse) and callable(render)):
            return None
        try:
            (self._picture_store / PICTURE_DIR).mkdir(exist_ok=True)
            if self._picture_folder() is None:
                return None
            return talk_tg_wire.Pictures(client, self._tg["redact"], self._picture_folder, self._halt, parse=parse,
                                         render=render, jobs=jobs)
        except Exception:  # noqa: BLE001 - no store or no folder: no pictures, the service starts all the same
            return None

    def _sweep_pictures(self):
        """At the stop: remove the files this host's uploads could not remove; one still held waits for the next stop or
        start."""
        try:
            if self._pictures is not None:  # without the port this host made no file
                self._pictures.sweep()
        except Exception:  # noqa: BLE001 - an unreadable folder must not keep the stop from its end
            pass

    def _telegram(self, say, stt=None, jobs=None):
        """The phone pieces, or None (off): from talk_tg_wire by default, else from the injected factory.
        jobs: the host's one job_sources.Sources or None; phone media items become its jobs."""
        factory = self._p["telegram"]
        if factory is None:
            got = talk_tg_wire.build(self._root, self._config, self._p["secret_reader"],
                                     keyed=local_service.KeyedFile, clock=_Now(self._p["wall"]), halt=self._halt,
                                     transcriber=self._p["voice"](stt, self._root / "talk"),
                                     decide=self._phone_press, phone_approve_on=self._phone_on,
                                     jobs=jobs, attach=self._attach)
            if type(got) is dict:
                say("telegram: on")
                return got
            reason = getattr(got, "reason", "failed")
            say("telegram: " + reason)  # the reason word only
            if reason != "off":
                self._counts["telegram_failed"] += 1
            elif self._config.telegram_enabled is True:
                self._counts["telegram_no_client"] += 1
            return None
        if self._config.telegram_enabled is not True:
            return None
        try:
            got = factory(self._root, self._config)
        except Exception:
            got = None
        if type(got) is not dict or set(got) != set(TELEGRAM_KEYS) or got["client"] is None:
            self._counts["telegram_failed"] += 1
            return None
        return got

    def _serve(self, bind, port, device):
        p = self._p
        # None: the bind itself counts as present; bind_check still keeps it tailnet-only and an address
        # that is not up yet fails sock.bind inside the server's retry/backoff
        interfaces = (bind,) if p["interfaces"] is None else p["interfaces"]
        return p["serve"](self._service, self._registry, bind, port, interfaces, self._service.sink,
                          local_device=device, **{"outbox": self._outbox, **p["server_options"]})

    def _phone(self):
        p, tg, delay = self._p, self._tg, 0.0
        client = talk_tg_wire.Switched(tg["client"], self._phone_on)  # buttons: the switch is read next to the call
        if isinstance(getattr(self, "_jobs", None), job_sources.Sources):
            client = job_sources.PhoneSends(client, self._jobs)  # JOBSRC1FIX: each send call = a send_to_phone job
        client = talk_tg_wire.Gate(client, self._halt)  # halt is checked again before each send (and before its job)
        log = talk_tg_wire.Gate(tg["delivery_log"], self._halt)  # no attempt record after halt: replies wait
        while not self._halt.is_set():
            if delay:
                self._halt.wait(delay)
            else:
                self._wake.event.wait(p["phone_interval"])
                self._wake.event.clear()  # cleared before the step: a view pushed during it wakes the next one
            if self._halt.is_set():
                return
            self._day_tick()
            try:
                got = p["phone_step"](self._log.read(), log, client, _Now(p["wall"]),
                                      {"enabled": True, "chat_id": tg["chat_id"], "budget": p["phone_budget"]},
                                      redact=tg["redact"], words=getattr(self, "_words", None),
                                      # the real step gets the files and their names; a test double keeps its call
                                      **({"names": self._names, "documents": self._documents, "pictures": self._pictures,
                                          "states": self._states, "models": getattr(self, "_models", None),
                                          "cards": talk_tg_wire.phone_cards(self._card_rows, self._phone_on)}
                                         if p["phone_step"] is talk_tg_out.step else {}))
                self._counts["phone_steps"] += 1
                if getattr(got, "ok", None) is not True:
                    self._counts["phone_refusals"] += 1
                delay = 0.0
            except Exception:
                self._counts["phone_errors"] += 1
                delay = backoff(delay)

    def _day_loop(self):
        """DAYTICK2: the service's own timer. A living phone loop stays the only caller of _day_tick; without
        one (Telegram off, or its thread died) this one calls it. It waits first and ends with halt."""
        while not self._halt.wait(self._p["day_interval"]):
            self._attn("changed")
            phone = self._thread
            if phone is None or not phone.is_alive():
                self._day_tick()

    def _day_tick(self):
        """One caller at a time: the check of the sent day and its claim are one step for a second caller."""
        with self._day_lock:
            self._day_once()

    def _warm_line(self, text):
        """E1WIRE2: the closing line of warm mode for the phone: one reply line in the talk log, as the day summary
        does it (the raw KeyedFile, its own time base). Nothing while Telegram is off. A failure is the caller's."""
        if self._tg is None or self._halt.is_set():
            return
        times = [x["time"] for x in self._log.read() if type(x) is dict and type(x.get("time")) is int]
        at = max(times, default=0) + 1
        key = f"reply:warmoff-{at}"
        if self._log.append(key, {"key": key, "kind": "reply", "text": text, "time": at}) not in ("ok", "exists"):
            raise RuntimeError("append failed")
        self._wake.event.set()

    def _day_once(self):
        """DAYTICK1: from 21:30 local, once a day, the day summary as one reply line in the talk log; the
        phone step then sends it like any reply. The sent day is written first: a crash between the two
        loses one summary, never sends two. Any failure is counted and never stops the loop that calls it."""
        try:
            wall = self._p["wall"]()
            minute, today = day_summary.local_minute(wall), day_summary.local_day(wall)
            if self._halt.is_set() or minute is None or today is None or minute < DAY_TICK_MINUTE:
                return
            path = Path(self._root) / "talk" / "state" / "day_tick.txt"
            try:
                stored = path.read_text(encoding="ascii")
            except FileNotFoundError:
                stored = "0000-00-00"  # never sent: older than any day
            except (OSError, UnicodeError):
                stored = None
            good = (type(stored) is str and len(stored) == 10 and stored[4] == stored[7] == "-"
                    and (stored[:4] + stored[5:7] + stored[8:]).isdigit())
            if not good:  # unreadable, empty or malformed: today counts as sent
                self._day_write(path, today)
                return
            if stored >= today:  # sent today, or the clock moved back: nothing, the file stays
                return
            text = self.day_text(wall)
            # the raw KeyedFile, not a second KeyedLog wrap (F3 pin: one transcript store, one wrap);
            # the log's own time base (the core clock continues past its last line), not wall-clock ms
            times = [x["time"] for x in self._log.read() if type(x) is dict and type(x.get("time")) is int]
            key = "reply:daysum-" + today
            line = {"key": key, "kind": "reply", "text": text, "time": max(times, default=0) + 1}
            self._day_write(path, today)
            if self._log.append(key, line) not in ("ok", "exists"):
                raise RuntimeError("append failed")
        except Exception:  # noqa: BLE001 - counted; the calling loop goes on either way
            self._counts["day_tick_errors"] += 1

    def day_text(self, wall):
        """The day summary of wall's local day as it may leave: today's jobs, also those from before a restart;
        the fixed refused line when the journal, the clock value or the screen refuses. Without job sources
        (refused at start) the refused line comes first and the journal's own rows follow it."""
        jobs = getattr(self, "_jobs", None)
        if isinstance(jobs, job_sources.Sources):
            text = day_summary.summarize_at(jobs.day_rows(wall), wall)
        else:
            text = day_summary.summarize_at(job_sources.journal_rows(Path(self._root) / "talk" / "state", wall), wall)
            text = day_summary.REFUSED + ("" if text in (day_summary.REFUSED, day_summary.EMPTY) else "\n" + text)
        try:  # DAYSHOW1: titles may hold a name or a secret; only exactly (True, "") lets the text leave
            r = self._p["screen"](text)  # no ==: (1, ""), a str subclass or an __eq__ object would pass
            passed = type(r) is tuple and len(r) == 2 and r[0] is True and type(r[1]) is str and r[1] == ""
        except Exception:  # noqa: BLE001 - fail closed
            passed = False
        if passed is not True:
            text = day_summary.REFUSED
        try:  # E3SERVICE1: after the screen: these are the fixed sentences of attn_tiers, no title is in them
            return text if self._attention is None else day_summary.with_unseen(text, self._attention.unseen_lines(wall))
        except Exception:  # noqa: BLE001 - the summary goes out without them
            return text

    @staticmethod
    def _day_write(path, day):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(day, encoding="ascii")
        tmp.replace(path)

    def _phone_on(self):
        """PHONETOGGLE1: the phone switch as it is now; False before there is a service."""
        switch = getattr(self, "_switch", None)
        return callable(switch) and switch() is True

    def _card_rows(self):
        return () if self._starts is None else self._starts.card_rows()

    def _phone_press(self, request):
        """PHONETOGGLE1: a phone press goes to the card starts only, never through the service's send()."""
        starts = self._starts
        return None if starts is None else starts.phone_tap(
            request, lambda cid: talk_tg_wire.allowed(lambda: talk_tg_wire.phone_title(self._card_rows, cid), self._phone_on),
            lambda: talk_tg_wire.allowed(lambda: True, self._phone_on))

    def _names(self, key):
        """BRAINOUTCHIP1: reply key -> the file names its turn wrote, for the phone copy's last line; () when none."""
        got = getattr(getattr(self, "_port_brain", None), "outputs_for", None)
        return got(key) if callable(got) else ()

    def _states(self, key, names):
        """XLSXPHONE1: the state word of each of those names, for the same line; () when none is known."""
        got = getattr(getattr(self, "_port_brain", None), "output_states", None)
        return got(key, names) if callable(got) else ()

    def _quiet_stop(self, piece, timeout):
        try:
            return piece.stop(timeout) == "stopped"
        except Exception:
            return False

    def _stop_all(self, timeout):
        end, ok = time.monotonic() + timeout, True
        for name in ("remote", "loopback"):  # servers first: no new request reaches a stopping core
            server = self._servers.pop(name, None)
            if server is not None:
                ok = self._quiet_stop(server, max(0.0, end - time.monotonic())) and ok
        self._halt.set()
        self._wake.event.set()
        if self._attention is not None and self._attn_closer is None:  # E3SERVICE1: at once, it ends while the rest stops
            try:
                closer = threading.Thread(target=self._attn, args=("close",), name="attn-close", daemon=True)
                closer.start()
                self._attn_closer = closer  # kept only once started
            except RuntimeError:
                pass
        close = getattr((self._tg or {}).get("tg_inbox"), "close", None)
        if callable(close):  # before the core lets go of its lock: a late fetch then writes nothing
            try:
                close()
            except Exception:
                ok = False
        if self._speaker is not None:  # K41-b: stops any playback; a closed Speaker refuses "closed"
            try:
                ok = self._speaker.close(min(talk_tts.MAX_WAIT, max(0.0, end - time.monotonic()))) is None and ok
            except Exception:
                ok = False
        if self._tts is not None:  # F16: after the Speaker; one closer per engine, a retried stop waits for it
            try:
                if self._closer is None:
                    closer = threading.Thread(target=_engine_close, args=(self._tts,), name="tts-close", daemon=True)
                    closer.start()
                    self._closer = closer  # kept only once started: a failed start is tried again
                self._closer.join(max(0.0, end - time.monotonic()))
                ok = not self._closer.is_alive() and ok
            except Exception:  # noqa: BLE001 - no thread to close it with: the stop is not done
                ok = False
        if self._starts is not None:  # AC2WIRE1: before the runner, so nothing new starts while it closes
            try:
                ok = self._starts.close() is True and ok
            except Exception:  # noqa: BLE001
                ok = False
        if self._work is not None:  # JOBPROC1: closing each job object kills its work-run child
            try:
                ok = self._work.close_all(max(0.0, end - time.monotonic())) is True and ok
            except Exception:  # noqa: BLE001
                ok = False
        self._save_jobs(end)  # before the join: a sender that hangs must not cost these jobs their line
        if self._thread is not None:
            self._thread.join(max(0.0, end - time.monotonic()))
            if self._thread.is_alive():
                return "still_running"  # the sender may be inside a send: the core keeps the lock until it exits
        self._sweep_pictures()  # after the sender: it drops its own file, this one was held while it did
        if self._attention is not None:  # E3SERVICE1: the pass may take its time; no lock but the start/stop one is held
            if self._attn_closer is None:
                return "still_running"  # no thread to close it with: the next stop tries again
            self._attn_closer.join(max(0.0, end - time.monotonic()))
            if self._attn_closer.is_alive():
                return "still_running"
        if self._day_thread is not None:
            self._day_thread.join(max(0.0, end - time.monotonic()))
            if self._day_thread.is_alive():
                return "still_running"  # inside a tick: it may still write the talk log
        if self._warm is not None:
            self._warm.off()  # E1WIRE2RL: the service ends, so no turn that still ends keeps its record
        if self._service is not None:
            ok = self._quiet_stop(self._service, max(0.0, end - time.monotonic())) and ok
            self._save_jobs(end)  # the jobs this stop ended
        if self._records is not None:
            self._records.clear()
        return "stopped" if ok else "still_running"

    def _save_jobs(self, end):
        """AC9JOURNALWIRE1: the ended jobs the day journal refused get one more try in what is left of the stop."""
        jobs = getattr(self, "_jobs", None)
        if isinstance(jobs, job_sources.Sources):  # not when they were refused at start
            try:
                jobs.write_unsaved(max(0.0, end - time.monotonic()))
            except Exception:  # noqa: BLE001 - a lost line is accepted; a core that keeps its lock is not
                pass

    def _unwind(self):
        try:
            self._stop_all(LISTEN_WAIT)
        finally:
            if self._service is None and self._lock is not None:
                self._lock.release()  # never handed to a service: release it here
            self._lock = self._service = self._thread = self._day_thread = self._tg = self._documents = None
            self._pictures = None
            self._speaker = self._outbox = self._tts = self._closer = self._attention = self._attn_closer = None
            self._records = self._warm = None

    def stop(self, timeout=5.0):
        """Servers, then the phone-copy loop and the day timer, then the core: "stopped" or "still_running"."""
        if type(timeout) not in (int, float) or not 0 <= timeout <= 3600:
            timeout = 5.0
        with self._mutex:
            try:
                got = self._stop_all(timeout)
            except Exception:
                got = "still_running"
            if got == "stopped":
                self._running, self._lock, self._service, self._thread, self._tg = False, None, None, None, None
                self._day_thread = self._speaker = self._outbox = self._tts = self._closer = self._documents = None
                self._attention = self._attn_closer = self._pictures = self._records = self._warm = None
            return got

    def status(self):
        """Counters and on / off states; no text, no keys."""
        try:
            raw = self._service.counters() if self._service is not None else {}
            counters = {k: v for k, v in raw.items() if type(v) is int}
            counters.update(self._counts)
            loop, remote = self._servers.get("loopback"), self._servers.get("remote")
            phone = self._thread is not None and self._thread.is_alive()
            return {"counters": counters,
                    "loopback": "on" if loop is not None and loop.listening.is_set() else "off",
                    "remote": "off" if remote is None else ("on" if remote.listening.is_set() else "waiting"),
                    "telegram": "on" if phone else "off", "devices": self._devices}
        except Exception:
            return {"counters": {}, "loopback": "off", "remote": "off", "telegram": "off", "devices": 0}


def backoff(delay):
    """The next wait after a failed phone-copy step: doubles from BACKOFF_START, capped at BACKOFF_MAX."""
    return min(BACKOFF_MAX, max(BACKOFF_START, delay * 2))


def _record_version(root, commit):
    """The commit of this process, tied to its own run_registry record. Never raises, never stops a start."""
    try:
        got = run_registry.read_all(root)
        mine = [r for r in getattr(got, "records", ()) if r.kind == "service_host"]
        if mine:
            got = app_version.record(root, commit, mine[0].pid, mine[0].create_time)
        if type(got) is not app_version.Ok:
            print(f"app_version: {getattr(got, 'reason', 'no record')}", flush=True)
    except Exception as exc:  # noqa: BLE001 - the version is a remark, the service is the product
        print(f"app_version: {type(exc).__name__}", flush=True)


def _record(root, commit):
    """SVCCTL4: write this process's service_host record; only the lock winner calls it. Returns the undo,
    or None when nothing was written. An undo that cannot delete leaves a dead pid's record: "bayat"."""
    got = run_registry.register(root, "service_host")
    if type(got) is not run_registry.Ok:
        print(f"run_registry: {got.reason}", flush=True)
        return None

    def undo():
        try:
            Path(got.path).unlink(missing_ok=True)
        except OSError:
            print("run_registry: undo", flush=True)
    if not got.path:
        return None
    _record_version(root, commit)
    return undo


def _data_root(given):
    """The folder whose talk/ and data/ this process owns, None when refused. Unmarked code: given, or CODE.
    A marked copy: only the home its marker names, in the marker's spelling. State never lands in or below a folder
    with a marker, links followed: that is a copy."""
    home = app_home.settled(CODE)
    if type(home) is not app_home.Home:
        return None
    root = home.path if given is None else Path(given)
    if home.marked and root != home.path:
        return None
    root = home.path if home.marked else root
    return None if app_home.state_in_copy(root) else root


def main(argv=None, parts=None, quit=None) -> int:
    """Run until Ctrl+C or console close. 0 stopped, 2 start failure, 3 still running after the timeout."""
    parser = argparse.ArgumentParser(prog="python -m jarvis.face.service_host")
    parser.add_argument("--root")
    root = _data_root(parser.parse_args(argv).root)
    if root is None:
        print("start_failure: root", flush=True)
        return 2
    commit = app_version.read_commit(CODE)  # before the slow steps: the checkout may move on meanwhile
    config = service_config.load(str(root / "talk" / "state" / "service.json"))
    if _refused(config):
        print("start_failure: config", flush=True)
        return 2
    host = build(root, config, parts)
    failed = host.start(say=lambda line: print(line, flush=True), on_lock=lambda: _record(root, commit))
    if failed is not None:
        print(f"start_failure: {failed.step} {failed.reason}", flush=True)
        return 2
    print("running", flush=True)
    quit = quit if quit is not None else threading.Event()
    old = {}
    for name in ("SIGINT", "SIGBREAK"):  # SIGBREAK: Ctrl+Break and console close on Windows
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                old[sig] = signal.signal(sig, lambda *_: quit.set())
            except ValueError:  # not the main thread: the caller's quit event still works
                pass
    try:
        while not quit.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
    print("stopping", flush=True)
    got = host.stop()
    print(got, flush=True)
    return 0 if got == "stopped" else 3


if __name__ == "__main__":
    sys.exit(main())
