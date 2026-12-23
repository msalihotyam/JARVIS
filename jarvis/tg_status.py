"""TGSTATUS1: is a phone message a status question, and the short Turkish answer to it.

Pure: no file, clock, network or model. Called by the Telegram intake in talk_tg_wire (TGSTATUSWIRE1).
is_status matches only the whole message, so a sentence that contains "durum" still goes to the brain.
answer gives counts, job kinds and states only; a job title can hold private text and never leaves here.
Neither function raises: bad text is not a status question, a bad job list gets the fixed UNKNOWN answer.
"""
import unicodedata

from jarvis import job_registry as jr

QUESTIONS = ("durum", "/durum", "ne yapiyorsun")  # as _fold writes them
QUESTION_CAP = 64  # characters; a longer message is never a status question

UNKNOWN = "Durum şu an bilinmiyor: iş listesi okunamadı."
IDLE = "Şu an çalışan iş yok."

# The same state words as the jobs panel.
STATE_WORDS = {
    "running": "sürüyor",
    "stopping": "durduruluyor",
    "stop_failed": "durdurulamadı",
    "queued": "sırada",
    "done": "bitti",
    "failed": "başarısız",
    "stopped": "durduruldu",
    "unknown_outcome": "sonucu bilinmiyor",
}
KIND_WORDS = {
    "brain_turn": "yanıt",
    "speech": "seslendirme",
    "dictation": "dikte",
    "phone_media": "telefondan gelen dosya",
    "send_to_phone": "telefona gönderim",
    "conveyor_slice": "konveyör işi",
    "work_run": "çalışma",
}


def _fold(text):
    """Lower case with Turkish i forms made equal, single spaces, no closing ? ! or full stop."""
    text = unicodedata.normalize("NFC", text).replace("İ", "i").lower().replace("ı", "i")
    return " ".join(text.split()).rstrip("?!. ")


def is_status(text):
    """True only when the whole message is one of QUESTIONS; False for anything else, never an exception."""
    if type(text) is not str or len(text) > QUESTION_CAP:
        return False
    return _fold(text) in QUESTIONS


def _lines(jobs):
    """One line per kind: "- dikte: 2 bitti, 1 başarısız"."""
    counts = {}
    for job in jobs:
        counts[job.kind, job.state] = counts.get((job.kind, job.state), 0) + 1
    lines = []
    for kind, kind_word in KIND_WORDS.items():
        parts = [f"{counts[kind, s]} {word}" for s, word in STATE_WORDS.items() if (kind, s) in counts]
        if parts:
            lines.append(f"- {kind_word}: {', '.join(parts)}")
    return lines


def answer(jobs):
    """The status message for a list or tuple of jr.Job; UNKNOWN when the list cannot be trusted as a whole."""
    if type(jobs) not in (list, tuple):
        return UNKNOWN
    try:
        view = jr.build_view(jobs)
    except Exception:  # a Job built without its fields; its text may be private, so it is not passed on
        return UNKNOWN
    if type(view) is not jr.View:
        return UNKNOWN
    lines = [f"Şu an açık iş: {len(view.running)}", *_lines(view.running)] if view.running else []
    if view.queued:  # one line however many wait
        lines.append(f"Sırada bekleyen iş: {len(view.queued)}")
    lines = lines or [IDLE]
    if view.done:
        lines += [f"Son işler ({len(view.done)}):", *_lines(view.done)]
    return "\n".join(lines)
