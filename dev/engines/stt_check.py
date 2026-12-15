"""STTCHECK1: one-shot check of the dictation engine exactly as the app builds it.

Run once by hand from the repo root:  python dev/engines/stt_check.py [--wav PATH] [--home DIR]

The engine comes from the stt section of <home>/.jarvis/engines.json, built with the same
engine_conf.load + engine_proc.stt calls as jarvis/face/dictation.py _engine (the STT bench uses
its own engines and proves nothing about this one). Prints a status line and the engine's
stderr tail with paths and the user name redacted; never the transcript or the config.
Writes only inside its own temp dir. Exit 0 ok, 1 failed, 2 no engine.
"""

import argparse
import math
import os
import re
import shutil
import struct
import sys
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import jarvis.engine_conf as engine_conf  # noqa: E402
import jarvis.engine_proc as engine_proc  # noqa: E402

AUDIO_DIR = ROOT / "talk" / "stt_bench" / "audio"
MAX_LINES, MAX_CHARS = 40, 200
_UNC = re.compile(r"\\\\[^\s\\/]+[\\/][^\s\"'<>|]*")
_DRIVE = re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/][^\s\"'<>|]*")


def _code(text):
    return text if type(text) is str and text.isidentifier() and len(text) <= 32 else ""


def redact(line, home):
    """Home folder, UNC and drive paths, then the user name -> "<path>"; cut to MAX_CHARS."""
    line = str(line)
    for root in {home, home.replace("\\", "/")} if home else ():
        line = re.sub(re.escape(root), "<path>", line, flags=re.IGNORECASE)
    line = _DRIVE.sub("<path>", _UNC.sub("<path>", line))
    names = {os.path.basename(os.path.normpath(home)) if home else "", os.environ.get("USERNAME", "")}
    for name in names:
        if len(name) >= 2:  # a one-letter name would eat ordinary words
            line = re.sub(r"(?<!\w)" + re.escape(name) + r"(?!\w)", "<path>", line, flags=re.IGNORECASE)
    return line[:MAX_CHARS]


def tone(path):
    """1 s, 16 kHz, mono, 16-bit, 440 Hz."""
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / 16000)))
                               for i in range(16000)))


def _source(wav, audio_dir):
    if wav:
        return Path(wav)
    found = sorted(Path(audio_dir).glob("*.wav")) if Path(audio_dir).is_dir() else []
    return found[0] if found else None


def check(home, wav, tmp, audio_dir=AUDIO_DIR, out=print):
    """The check itself; tmp is an existing private folder. Returns the exit code."""
    talk = Path(os.path.realpath(tmp)) / "talk"  # the worker refuses a spool root that is not its realpath
    (talk / "stt").mkdir(parents=True)
    stt, reason = engine_conf.load(engine_conf.engines_path(home))["stt"]
    engine = None
    if not reason and stt:
        venv, script, model_dir = stt
        args = ("--adapter", "faster_whisper", "--model-dir", model_dir, "--spool-root", str(talk / "stt"))
        got = engine_proc.stt(venv, script, args=args, timeout=engine_proc.TIMEOUTS["stt"])
        if isinstance(got, engine_proc.Refused):
            reason = _code(got.reason) or "refused"
        else:
            engine = got
    if engine is None:
        out(f"STT CHECK: no_engine {_code(reason) or 'not_configured'}")
        return 2
    try:
        target = talk / "stt" / "check.wav"  # the worker reads only files under its spool root
        source = _source(wav, audio_dir)
        if source is None:
            tone(target)
        else:
            shutil.copyfile(source, target)
        try:
            text = engine(target)
        except Exception as exc:  # noqa: BLE001 - talk_stt turns this into "engine_error"
            text = exc
        if type(text) is str:
            out(f"STT CHECK: ok {len(text)} chars")
            code = 0
        elif isinstance(text, engine_proc.Refused):
            detail = _code(text.detail)
            out(f"STT CHECK: failed {_code(text.reason) or 'refused'}" + (f"/{detail}" if detail else ""))
            code = 1
        else:
            out(f"STT CHECK: failed {type(text).__name__}")
            code = 1
        home_dir = os.path.expanduser("~") if home is None else str(home)
        for line in list(engine.engine.stderr_tail())[-MAX_LINES:]:
            out(redact(line, home_dir))
        return code
    finally:
        engine.engine.close()


def main(argv=None, audio_dir=AUDIO_DIR, out=print):
    parser = argparse.ArgumentParser(prog="stt_check")
    parser.add_argument("--wav")
    parser.add_argument("--home")
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="stt_check_", ignore_cleanup_errors=True) as tmp:
            # engine_conf.load refuses a non-normalized path ("bad_path"); the app's default home is already one
            home = os.path.abspath(args.home) if args.home else None
            return check(home, args.wav, tmp, audio_dir, out)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - one line, never a traceback
        out(f"STT CHECK: failed {type(exc).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
