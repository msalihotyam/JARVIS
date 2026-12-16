"""ENGINEWORKER1: STT worker run by the service's ENGINEPROC1 adapter inside its own venv.

stdin/stdout carry only frames: a 4-byte big-endian length plus strict JSON. The engine library
loads lazily inside its adapter function; nothing under jarvis/ imports this file.
"""

import os

# Before any adapter import: a hub download attempt fails instead of reaching the network.
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["HF_DATASETS_OFFLINE"] = "1"

import argparse  # noqa: E402
import glob  # noqa: E402
import json  # noqa: E402
import stat  # noqa: E402
import struct  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

FRAME_CAP = 16 * 1024 * 1024
PATH_CAP = 4096
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _plain_dir(path: str) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & _REPARSE


_DLL_DIRS: dict = {}  # folder -> add_dll_directory handle; a retried engine load never re-adds a folder


def _add_nvidia_dll_dirs() -> None:
    """STTDLL1: on Windows put the venv's NVIDIA wheel DLL folders (cublas, cudnn) on the DLL search path; none = no-op."""
    if os.name != "nt":
        return
    lib = os.path.join(sys.prefix, "Lib")
    site = os.path.join(lib, "site-packages")
    nvidia = os.path.join(site, "nvidia")
    # Every step below the prefix must be plain: a junction at any of them could pull DLLs from outside the venv.
    if not (_plain_dir(lib) and _plain_dir(site) and _plain_dir(nvidia)):
        return
    old_path, head = os.environ.get("PATH"), []
    for folder in sorted(glob.glob(os.path.join(glob.escape(nvidia), "*", "bin"))):
        if folder not in _DLL_DIRS and _plain_dir(os.path.dirname(folder)) and _plain_dir(folder):
            _DLL_DIRS[folder] = os.add_dll_directory(folder)
            # STTDLL2: CTranslate2 loads cuBLAS/cuDNN with a plain LoadLibrary that ignores add_dll_directory.
            head.append(folder)
            os.environ["PATH"] = os.pathsep.join(head + ([old_path] if old_path else []))


def _faster_whisper(model_dir: Path):
    _add_nvidia_dll_dirs()
    from faster_whisper import WhisperModel

    model = WhisperModel(str(model_dir), device="auto", compute_type="default", local_files_only=True)

    def transcribe(audio_path: Path) -> str:
        segments, _info = model.transcribe(str(audio_path), language="tr")
        return " ".join(segment.text.strip() for segment in segments)

    return transcribe


# name -> loader(model_dir) -> transcribe(audio_path) -> str. Tests pass their own table to main().
ADAPTERS = {"faster_whisper": _faster_whisper}


class _BadFrame(Exception):
    pass


