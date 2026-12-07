"""TTS bench candidate wrapper for one Piper voice (TTSBENCHWRAP1).

Copy unchanged to build/tts_models/<name>/run.py next to exactly one <name>.onnx + <name>.onnx.json.
The bench starts it with the build/tts_venv Python (-I): UTF-8 text on stdin, one PCM16 mono WAV on
stdout at the voice's own rate. Exit 0 ok, 2 refused input, 3 model or package missing.
No network, no subprocess, no file writes: stdout only. Self-contained: -I puts no repo on sys.path.
"""

import io
import sys
import wave
from pathlib import Path

MAX_CHARS = 4000
MAX_BYTES = 4 * MAX_CHARS  # UTF-8 needs at most 4 bytes per character
OK, REFUSED, MISSING = 0, 2, 3


def read_text(stdin) -> str | None:
    """The stdin text, or None when it is empty, over MAX_CHARS or not strict UTF-8 (bounded read)."""
    raw = stdin.read(MAX_BYTES + 1)
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text if text.strip() and len(text) <= MAX_CHARS else None


def find_model(folder: Path) -> tuple[Path, Path] | None:
    """The single <x>.onnx with its <x>.onnx.json sidecar in folder; None for 0 or >1 models or no sidecar."""
    models = [path for path in folder.glob("*.onnx") if path.is_file()]
    if len(models) != 1:
        return None
    sidecar = models[0].with_name(models[0].name + ".json")
    return (models[0], sidecar) if sidecar.is_file() else None


def is_pcm16_mono(data: bytes) -> bool:
    try:
        with wave.open(io.BytesIO(data), "rb") as stream:
            count = stream.getnframes()
            return (stream.getnchannels() == 1 and stream.getsampwidth() == 2 and stream.getframerate() > 0
                    and count > 0 and len(stream.readframes(count)) == 2 * count)
    except Exception:  # wave.Error, EOFError, struct.error on a damaged result
        return False


def synthesize(text: str, model: Path, sidecar: Path) -> bytes | None:
    """WAV bytes from Piper, or None when the package, the model or the synthesis fails."""
    try:
        from piper import PiperVoice  # GPL engine: imported lazily, only in the candidate's venv

        voice = PiperVoice.load(str(model), config_path=str(sidecar))
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as out:  # in memory only; piper sets 1 channel, 16 bit, its own rate
            voice.synthesize_wav(text, out)
        data = buffer.getvalue()
    except Exception:
        return None
    return data if is_pcm16_mono(data) else None


def main(stdin=None, stdout=None) -> int:
    """Run once; never raises. Nothing reaches stdout unless the whole WAV is ready."""
    try:
        text = read_text(sys.stdin.buffer if stdin is None else stdin)
    except Exception:  # a closed or unreadable stdin is refused input
        text = None
    if text is None:
        print("refused: stdin must be 1..4000 characters of UTF-8 text", file=sys.stderr)
        return REFUSED
    try:
        pair = find_model(Path(__file__).parent)
    except OSError:
        pair = None
    data = synthesize(text, *pair) if pair else None
    if data is None:
        print("missing: one <name>.onnx + .onnx.json here and the piper package are needed", file=sys.stderr)
        return MISSING
    try:
        out = sys.stdout.buffer if stdout is None else stdout
        out.write(data)
        out.flush()
    except Exception:  # the reader went away: not ok, but neither input nor model is at fault
        return 1
    return OK


if __name__ == "__main__":
    sys.exit(main())
