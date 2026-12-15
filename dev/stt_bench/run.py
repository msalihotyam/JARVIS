"""Run real STT engines offline over the bench corpus and write one markdown table.

Usage: python -m dev.stt_bench.run --audio DIR --engines faster-whisper:<model-dir>,... --out build/stt_bench/<name>.md
"""

import argparse
import csv
import gc
import math
import os
import re
import statistics
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from dev.stt_bench import bench, engines  # noqa: E402
from jarvis.talk_glossary import Glossary  # noqa: E402

OUT_DIR = ROOT / "build" / "stt_bench"
_OUT_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\.md")
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"{kind}{n}" for kind in ("COM", "LPT") for n in range(10)}
COLUMNS = ("engine", "status", "WER", "terms", "terms+glossary", "median s", "p90 s",
           "ok", "missing", "failed", "peak GPU MB")


class OutRefused(ValueError):
    """The output path is outside build/stt_bench or not a plain markdown name."""


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _confine(raw: Path) -> Path:
    """Return build/stt_bench/<name> for raw, or raise OutRefused if it is a link, a hard link or elsewhere."""
    try:
        path = raw if raw.is_absolute() else ROOT / raw
        if _is_link(OUT_DIR.parent) or _is_link(OUT_DIR):
            raise OutRefused("output folder is a link")
        resolved = path.resolve()
        expected = OUT_DIR.resolve()
        # resolve() cannot see a hard link, so a file with a second name is refused outright; so is a folder.
        linked = _is_link(path) or (path.stat().st_nlink > 1 if path.is_file() else path.exists())
    except (OSError, ValueError) as error:
        raise OutRefused(str(error)) from error
    if os.path.normcase(str(resolved)) != os.path.normcase(str(expected / raw.name)) or linked:
        raise OutRefused("output must be directly under build/stt_bench")
    return expected / raw.name


def check_out(out: str) -> Path:
    """Return the output path, or raise OutRefused for anything but build/stt_bench/<plain-name>.md."""
    raw = Path(out)
    if not _OUT_NAME.fullmatch(raw.name) or raw.stem.upper() in _RESERVED:
        raise OutRefused("output name must be a plain <name>.md")
    return _confine(raw)


def _check_private(private: Path, home: Path) -> None:
    """Raise OutRefused unless the private folder sits directly in home (the unlinked build/stt_bench)."""
    try:
        moved = _is_link(OUT_DIR.parent) or _is_link(OUT_DIR) or _is_link(private)
        parent = private.resolve().parent
    except (OSError, ValueError) as error:
        raise OutRefused(str(error)) from error
    if moved or os.path.normcase(str(parent)) != os.path.normcase(str(home)):
        raise OutRefused("output folder moved during the run")


def _mean(values):
    return statistics.fmean(values) if values else None


def _p90(values):
    return sorted(values)[math.ceil(0.9 * len(values)) - 1] if values else None


def _cell(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.3f}"
    text = "".join(char if char.isprintable() else "?" for char in str(value))
    return text.replace("\\", "\\\\").replace("|", "\\|")


def _row(name, status, results=(), peak=None):
    ok = [row for row in results if row.status == "ok"]
    seconds = [row.seconds for row in ok]
    counts = [sum(row.status == kind for row in results) for kind in ("ok", "missing", "failed")]
    return (name, status, _mean([row.word_error_rate for row in ok]), _mean([row.term_hit_rate for row in ok]),
            _mean([row.corrected_term_hit_rate for row in ok if row.corrected_term_hit_rate is not None]),
            statistics.median(seconds) if seconds else None, _p90(seconds), *counts, peak)


def _recording(engine, texts):
    """An engine view that keeps each timed transcript by phrase id (the warm-up uses the engine itself)."""
    def transcribe(audio_path, terms):
        transcript, seconds = engine.transcribe(audio_path, terms)
        texts[audio_path.stem] = transcript
        return transcript, seconds
    return types.SimpleNamespace(transcribe=transcribe)


def _add_text(scratch, texts, corrected):
    """Append the engine's raw text and the corrected text to every csv row; empty when the phrase was not ok."""
    with open(scratch, encoding="utf-8", newline="") as written:
        rows = list(csv.reader(written))
    rows[0] += ["hypothesis", "corrected"]
    for row in rows[1:]:
        text = texts.get(row[0])
        row += ["", ""] if text is None else [text, corrected.get(text, "")]
    # a lone surrogate from an engine cannot be UTF-8: it is written escaped instead of costing the file
    with open(scratch, "w", encoding="utf-8", errors="backslashreplace", newline="") as output:
        csv.writer(output, lineterminator="\n").writerows(rows)