def _read_exact(stream, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            break
        data += chunk
    return data


def _no_duplicates(pairs):
    keys = [key for key, _value in pairs]
    if len(set(keys)) != len(keys):
        raise _BadFrame("duplicate key")
    return dict(pairs)


def _read_request(stream):
    """Return the request path, None on clean EOF; raise _BadFrame on anything else."""
    got = _read(stream)
    return None if got is None else got[0]


def _read(stream):
    """(path, rid) - rid the request's int "rid" (ENGINEREQID1) or None - None on clean EOF; else _BadFrame."""
    header = _read_exact(stream, 4)
    if not header:
        return None
    if len(header) != 4:
        raise _BadFrame("short header")
    (size,) = struct.unpack(">I", header)
    if size > FRAME_CAP:
        raise _BadFrame("frame over cap")
    body = _read_exact(stream, size)
    if len(body) != size:
        raise _BadFrame("short body")
    try:
        request = json.loads(body.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError) as error:
        raise _BadFrame("not json") from error
    if not isinstance(request, dict) or set(request) - {"rid"} != {"op", "path"}:
        raise _BadFrame("key set")
    path, rid = request["path"], request.get("rid")
    if request["op"] != "stt" or not isinstance(path, str) or len(path) > PATH_CAP or "\0" in path:
        raise _BadFrame("field")
    if "rid" in request and type(rid) is not int:
        raise _BadFrame("rid")
    try:
        path.encode("utf-8")
    except UnicodeEncodeError as error:
        raise _BadFrame("surrogate") from error
    return path, rid


def _check_path(raw: str, root: str):
    """Return (path, None) for a regular file strictly under root, else (None, error code)."""
    if not os.path.isabs(raw) or ".." in raw.replace("\\", "/").split("/"):
        return None, "path_outside"
    try:
        full = os.path.abspath(raw)
        inside = os.path.commonpath([os.path.normcase(root), os.path.normcase(full)]) == os.path.normcase(root)
        if not inside or os.path.normcase(full) == os.path.normcase(root):
            return None, "path_outside"
        current = root
        # Plain string steps: os.path.join would let a "C:" part replace the root.
        for part in os.path.relpath(full, root).split(os.sep):
            current = current + os.sep + part
            info = os.lstat(current)
            # A symlink or junction anywhere below the root could lead outside it.
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE:
                return None, "path_outside"
    except (OSError, ValueError):
        return None, "path_outside"
    if not stat.S_ISREG(info.st_mode):
        return None, "not_a_file"
    return Path(full), None


def _frame(payload: dict, rid=None) -> bytes:
    if rid is not None:  # echoed unchanged, so the service pairs this reply with its request
        payload = {**payload, "rid": rid}
    body = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
    if len(body) > FRAME_CAP:
        return _frame({"ok": False, "error": "reply_too_large"}, rid)
    return struct.pack(">I", len(body)) + body


def _answer(raw: str, root: str, state: dict, rid=None) -> bytes:
    return _frame(_reply(raw, root, state), rid)


def _note(error: str, exc: BaseException) -> None:
    """One stderr line per failed load or transcribe: the class and its OS code only (the message can hold paths)."""
    code = next((f" {k}={v}" for k in ("winerror", "errno") if isinstance(v := getattr(exc, k, None), int)), "")
    try:
        sys.stderr.write(f"{error} {type(exc).__name__}{code}\n")
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError):  # a missing or closed stderr never turns the reply into a crash
        pass


def _reply(raw: str, root: str, state: dict) -> dict:
    path, error = _check_path(raw, root)
    if error is not None:
        return {"ok": False, "error": error}
    if state["engine"] is None:
        try:
            state["engine"] = state["loader"](state["model_dir"])
        except Exception as exc:  # an import failure or an offline download refusal is an error reply, never a crash
            _note("engine_unavailable", exc)
            return {"ok": False, "error": "engine_unavailable"}
    try:
        text = state["engine"](path)
    except Exception as exc:
        _note("engine_failed", exc)
        return {"ok": False, "error": "engine_failed"}
    if not isinstance(text, str):
        return {"ok": False, "error": "bad_engine_output"}
    return {"ok": True, "text": text}


def _spool_root(value: str):
    try:
        resolved = os.path.normcase(os.path.realpath(value))
        if os.path.isabs(value) and os.path.isdir(value) and resolved == os.path.normcase(value):
            return value
    except (OSError, ValueError):
        pass
    return None


def main(argv=None, stdin=None, stdout=None, adapters=None) -> int:
    """Serve frames until clean EOF (0); 2 = bad arguments, 3 = bad frame, 4 = stdout write failed."""
    adapters = ADAPTERS if adapters is None else adapters
    parser = argparse.ArgumentParser(prog="stt_worker", add_help=False, allow_abbrev=False)
    for name in ("--adapter", "--model-dir", "--spool-root"):
        parser.add_argument(name, required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2
    root = _spool_root(args.spool_root)
    if args.adapter not in adapters or root is None:
        return 2
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout.buffer if stdout is None else stdout
    state = {"loader": adapters[args.adapter], "model_dir": Path(args.model_dir), "engine": None}
    while True:
        try:
            got = _read(stdin)
        except (_BadFrame, OSError):
            return 3
        if got is None:
            return 0
        try:
            stdout.write(_answer(got[0], root, state, got[1]))
            stdout.flush()
        except OSError:
            return 4


def serve(adapters=None) -> int:
    """Process entry: frames go to a private copy of fd 1; fd 1 itself now points at stderr, so stray prints stay off it."""
    out = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(out.fileno(), os.O_BINARY)
    return main(stdin=sys.stdin.buffer, stdout=out, adapters=adapters)


if __name__ == "__main__":
    sys.exit(serve())
