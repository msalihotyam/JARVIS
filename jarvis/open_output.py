"""Open one output of a job in its default Windows app (AC3OPEN1).

Only a folder, or a document, picture or text file, inside the job's own
folder; programs, scripts and links never. The opener is passed in: nothing
here starts an app and nothing calls this yet. No public function raises:
every failure is a typed Refused(reason) and then nothing was opened, except
"not opened", where the opener itself failed.
"""

import os
import re
import stat

from jarvis import job_registry as jr

Refused = jr.Refused

# Closed on purpose: no type that can carry a script, a macro or a command (html, svg, docm, xls, csv, rtf, ...).
OPENABLE = frozenset({
    ".pdf", ".docx", ".xlsx", ".pptx",
    ".txt", ".md", ".log",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp",
})
_DRIVE = re.compile(r"[A-Za-z]:[\\/]")  # a plain local path: no UNC, \\?\, \\.\ or relative form


def open_output(root, path, opener):
    """None once opener(path) was called for the file or folder `path` in the job folder `root`, else Refused.

    Both are full paths as Windows itself spells them: one that goes through a
    link, "..", a short 8.3 name or a mapped drive is refused, not repaired. A
    folder is handed over with a trailing separator. An opener that raises or
    returns False did not open.
    """
    try:
        if type(root) is not str or type(path) is not str:
            return Refused("bad path")
        if not callable(opener):
            return Refused("bad opener")
        if _DRIVE.match(root) is None:
            return Refused("bad root")
        wanted, base = os.path.normcase(path), os.path.normcase(root)
        if wanted != base and not wanted.startswith(base + os.sep):
            return Refused("outside the job folder")
        if ":" in path[2:]:  # "a.txt:b.txt" names a hidden stream, not a file
            return Refused("bad path")
        if not stat.S_ISDIR(os.lstat(root).st_mode):
            return Refused("bad root")
        # shortcut: checked by name, so a swap between here and the opener is not seen; hold a handle if jobs turn hostile
        if os.path.normcase(os.path.realpath(path, strict=True)) != wanted:
            return Refused("not a plain path")
        info = os.lstat(path)
        if stat.S_ISDIR(info.st_mode):
            if ".{" in path:  # "x.{class id}" opens a shell object such as the Control Panel, not a folder
                return Refused("type not allowed")
            path += os.sep  # without it Windows may run "x.exe" for the folder "x"
        elif not stat.S_ISREG(info.st_mode) or os.path.splitext(path)[1].lower() not in OPENABLE:
            return Refused("type not allowed")
        elif info.st_nlink != 1:  # a hard link is a second name of a file that may live outside
            return Refused("not a plain path")
    except FileNotFoundError:
        return Refused("missing")
    except Exception:
        return Refused("io")
    try:
        opened = opener(path)
    except Exception:
        return Refused("not opened")
    return Refused("not opened") if opened is False else None
