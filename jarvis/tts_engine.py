"""TTSENGINE1: the tts engine named by the tts section of <home>/.jarvis/engines.json.

make_tts(home) reads the section through engine_conf (read only) and builds the engine_proc tts engine with
the worker args; the worker process starts on the first speak(text), not here. A refusal is a short code
("no_engine" or "no_engine <code>"), never an exception and never path text. This module only builds the
engine: it imports no network module and makes no speaker or service object.
"""
import jarvis.engine_conf as engine_conf
import jarvis.engine_proc as engine_proc

MAX_CODE = 32


def _code(reason):
    """A reason code as given when it is a short identifier, else "refused": never path or detail text."""
    return reason if type(reason) is str and reason.isascii() and reason.isidentifier() \
        and len(reason) <= MAX_CODE else "refused"


def make_tts(home=None):
    """(engine, "") with engine.speak(text) -> WAV bytes or an engine_proc.Refused, or (None, "no_engine ...").
    No file or no tts section: (None, "no_engine"). home: the profile folder; None = the user's own (tests always
    pass a temp one). Never raises."""
    try:
        tts, reason = engine_conf.load(engine_conf.engines_path(home))["tts"]
        if reason:
            return None, "no_engine " + _code(reason)
        if not tts:
            return None, "no_engine"
        venv, script, model_dir, voice = tts
        args = ("--adapter", "piper", "--model-dir", model_dir, "--voice", voice)
        got = engine_proc.tts(venv, script, args=args, timeout=engine_proc.TIMEOUTS["tts"])
        if isinstance(got, engine_proc.Refused):
            return None, "no_engine " + _code(got.reason)  # never got.detail: it may hold path text
        return got, ""
    except Exception:
        return None, "no_engine error"
