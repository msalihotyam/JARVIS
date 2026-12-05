"""Offline TTS bench: each candidate reads the fixed sentences; WAVs and a timing table land in build/tts_bench.

Run: python -m dev.tts_bench.bench <candidate> [...]
A candidate is <models>/<name>/run.py, started with the build/tts_venv Python: text on stdin (UTF-8),
one PCM16 mono WAV on stdout. Salih listens to the WAVs and picks.
"""

import csv
import io
import json
import math
import os
import re
import subprocess  # nosec B404 - the loader starts a local candidate process only
import sys
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass, fields
from pathlib import Path

from dev.stt_bench.record import allowed_dir

REPO = Path(__file__).resolve().parents[2]
BUILD = REPO / "build"
OUT = BUILD / "tts_bench"
VENV = BUILD / "tts_venv"
MODELS = BUILD / "tts_models"
PHRASES = Path(__file__).with_name("phrases_tr.json")
COUNT = 10
NOTE = "measured while lanes run"
MAX_WAV = 64 * 1024 * 1024
MAX_TIMEOUT = 3600.0
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")

Engine = Callable[[str], bytes]


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Row:
    candidate: str
    sentence: str
    first_audio_seconds: float | None
    total_seconds: float | None
    wav_path: str
    status: str
    detail: str
    note: str = NOTE


def load_sentences(path=PHRASES) -> list[str] | Refused:
    """Return the 10 sentences in id order; Refused unless ids are exactly 01..10 with non-empty text."""
    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as error:  # bad JSON, a non-path or a raising PathLike: refuse, never raise
        return Refused(f"phrases unreadable: {type(error).__name__}")
    if not isinstance(entries, list) or len(entries) != COUNT:
        return Refused(f"phrases must be a list of exactly {COUNT} entries")
    sentences = []
    for number, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or entry.get("id") != f"{number:02d}":
            return Refused(f"entry {number}: id must be {number:02d}")
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            return Refused(f"entry {number}: text must be non-empty")
        sentences.append(text)
    return sentences


def check_wav(data) -> Refused | None:
    """None when data is a complete PCM16 mono WAV; it comes from another process, so check every byte count."""
    try:
        data = bytes(data) if isinstance(data, (bytes, bytearray)) else None  # one plain snapshot of a subclass
    except Exception:
        data = None
    if data is None or not 44 <= len(data) <= MAX_WAV:
        return Refused("not WAV bytes of a sane size")
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return Refused("no RIFF/WAVE header")
    try:
        with wave.open(io.BytesIO(data), "rb") as stream:
            channels, width, rate, count = (stream.getnchannels(), stream.getsampwidth(),
                                            stream.getframerate(), stream.getnframes())
            frames = stream.readframes(count)
    except Exception as error:  # wave raises wave.Error, EOFError or struct.error on damaged chunks
        return Refused(f"unreadable WAV: {type(error).__name__}")
    if channels != 1 or width != 2:
        return Refused(f"not PCM16 mono ({channels} channel, {8 * width} bit)")
    if rate <= 0 or count <= 0 or len(frames) != count * 2:
        return Refused("empty or truncated audio")
    return None


def _target(out, root) -> Path | Refused:
    try:
        return allowed_dir(out, root)
    except Exception as error:  # a raising PathLike is refused like any bad path
        return Refused(f"refused path: {type(error).__name__}")


def _bad_name(name) -> Refused:
    """Refusal text without repr of a non-str value (a huge int or deep list raises in repr)."""
    shown = ascii(name[:40]) if type(name) is str else type(name).__name__
    return Refused(f"bad candidate: {shown}")


def _tick(clock) -> int | float:
    value = clock()
    if type(value) not in (int, float) or not math.isfinite(value):  # isfinite raises OverflowError on a huge int
        raise ValueError("clock gave no finite number")
    return value


def _check(folder: Path, root) -> None:
    """Refuse when folder now resolves elsewhere (a link swapped in during the run); run before every mkdir/unlink/open."""
    if _target(folder, root) != folder:  # shortcut: a swap after this check still races, re-check per op if candidates turn hostile
        raise OSError("folder changed during the run")


def _remove(path: Path, root) -> None:
    """Remove what is at path (a link itself, never its target)."""
    _check(path.parent, root)
    path.unlink(missing_ok=True)


def _write_new(path: Path, data: bytes, root) -> None:
    """Write data as a new file: a link at path is removed, never followed, and a swapped folder is refused."""
    _remove(path, root)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o644), "wb") as stream:  # O_EXCL: a link planted after the unlink fails
        stream.write(data)


def run_bench(candidates: dict, sentences, out=OUT, *, root=BUILD, clock=time.perf_counter) -> list[Row] | Refused:
    """Run every candidate on every sentence; write <out>/<candidate>/<NN>.wav and <out>/results.csv.

    out must resolve inside root (build/). A failing engine or a broken WAV makes that row "hata";
    the table is still written. Engines return buffered bytes, so first audio equals total time.
    A failing clock or a hostile argument refuses the whole run and leaves no results.csv.
    """
    try:
        return _run_bench(candidates, sentences, out, root, clock)
    except Exception as error:  # hostile inputs (raising __iter__, items, clock): refuse, never raise
        return Refused(f"run stopped: {type(error).__name__}")


