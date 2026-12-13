"""PROMOTE1A2: insert-only store of typed operation runs and promotions (K184/K190).

One additive table in the same SQLite file (created by connect(), no schema
version change). Each row is one event for a typed operation key, the exact
"op:<name>|in:<folder>" text jarvis.typed_ops.shape_key builds: an approved run
that verified (approved_ok) or failed (approved_failed), a rejection, a
promotion or a revocation. Rows are only ever inserted; nothing is changed or
removed. A key earns a promotion question after N approved_ok runs with no
rejection or failure since its last revocation, and a promoted row is stored
only then (record()/promote() refuse it otherwise: not_earned, or
already_promoted while the key is promoted).

Only a typed operation key is accepted (K184): shell text, a command shape and
any risk class id (cmd_plain, cmd_silent_allow, always-card, forbidden, admin)
are refused by every function, whatever their risk.

Pure functions over a caller's connection; the caller passes ts (no clock).
No public function raises: record()/connect() return Refused, the readers
return 0 / False on any bad input or database error (fail closed).
"""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from dataclasses import dataclass

N = 5
MAX_KEY_CHARS = 512
MAX_TS_CHARS = 64
TABLE_NAME = "cmd_shape_events"
EVENTS = frozenset({"approved_ok", "approved_failed", "rejected", "promoted", "revoked"})
# the op names jarvis.typed_ops.shape_key can return
OPS = frozenset({"list_dir", "read_file", "search_text", "write_file", "copy_file", "git_status", "git_log",
                 "git_diff", "git_show", "launch_app", "run_script"})
