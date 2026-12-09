"""ENGINEPROC1 fake engine: plain Python, no engine package.

argv: <mode> <work dir>. Every start appends one line to <work dir>/spawns;
every request frame read appends its raw body as one line to <work dir>/requests.
"""
import base64
import json
import os
import struct
import subprocess
import sys
import time

MODE, WORK = sys.argv[1], sys.argv[2]
RID = [None]  # the last request's "rid" (ENGINEREQID1): every dict reply echoes it, except in "legacy" mode
LOADED_START = 1.5  # slow-stale / wrong-only reply this late, as a cold start on a loaded machine would (ENGINEREQID1FIX)


def wav(channels=1, bits=16, tag=1):
    data = b"\x00\x00" * 8
    fmt = struct.pack("<HHIIHH", tag, channels, 16000, 16000 * channels * bits // 8, channels * bits // 8, bits)
    body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


def send(obj=None, raw=None):
    if obj is not None and "rid" not in obj and RID[0] is not None and MODE != "legacy":
        obj = {**obj, "rid": RID[0]}
    body = raw if raw is not None else json.dumps(obj).encode("utf-8")
    sys.stdout.buffer.write(struct.pack(">I", len(body)) + body)
    sys.stdout.buffer.flush()


def read():
    head = sys.stdin.buffer.read(4)
    if len(head) < 4:
        sys.exit(0)
    body = sys.stdin.buffer.read(struct.unpack(">I", head)[0])
    with open(os.path.join(WORK, "requests"), "ab") as fh:
        fh.write(body + b"\n")
    req = json.loads(body)
    RID[0] = req.get("rid") if isinstance(req, dict) else None
    return req


def main():
    with open(os.path.join(WORK, "spawns"), "a", encoding="ascii") as fh:
        fh.write(f"{os.getpid()}\n")
    marker = os.path.join(WORK, "crashed")
    if MODE == "crash-once" and not os.path.exists(marker):
        open(marker, "w").close()
        read()
        sys.exit(4)
    for n in range(60 if MODE == "stderr-spam" else 0):
        sys.stderr.write(f"line {n}\n")
    sys.stderr.flush()
    if MODE == "orphan":  # leave a grandchild holding our stdin, outside the taskkill /T tree
        code = ("import subprocess,sys;p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],"
                "stdin=sys.stdin);open(sys.argv[1],'w').write(str(p.pid))")
        subprocess.Popen([sys.executable, "-c", code, os.path.join(WORK, "grandchild")], stdin=sys.stdin,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()
        time.sleep(120)
    if MODE in ("deaf", "half", "early"):  # stop reading stdin: never, after the header, or after answering unasked
        if MODE == "half":
            sys.stdin.buffer.read(4)
        elif MODE == "early":
            send({"ok": True, "wav_b64": base64.b64encode(wav()).decode("ascii")})
        time.sleep(120)
    while True:
        req = read()
        if MODE == "always-crash":
            sys.exit(4)
        elif MODE == "old-worker" and "rid" in req:  # dev/engines before ENGINEREQID1: unknown key set exits 3
            sys.exit(3)
        elif MODE == "mid-reply":  # header and half a body, then death with a plain crash code
            sys.stdout.buffer.write(struct.pack(">I", 64) + b'{"ok": true, ')
            sys.stdout.buffer.flush()
            sys.exit(1)
        elif MODE == "garbage":
            sys.stdout.buffer.write(b"\xff\xfe garbage bytes \x00\x01")
            sys.stdout.buffer.flush()
            time.sleep(60)
        elif MODE == "big":
            sys.stdout.buffer.write(struct.pack(">I", 17 * 1024 * 1024))
            sys.stdout.buffer.write(b"x" * (1024 * 1024))
            sys.stdout.buffer.flush()
            time.sleep(60)
        elif MODE == "zero":
            send(raw=b"")
        elif MODE == "hang":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with open(os.path.join(WORK, "grandchild"), "w", encoding="ascii") as fh:
                fh.write(str(child.pid))
            time.sleep(120)
        elif MODE == "extra-key":
            send({"ok": True, "text": "hi", "more": 1})
        elif MODE == "error":
            send({"ok": False, "error": "bad\x00 mic\u202e"})
        elif MODE == "twice":
            send({"ok": True, "text": "one"})
            send({"ok": True, "text": "stray"})
        elif MODE == "env":
            send({"ok": True, "text": json.dumps(sorted(os.environ))})
        elif MODE == "tts":
            send({"ok": True, "wav_b64": base64.b64encode(wav()).decode("ascii")})
        elif MODE == "detached":  # a detached grandchild whose parent exits: outside the taskkill /T tree
            code = ("import subprocess,sys;p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],"
                    "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
                    "creationflags=0x8|0x200 if sys.platform=='win32' else 0);open(sys.argv[1],'w').write(str(p.pid))")
            subprocess.Popen([sys.executable, "-c", code, os.path.join(WORK, "grandchild")],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()
            send({"ok": True, "text": req.get("path")})
        elif MODE == "flood":  # answer, then keep talking while idle
            send({"ok": True, "text": req.get("path")})
            for n in range(50):
                send({"ok": True, "text": f"stray {n}"})
            time.sleep(120)
        elif MODE == "stale-first":  # the previous request's rid first, then the real answer
            send({"ok": True, "text": "stale", "rid": req["rid"] - 1})
            send({"ok": True, "text": req.get("path")})
        elif MODE == "slow-stale":  # the first start never answers (timeout); later starts send that old rid first
            slow = os.path.join(WORK, "slow")
            if not os.path.exists(slow):
                open(slow, "w").close()
                time.sleep(120)
            time.sleep(LOADED_START)
            send({"ok": True, "text": "LEAK", "rid": req["rid"] - 1})
            send({"ok": True, "text": req.get("path")})
        elif MODE == "wrong-only":  # only a foreign rid, never its own: the request times out
            time.sleep(LOADED_START)
            send({"ok": True, "text": "x", "rid": req["rid"] + 1000})
            time.sleep(60)
        elif MODE == "stereo":
            send({"ok": True, "wav_b64": base64.b64encode(wav(channels=2)).decode("ascii")})
        else:
            send({"ok": True, "text": req.get("path") or req.get("text")})


main()