def _run_bench(candidates, sentences, out, root, clock) -> list[Row] | Refused:
    if not isinstance(candidates, dict) or not isinstance(sentences, (list, tuple)):
        return Refused("candidates must be a dict and sentences a list")
    if not all(isinstance(text, str) for text in sentences):
        return Refused("every sentence must be text")
    if not callable(clock):
        return Refused("clock must be callable")
    target = _target(out, root)
    if isinstance(target, Refused):
        return target
    if not candidates or not sentences:  # an empty run must not replace the previous table with a bare header
        return Refused("name at least one candidate and one sentence")
    folders = {}
    for name, engine in candidates.items():
        if type(name) is not str or not _NAME.fullmatch(name) or not callable(engine):
            return _bad_name(name)
        folder = _target(target / name, target)  # inside out itself, so a link at out/<name> cannot reach a sibling
        if isinstance(folder, Refused):
            return folder
        folders[name] = folder
    (target / "results.csv").unlink(missing_ok=True)  # a run refused midway must not leave the old table as its result
    rows = [_one(name, engine, text, f"{number:02d}", folders[name], target, root, clock)
            for name, engine in candidates.items() for number, text in enumerate(sentences, 1)]
    table = io.StringIO()  # built whole first, so a failing row never leaves a half table on disk
    writer = csv.writer(table, lineterminator="\n")
    columns = [field.name for field in fields(Row)]
    writer.writerow(columns)
    for row in rows:
        writer.writerow(getattr(row, column) for column in columns)
    try:
        _check(target, root)
        target.mkdir(parents=True, exist_ok=True)
        _write_new(target / "results.csv", table.getvalue().encode("utf-8"), root)
    except OSError as error:
        return Refused(f"table not written: {type(error).__name__}")
    return rows


def _one(name, engine, text, sentence, folder, target, root, clock) -> Row:
    wav = folder / f"{sentence}.wav"
    started = _tick(clock)
    try:
        data = engine(text)
        data = bytes(data) if isinstance(data, (bytes, bytearray)) else data  # the checked bytes are the written bytes
        problem = check_wav(data)
        detail = problem.reason if problem else ""
    except (Exception, SystemExit) as error:  # any candidate failure (sys.exit too) is one "hata" row, never a crash
        data, detail = None, f"engine failed: {type(error).__name__}"
    seconds = _tick(clock) - started
    if not math.isfinite(seconds) or seconds < 0:  # a clock running backwards or overflowing refuses the run
        raise ValueError("clock gave no elapsed time")
    if not detail:
        try:
            _check(folder, root)  # before mkdir: a parent swapped during the engine call must not be followed
            folder.mkdir(parents=True, exist_ok=True)
            _write_new(wav, data, root)
        except OSError as error:
            detail = f"WAV not written: {type(error).__name__}"
    if detail:
        try:  # an old WAV next to a "hata" row would be heard as this run's result
            _remove(wav, root)
        except OSError:
            detail += " (old WAV left)"
        return Row(name, sentence, None, None, "", "hata", detail)
    return Row(name, sentence, seconds, seconds, wav.relative_to(target).as_posix(), "ok", "")


def process_engine(name, *, venv=VENV, models=MODELS, timeout=600.0) -> Engine | Refused:
    """Return an engine that runs <models>/<name>/run.py in its own process; the engine never raises."""
    if type(name) is not str or not _NAME.fullmatch(name):
        return _bad_name(name)
    if type(timeout) not in (int, float) or not 0 < timeout <= MAX_TIMEOUT:  # exact types: no bool, no hostile subclass
        return Refused(f"timeout must be 0 < seconds <= {MAX_TIMEOUT:g}")
    try:
        model = _target(Path(models) / name, models)  # also refuses reserved device names (con, nul, com1)
        python = Path(venv) / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    except Exception:  # None, a number or a raising PathLike
        return Refused("venv and models must be paths")
    if isinstance(model, Refused):
        return model

    def speak(text: str) -> bytes:
        try:
            done = subprocess.run(  # nosec B603 - fixed argv, no shell
                [str(python), "-I", str(model / "run.py"), str(model)],
                input=text.encode("utf-8"), capture_output=True, timeout=timeout, check=False,
            )
        except Exception:  # missing venv, timeout, unencodable text: the row becomes "hata"
            return b""
        # shortcut: stdout is buffered whole before the size check; stream it if a candidate floods it
        return done.stdout if done.returncode == 0 and len(done.stdout) <= MAX_WAV else b""

    return speak


def main(argv=None) -> int:
    try:
        return _main(sys.argv[1:] if argv is None else argv)
    except Exception as error:  # a hostile argv object (raising __iter__ or __hash__): exit 2, never a traceback
        print(f"refused: {type(error).__name__}")
        return 2


def _main(names) -> int:
    if not isinstance(names, (list, tuple)) or not names:
        print("usage: python -m dev.tts_bench.bench <candidate> [...]")
        return 2
    sentences = load_sentences()
    if isinstance(sentences, Refused):
        print(sentences.reason)
        return 2
    candidates = {}
    for name in names:
        engine = process_engine(name)
        if isinstance(engine, Refused):
            print(engine.reason)
            return 2
        candidates[name] = engine
    rows = run_bench(candidates, sentences)
    if isinstance(rows, Refused):
        print(rows.reason)
        return 2
    print(f"{sum(row.status == 'ok' for row in rows)}/{len(rows)} ok -> {OUT / 'results.csv'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
