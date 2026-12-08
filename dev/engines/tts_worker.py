"""TTS worker process (ENGINEWORKER2), ENGINEPROC1 frame protocol over stdin/stdout.

Runs in its own venv; only the service starts it. The repo never imports a
speech engine: the piper adapter imports it lazily, inside this process only.
Frame: 4-byte big-endian length + strict UTF-8 JSON. Request exactly
{"op":"tts","text":str} plus an optional int "rid"; reply exactly {"ok":true,"wav_b64":str} or
{"ok":false,"error":str}, plus that "rid" echoed unchanged. stdout carries only frames.
Usage: python tts_worker.py --adapter fake|piper --model-dir PATH [--voice NAME]
--voice (TTSENGINE1, ^[A-Za-z0-9_.-]{1,64}$) selects <model-dir>/NAME.onnx + NAME.onnx.json; absent: the first model.
"""

import argparse
import base64
import io
import json
import os
import re
import struct
import sys
import unicodedata
import wave
from pathlib import Path

OFFLINE_ENV = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}
os.environ.update(OFFLINE_ENV)  # before any adapter import

FRAME_CAP = 16 * 1024 * 1024
MAX_TEXT = 300
ERROR_CHARS = 200
EXIT_BAD_FRAME = 3
_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})
_HEADER = struct.Struct(">I")
_VOICE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _wav(frames, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return buf.getvalue()


def fake_adapter(model_dir, voice=None):
    """Test engine: 10 ms of PCM16 silence per character."""
    return lambda text: _wav(b"\x00\x00" * 160 * len(text))


def piper_adapter(model_dir, voice=None):
    """Skeleton: a speak callable, or "not_configured" when the model or package is missing.
    voice: only <model_dir>/<voice>.onnx (main checked the name); None: the first model with a sidecar."""
    try:
        models = [Path(model_dir) / f"{voice}.onnx"] if voice is not None else sorted(Path(model_dir).glob("*.onnx"))
    except (OSError, ValueError):
        return "not_configured"
    model = next((m for m in models if m.with_name(m.name + ".json").is_file()), None)
    if model is None:
        return "not_configured"
    try:
        from piper import PiperVoice  # GPL engine: imported only here, in the worker process
        voice = PiperVoice.load(str(model))
    except Exception:
        return "not_configured"

    def speak(text):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            voice.synthesize_wav(text, w)
        return buf.getvalue()

    return speak


ADAPTERS = {"fake": fake_adapter, "piper": piper_adapter}


def is_pcm16_mono(data):
    """True for a RIFF/WAVE whose RIFF size matches, fmt is PCM 1ch 16-bit and data is in bounds."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return False
    if struct.unpack_from("<I", data, 4)[0] != len(data) - 8:
        return False
    pos, fmt_ok = 12, False
    while pos + 8 <= len(data):
        cid, size = data[pos:pos + 4], struct.unpack_from("<I", data, pos + 4)[0]
        body = pos + 8
        if body + size > len(data):
            return False
        if cid == b"fmt ":
            if size < 16:
                return False
            tag, channels, _rate, _bps, _align, bits = struct.unpack_from("<HHIIHH", data, body)
            fmt_ok = (tag, channels, bits) == (1, 1, 16)
            if not fmt_ok:
                return False
        elif cid == b"data":
            return fmt_ok and size % 2 == 0
        pos = body + size + (size & 1)
    return False


def _no_dupes(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def parse_request(body):
    """The request text, or None when the frame body breaks the input contract."""
    got = _parse(body)
    return None if got is None else got[0]


def _parse(body):
    """(text, rid) - rid the request's int "rid" (ENGINEREQID1) or None - or None on a broken frame body."""
    try:
        obj = json.loads(body.decode("utf-8"), object_pairs_hook=_no_dupes)
    except (ValueError, RecursionError):  # ValueError covers UnicodeDecodeError and JSONDecodeError
        return None
    if type(obj) is not dict or set(obj) - {"rid"} != {"op", "text"} or obj["op"] != "tts" \
            or type(obj["text"]) is not str or ("rid" in obj and type(obj["rid"]) is not int):
        return None
    return obj["text"], obj.get("rid")


def answer(text, speak):
    """Reply dict for one well-formed request; never raises."""
    if len(text) > MAX_TEXT:
        return {"ok": False, "error": "too_long"}
    if not text or any(unicodedata.category(c) in _BAD_CATEGORIES for c in text):
        return {"ok": False, "error": "bad_text"}
    if isinstance(speak, str):
        return {"ok": False, "error": speak[:ERROR_CHARS]}
    try:
        wav = speak(text)
    except Exception:
        return {"ok": False, "error": "engine_error"}
    if type(wav) is not bytes or not is_pcm16_mono(wav):
        return {"ok": False, "error": "engine_error"}
    return {"ok": True, "wav_b64": base64.b64encode(wav).decode("ascii")}


def serve(inp, out, speak):
    """Answer frames until EOF: 0 at a frame boundary, EXIT_BAD_FRAME (no reply written) otherwise."""
    while True:
        head = inp.read(_HEADER.size)
        if not head:
            return 0
        if len(head) != _HEADER.size:
            return EXIT_BAD_FRAME
        (size,) = _HEADER.unpack(head)
        if size > FRAME_CAP:  # refuse before reading; size 0 fails parse_request
            return EXIT_BAD_FRAME
        body = inp.read(size)
        if len(body) != size:
            return EXIT_BAD_FRAME
        got = _parse(body)
        if got is None:
            return EXIT_BAD_FRAME
        reply = answer(got[0], speak)
        if got[1] is not None:  # echoed unchanged, so the service pairs this reply with its request
            reply["rid"] = got[1]
        reply = json.dumps(reply, ensure_ascii=True, allow_nan=False).encode("ascii")
        out.write(_HEADER.pack(len(reply)) + reply)
        out.flush()


def _voice(text):
    if not _VOICE.fullmatch(text):
        raise argparse.ArgumentTypeError("bad voice")  # never echo the value
    return text


def main(argv, inp, out):
    """Parse args (unknown adapter or bad voice -> 2 before stdin is read), load the adapter, serve; never raises."""
    parser = argparse.ArgumentParser(description="JARVIS TTS worker")
    parser.add_argument("--adapter", required=True, choices=sorted(ADAPTERS))
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--voice", type=_voice)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    speak = ADAPTERS[args.adapter](args.model_dir, args.voice)
    try:
        return serve(inp, out, speak)
    except OSError:
        return 1


if __name__ == "__main__":
    sys.stdout.flush()
    _frames = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)  # engine prints (Python or native) go to stderr; fd 1 carries only frames
    sys.exit(main(sys.argv[1:], sys.stdin.buffer, _frames))
