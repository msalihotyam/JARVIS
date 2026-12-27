"""Brain tool server entry (BRAINTOOLSRV1B).

``python -m jarvis.brain_serve --root <brain root> --home <service root> --record <file>``
starts the brain tool server's stdio MCP loop with the real read-only tools and
the talk box store as its ``propose`` writer, nothing more. All three flags are
required, once each. ``--record`` is the session's tool call record (BRAINRECORD1):
a start line, one JSON line per tool call and an end line with the counts,
in a new file (an existing --record is refused); a record that cannot be written is counted and never stops the server.
``--turn <manifest> --att-root <dir>`` (BRAINVIEWSRV1) come together or not at all; with them the
viewer reads that turn manifest, without them every view is no_attachment. An .xlsx of that turn
(XLSXFROM1) is shown as its cell text, after the outbound text gate: a hit is "dora" and the book is
neither read nor edited.
``--out-root <dir>`` (BRAINOUT1, optional, once) is write_output's folder; it must be
absolute and never equal to, inside or around the repo, data, ~\\.jarvis, --root or --home (in a
marked copy also the main checkout and its data; a broken home marker refuses every folder),
nor under a protected name (the brain's refused list: data, .git, .env*, key/cert/db files)
(checked before anything starts; the folder is made on the first write). Without it every
write_output answers no_output_root. A refused --out-root is dropped with one stderr line and the
server still runs without it (BRAINOUTCHIP1RFIX3). Any other refusal is exit 2 with one stderr line and no server. stdout carries only
the server's bytes; diagnostics never include file contents. The bait token (HONEYTOK1) is read
from its reserved file under --root, never from argv or env. The only env reads are
the user home (~\\.jarvis, and brain_out's default root constant). web_search (WEB1) gets the
research searcher with its defaults: the one tool that egresses, each query screened for Dora
data first; it is built lazily, so starting the server makes no network call.
"""

from __future__ import annotations

import sys
from pathlib import Path

from jarvis import app_home, brain_honey, brain_out, brain_record, brain_tools, brain_view, card_command, talk_box_store

FLAGS = ("--root", "--home", "--record")
PAIR = ("--turn", "--att-root")  # BRAINVIEWSRV1: the turn manifest and the attachment root, both or neither
OUT = ("--out-root",)  # BRAINOUT1: optional
USAGE = ("brain_serve: usage: --root <brain root> --home <service root> --record <file>"
         " [--out-root <dir>] [--turn <file> --att-root <dir>]")


def main(argv=None, *, stdin=None, stdout=None, stderr=None, serve=None) -> int:
    err = sys.stderr if stderr is None else stderr
    try:
        return _main(sys.argv[1:] if argv is None else argv, stdin, stdout, err, serve)
    except Exception:  # fail closed: one line, no traceback
        _say(err, "brain_serve: internal error")
        return 2


def _main(argv, stdin, stdout, err, serve) -> int:
    flags = _parse(argv)
    if flags is None:
        return _say(err, USAGE)
    root = _folder(flags["--root"])
    if root is None:
        return _say(err, "brain_serve: --root must be an existing absolute folder")
    honey = brain_honey.load(str(root))
    if type(honey) is brain_honey.Refused:
        if honey.reason != "missing":
            return _say(err, "brain_serve: bait refused")
        honey = None  # no bait file: the brain cannot learn a token that is not there
    home = _folder(flags["--home"])
    if home is None:
        return _say(err, "brain_serve: --home must be an existing absolute folder")
    record = _lexical(flags["--record"])
    if record is None or not record.parent.is_dir():
        return _say(err, "brain_serve: --record parent folder must exist")
    if record.exists() or record.is_symlink():  # a stale session's record must never pass as this one's
        return _say(err, "brain_serve: --record must be a new file")
    view = (None, None)  # without the pair every view answers no_attachment
    if "--turn" in flags:
        turn = _lexical(flags["--turn"])  # the manifest itself may not exist yet
        if turn is None or not turn.parent.is_dir():
            return _say(err, "brain_serve: --turn parent folder must exist")
        att = _folder(flags["--att-root"])
        if att is None:
            return _say(err, "brain_serve: --att-root must be an existing absolute folder")
        view = (str(turn), str(att))
    viewer = _TextOnly(brain_view.Viewer(*view))
    writer, dropped = None, False  # without --out-root every write_output answers no_output_root
    if "--out-root" in flags:
        out = _lexical(flags["--out-root"])
        repo = Path(__file__).resolve().parents[1]
        main = app_home.find(repo)  # the main checkout when this is a marked copy, else repo itself
        forbidden = [str(repo), str(repo / "data"), str(Path.home() / ".jarvis"), str(root), str(home)]
        if type(main) is app_home.Home:
            forbidden += [str(main.path), str(main.path / "data")]
        # BRAINOUTCHIP1RFIX3: a refused root is dropped, not fatal - the ask goes on, write_output answers no_output_root
        dropped = (type(main) is not app_home.Home or out is None
                   or brain_out.root_refusal(str(out), forbidden, brain_tools.protected_name) is not None)
        writer = None if dropped else brain_out.OutputFolder(str(out))
    store = talk_box_store.open_box(str(home), turn=viewer.turn)  # PROPOSEDEDUPE1: dedupe per turn id
    if type(store) is talk_box_store.Refused:
        return _say(err, "brain_serve: home refused: " + store.reason)
    if dropped:  # said only once the server will run, so a fatal refusal stays one stderr line
        _say(err, "brain_serve: --out-root dropped: it must be an absolute folder outside the repo,"
                  " data, ~\\.jarvis, --root, --home and the protected names")
    from jarvis import brain_web  # WEB1: lazy; the searcher builds its adapter only on a screened query

    searcher = brain_web.make_searcher()
    commander = card_command.make_client(str(home / "talk" / "state" / "command_box"))
    run = brain_tools.serve if serve is None else serve
    hook = brain_record.Writer(str(record))  # failures counted, never raised
    try:
        hook.start()  # the header: a zero-call session still leaves a whole record
        session = run(sys.stdin.buffer if stdin is None else stdin, sys.stdout.buffer if stdout is None else stdout,
                      brain_tools.real_tools(str(root), store, viewer, writer, honey, searcher, commander), hook)
        calls = sum(session.stats()["calls"].values())
    except BaseException:  # interrupt or failure: the call count is unproven, so no end line (read() -> no_end)
        hook.close(seal=False)
        raise
    hook.close(seal=calls == hook.calls)  # a counted call that missed the hook never leaves a sealed record
    return 0