_BUSY_TIMEOUT_S = 5.0
_KEY = re.compile(r"op:([a-z_]+)\|in:([A-Z]:(?:\\[^\\]+)+)")
# a folder part as typed_ops leaves it: no lower-case ASCII (upper-cased), no reserved or control character
_SEG_BAD = re.compile(r'[a-z<>"|?*/:\x00-\x1f]|~\d')
# typed_ops' device-name pattern; its re.S only matters for a newline, which _SEG_BAD already refuses
_DEV = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])[ .]*(?:\..*)?")
_INSERT = "INSERT INTO cmd_shape_events (ts, shape_key, event) VALUES (?, ?, ?)"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cmd_shape_events (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    shape_key TEXT NOT NULL,
    event TEXT NOT NULL CHECK (event IN ('approved_ok', 'approved_failed', 'rejected', 'promoted', 'revoked'))
);
CREATE INDEX IF NOT EXISTS idx_cmd_shape_events_key ON cmd_shape_events(shape_key, id)
"""


@dataclass(frozen=True)
class Refused:
    reason: str


def _text_ok(value, limit):
    if type(value) is not str or not value or len(value) > limit:
        return False
    try:
        value.encode("utf-8")  # a lone surrogate cannot be bound
    except UnicodeError:
        return False
    return True


def is_typed_key(key) -> bool:
    """True only for text in the exact typed_ops.shape_key format, at most MAX_KEY_CHARS long."""
    if not _text_ok(key, MAX_KEY_CHARS):
        return False
    m = _KEY.fullmatch(key)
    if m is None or m.group(1) not in OPS:
        return False
    for seg in m.group(2).split("\\")[1:]:
        if (seg in (".", "..") or seg != seg.strip(" ") or seg.endswith(".") or _SEG_BAD.search(seg)
                or _DEV.fullmatch(seg) or len(seg.upper()) != len(seg) or not all(map(_char_ok, seg))):
            return False
    return True


def _char_ok(c):
    # the command guard's character rule, which typed_ops applies to every folder part
    if " " <= c <= "~":
        return True
    return c >= "\x80" and unicodedata.category(c)[0] in "LN" and unicodedata.normalize("NFKC", c) == c


def _conn_ok(conn):
    return type(conn) is sqlite3.Connection


def connect(database_path) -> sqlite3.Connection | Refused:
    """Open the database file and create the table if missing; Refused on any error."""
    if not (type(database_path) is str or isinstance(database_path, os.PathLike)):
        return Refused("bad_path")
    conn = None
    try:
        conn = sqlite3.connect(os.fspath(database_path), timeout=_BUSY_TIMEOUT_S)
        conn.execute("PRAGMA busy_timeout = 5000")
        with conn:
            for statement in SCHEMA_SQL.split(";"):
                if statement.strip():
                    conn.execute(statement)
        return conn
    except Exception:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass  # already refusing; close is best effort
        return Refused("database_error")


def record(conn, shape_key, event, ts) -> int | Refused:
    """Insert one event row for a typed operation key; return its id, or Refused. Never raises."""
    if not _conn_ok(conn):
        return Refused("bad_connection")
    if not is_typed_key(shape_key):
        return Refused("not_typed_op")
    if type(event) is not str or event not in EVENTS:
        return Refused("unknown_event")
    if not _text_ok(ts, MAX_TS_CHARS):
        return Refused("bad_ts")
    if event == "promoted":
        return _insert_earned(conn, shape_key, ts)
    try:
        with conn:
            cursor = conn.execute(_INSERT, (ts, shape_key, event))
        return cursor.lastrowid
    except Exception:
        return Refused("database_error")


def _insert_earned(conn, shape_key, ts):
    # the earned check and the insert are one write transaction, so no other writer slips in between
    try:
        conn.execute("BEGIN IMMEDIATE")
    except Exception:
        return Refused("database_error")  # closed, locked, or the caller already holds a transaction
    try:
        if _count(conn, shape_key) < N:
            verdict = Refused("not_earned")
        elif _promoted(conn, shape_key):
            verdict = Refused("already_promoted")
        else:
            verdict = conn.execute(_INSERT, (ts, shape_key, "promoted")).lastrowid
        conn.execute("COMMIT")
        return verdict
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass  # already refusing; rollback is best effort
        return Refused("database_error")


def promote(conn, shape_key, ts) -> int | Refused:
    """Record the promotion of a typed operation key once it has N approved_ok runs since its last reset
    and is not promoted; Refused("not_earned") / Refused("already_promoted") otherwise. Never raises."""
    return record(conn, shape_key, "promoted", ts)


def _count(conn, shape_key):
    row = conn.execute(
        "SELECT COUNT(*) FROM cmd_shape_events WHERE shape_key = ? AND event = 'approved_ok' AND id > "
        "COALESCE((SELECT MAX(id) FROM cmd_shape_events WHERE shape_key = ? "
        "AND event IN ('revoked', 'rejected', 'approved_failed')), 0)",
        (shape_key, shape_key),
    ).fetchone()
    return row[0] if row and type(row[0]) is int else 0


def _promoted(conn, shape_key):
    # compared in SQL: an integer survives any text_factory the caller set on the connection
    row = conn.execute(
        "SELECT event = 'promoted' FROM cmd_shape_events WHERE shape_key = ? AND event IN ('promoted', 'revoked') "
        "ORDER BY id DESC LIMIT 1",
        (shape_key,),
    ).fetchone()
    return row is not None and row[0] == 1


def count_since_revoke(conn, shape_key) -> int:
    """approved_ok rows after the latest revoked, rejected or approved_failed row (by id); 0 on any error."""
    if not _conn_ok(conn) or not is_typed_key(shape_key):
        return 0
    try:
        return _count(conn, shape_key)
    except Exception:
        return 0


def is_promoted(conn, shape_key) -> bool:
    """True when the key is a typed operation key and its latest promoted/revoked row is promoted."""
    if not _conn_ok(conn) or not is_typed_key(shape_key):
        return False
    try:
        return _promoted(conn, shape_key)
    except Exception:
        return False


def should_ask(conn, shape_key) -> bool:
    """True exactly when the typed key has N approved_ok runs since its last reset and is not promoted."""
    return is_typed_key(shape_key) and count_since_revoke(conn, shape_key) == N and not is_promoted(conn, shape_key)