def _run_one(name, factory, phrases, audio_dir, csv_path, corrector):
    wavs = [audio_dir / f"{phrase.id}.wav" for phrase in phrases]
    if not any(wav.is_file() for wav in wavs):
        return _row(name, "missing")[:7] + (0, len(phrases), 0, None)  # no audio: never load the model
    try:
        engine = factory(name)
    except (engines.EngineNotInstalled, ImportError):
        return _row(name, "not installed")
    except engines.EngineRefused:
        return _row(name, "refused")
    except Exception:  # A model that fails to load gets its row; the next engine still runs.
        return _row(name, "load failed")
    try:
        first = next(phrase for phrase, wav in zip(phrases, wavs) if wav.is_file())
        try:
            engine.transcribe(audio_dir / f"{first.id}.wav", first.terms)  # warm-up, never timed
        except Exception:  # e.g. a missing CUDA DLL: further calls on that engine can block forever, so stop here
            return _row(name, "warm-up failed")
        # bench writes into a private folder; the name is confined only at the move, and os.replace never
        # follows a link at the destination, so one planted while transcription runs is not written through.
        home = _confine(csv_path).parent  # the folder links again: the model load may have taken long enough to swap them
        with tempfile.TemporaryDirectory(dir=OUT_DIR, ignore_cleanup_errors=True) as private:
            scratch = Path(private) / "out.csv"
            _check_private(Path(private), home)  # nothing is created until the fresh folder is known to be ours
            # created exclusively and held open (no delete sharing on Windows), so the name cannot be swapped for a link
            with open(scratch, "x", encoding="utf-8"):
                _check_private(Path(private), home)  # held open from here, the folders on its path cannot be renamed
                texts, corrected = {}, {}

                def correct(text):
                    corrected[text] = fixed = corrector(text)
                    return fixed

                results = bench.run_benchmark(_recording(engine, texts), phrases, audio_dir, scratch, corrector=correct)
                _add_text(scratch, texts, corrected)
            try:
                os.replace(scratch, _confine(csv_path))
                status = "ok"
            except OSError:  # read-only or held open: the scores stay, the next engine and the table still run
                status = "csv failed"
        try:
            peak = getattr(engine, "peak_gpu_mb", lambda: None)()
        except Exception:  # a metrics error costs only its cell
            peak = None
        return _row(name, status, results, peak)
    finally:
        try:
            getattr(engine, "close", lambda: None)()
        except Exception:  # the release and the next engine still go ahead
            pass
        del engine
        gc.collect()


def run(audio_dir, names, out, *, factory=None, corrector=None) -> str:
    """Run each engine in turn, releasing it before the next; write and return the table."""
    target = check_out(str(out))
    csvs = [_confine(target.with_name(f"{target.stem}-{index}.csv")) for index in range(1, len(names) + 1)]
    if factory is None:
        # the real engines need the venv's checked cuBLAS/cuDNN folders; CTranslate2 loads cuBLAS lazily by a plain
        # PATH search that add_dll_directory does not reach, so they also go first on this process's PATH
        from dev.engines import stt_worker

        stt_worker._add_nvidia_dll_dirs()
        os.environ["PATH"] = os.pathsep.join([*stt_worker._DLL_DIRS, os.environ.get("PATH", "")])
        factory = engines.create
    if corrector is None:
        glossary = Glossary.load()
        corrector = lambda text: glossary.correct(text)[0]  # noqa: E731
    phrases = bench.load_phrases()
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = [_run_one(name, factory, phrases, Path(audio_dir), csv, corrector) for name, csv in zip(names, csvs)]
    lines = ["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
    lines += ["| " + " | ".join(map(_cell, row)) + " |" for row in rows]
    table = "\n".join(lines) + "\n"
    _confine(target).write_text(table, encoding="utf-8", newline="\n")
    return table


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audio", required=True)
    parser.add_argument("--engines", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        print(run(args.audio, [name for name in args.engines.split(",") if name], args.out), end="")
    except OutRefused as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    except OSError as error:  # e.g. the table is read-only or held open
        print(f"failed: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