class _TextOnly:
    """PROPOSEDEDUPE1: every turn now has a manifest; one with no attachment still answers no_attachment.
    XLSXFROM1: an attached .xlsx is viewed as its gated text, and its bytes are write_output's source.
    OFFICESRC2: the text of an attached .docx, .pdf or .pptx is passed on as the viewer gives it."""

    def __init__(self, inner):
        self._inner = inner
        self.turn = inner.turn

    def view(self, attachment_id, turn):
        """(mime, base64) of an image, the text of a sheet, or a Refused."""
        refused = self._empty(turn)
        if refused is not None:
            return refused
        out = self._inner.view(attachment_id, turn)
        if type(out) is not brain_view.Refused or out.reason != "unsupported":
            return out
        data = self._inner.read_xlsx(attachment_id, turn)  # no image: a sheet, or refused again
        if type(data) is not bytes:
            return data
        text = brain_out.sheet_text(data)
        return text if type(text) is str else brain_view.Refused(text.code)

    def read_xlsx(self, attachment_id, turn):
        """The bytes of an attached .xlsx, or a Refused; no book the text gate hits or cannot judge."""
        refused = self._empty(turn)
        if refused is not None:
            return refused
        data = self._inner.read_xlsx(attachment_id, turn)
        if type(data) is not bytes:
            return data
        text = brain_out.sheet_text(data)  # refused for whatever reason: nobody judged the text of this book
        return data if type(text) is str else brain_view.Refused(text.code)

    def read_text(self, attachment_id, turn, honey):
        """The Document of an attached .docx, .pdf or .pptx, or a Refused."""
        refused = self._empty(turn)
        return self._inner.read_text(attachment_id, turn, honey) if refused is None else refused

    def _empty(self, turn):
        if type(turn) is not str:
            return brain_view.Refused("turn_changed")
        try:
            manifest = self._inner._read_manifest()
        except Exception:
            manifest = None
        if manifest is not None and manifest[0] == turn and not manifest[1]:
            return brain_view.Refused("no_attachment")
        return None


def _parse(argv):
    if type(argv) not in (list, tuple) or len(argv) not in range(2 * len(FLAGS), 2 * len(FLAGS + PAIR + OUT) + 1, 2):
        return None
    flags = {}
    for flag, value in zip(argv[0::2], argv[1::2]):
        if flag not in FLAGS + PAIR + OUT or flag in flags or type(value) is not str:
            return None  # unknown, extra or repeated
        flags[flag] = value
    # the pair comes together or not at all; --out-root may join either
    return flags if set(flags) - set(OUT) in (set(FLAGS), set(FLAGS + PAIR)) else None


def _lexical(text):
    """Absolute, no "..", not UNC (or \\\\?\\ / \\\\.\\): a Path, else None. No filesystem access."""
    if not text or "\x00" in text or text[:2] in ("\\\\", "//", "\\/", "/\\"):
        return None
    path = Path(text)
    if not path.is_absolute() or ".." in path.parts:
        return None
    return path


def _folder(text):
    path = _lexical(text)
    return path if path is not None and path.is_dir() else None


def _say(err, line) -> int:
    try:
        err.write(line + "\n")
        err.flush()
    except Exception:
        pass
    return 2


if __name__ == "__main__":
    sys.exit(main())
