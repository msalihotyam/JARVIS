"""OFFICESRC1: the text of one attached PDF, read in a short-lived child with a time and a memory limit.

QtPdf holds every thread while it reads a page and can end its whole process, so it never runs in the service.
The child opens the file by itself and checks path and hash again. A child that ended, was too slow or gave no
whole answer is Refused("unreadable"). Nothing here writes, and no public function raises.
"""

import ctypes
import hashlib
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

from jarvis import app_home, cmd_run, owned_process, pdf_read, run_spec

SECONDS = 30.0
MEMORY = 512 * 1024 * 1024
_CAP = 12 * pdf_read.MAX_CHARS + 1_000_000  # every character as two \uXXXX (outside the BMP), and the frame
_REASON = re.compile(r"[a-z_:]{1,64}")


def plain_file(path):
    """Whether path is an existing regular file on a drive of this computer, reached without any link.

    A drive letter that stands for a folder (subst) is a link too: the real path has another drive.
    """
    try:
        return (app_home.plain_local(path) and not app_home._through_link(path)
                and _drive(os.path.realpath(path, strict=True)) == _drive(path)
                and stat.S_ISREG(os.lstat(path).st_mode))
    except Exception:
        return False


def _drive(path):
    return os.path.splitdrive(path)[0].casefold()


def read(path, sha256):
    """-> PdfText or pdf_read.Refused of the file at path, when its bytes have this hash."""
    try:
        argv = [sys.executable, "-B", "-m", "jarvis.attached_pdf", path, sha256]
        child = cmd_run.spawn_owned(argv, str(Path(__file__).resolve().parents[1]), memory=MEMORY)
        if type(child) is str or not _limited(child):
            return pdf_read.Refused("unreadable")
        done = run_spec._collect(child, SECONDS, _CAP, time.monotonic)
        if done.exit_code != 0 or done.truncated:  # no exit code: too slow or lost
            return pdf_read.Refused("unreadable")
        reason, *parts = json.loads(done.stdout)
        if reason is not None:
            return pdf_read.Refused(reason if _REASON.fullmatch(reason) else "unreadable")
        return pdf_read.PdfText(*(tuple(p) if type(p) is list else p for p in parts))
    except Exception:
        return pdf_read.Refused("unreadable")


def _limited(child):
    """Whether the child's job has the memory cap and ends with this process; a child without them ends now."""
    done = False
    try:
        limits = owned_process._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        done = (bool(child.job)  # job 0 would ask for the job of this process
                and bool(owned_process._kernel32.QueryInformationJobObject(
                    child.job, owned_process._JOB_EXTENDED_LIMIT, ctypes.byref(limits), ctypes.sizeof(limits), None))
                and limits.BasicLimitInformation.LimitFlags == owned_process._JOB_KILL_ON_CLOSE | 0x100  # PROCESS_MEMORY
                and limits.ProcessMemoryLimit == MEMORY)
    finally:
        if not done:
            child.kill_tree()
    return done


def _answer(path, sha256):
    if not plain_file(path):
        return ["unsafe_path"]
    with open(path, "rb") as file:
        data = file.read(pdf_read.MAX_BYTES + 1)
    if len(data) > pdf_read.MAX_BYTES:
        return ["too_large"]
    if hashlib.sha256(data).hexdigest() != sha256:
        return ["sha_mismatch"]
    got = pdf_read.read_pdf(data)
    if isinstance(got, pdf_read.Refused):
        return [got.reason]
    return [None, got.page_count, got.pages, got.no_text_pages, got.left_out]


if __name__ == "__main__":
    print(json.dumps(_answer(*sys.argv[1:])))
