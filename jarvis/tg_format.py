"""Pure phone-text formatter: light markdown -> (plain, Telegram entities).

to_entities turns **bold**, *italic* / _italic_, `code` and ``` fenced ``` blocks
into plain text plus entity dicts {"type", "offset", "length"} whose offsets and
lengths count UTF-16 code units, as Telegram expects. Anything it does not
recognise, or cannot close, stays in the text unchanged. validate_entities lets
a sender re-check a list before it goes out. No I/O; stdlib only.
"""

import re

ALLOWED_TYPES = frozenset({"bold", "italic", "code", "pre"})
MAX_ENTITIES = 100  # Telegram's per-message cap
_KEYS = frozenset({"type", "offset", "length"})
_LANG = re.compile(r"[A-Za-z0-9_+#.-]*")
_TICKS = re.compile("`+")


def _u16(text):
    # surrogatepass: a lone surrogate counts as one unit instead of raising
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _fence_end(s, i):
    """Index just past the ``` that closes the fence opened at i, or -1."""
    j = s.find("```", i + 3)
    return -1 if j == -1 else j + 3


def _code_end(s, i):
    """Index just past the ` closing the inline code opened at i, or -1."""
    j = s.find("`", i + 1)
    if j == -1 or j == i + 1 or "\n" in s[i + 1:j]:
        return -1
    return j + 1


def _find_close(s, start, mark, memo):
    """First usable closing `mark` at/after start, skipping code spans; -1 if none.

    The answer depends only on the position, so every position walked is
    memoised (memo: position -> answer for this s and mark); each position
    is then scanned once per mark and a line of unclosed openers stays linear.
    """
    j, seen, res = start, [], -1
    while j < len(s):
        if j in memo:
            res = memo[j]
            break
        seen.append(j)
        if s[j] == "\n":
            break  # emphasis never spans lines
        if s.startswith("```", j):
            end = _fence_end(s, j)
            j = end if end != -1 else j + 3
            continue
        if s[j] == "`":
            end = _code_end(s, j)
            j = end if end != -1 else j + 1
            continue
        if mark == "**" and s.startswith("**", j):
            while s.startswith("***", j):  # "***x***": close on the last two stars
                j += 1
                seen.append(j)
            res = j
            break
        if mark == "*" and s.startswith("**", j):
            j += 2
            continue
        if s.startswith(mark, j) and (mark != "_" or not s[j + 1:j + 2].isalnum()):
            res = j
            break
        j += 1
    for k in seen:
        memo[k] = res
    return res


def _parse(s, room, nested):
    """Return (plain, entities) for s; room = [entities still allowed]."""
    out, ents, pos = [], [], 0
    i, n = 0, len(s)
    memo = {"**": {}, "*": {}, "_": {}}

    def emit(text):
        nonlocal pos
        out.append(text)
        pos += _u16(text)

    while i < n:
        ch = s[i]
        if ch == "`":
            run = _TICKS.match(s, i).end() - i  # no copy of the tail: linear
            if nested:  # Telegram: bold/italic may not contain code or pre
                end = _fence_end(s, i) if run >= 3 else _code_end(s, i)
                end = i + run if end == -1 else end
                emit(s[i:end])  # the whole span stays literal, markup inside included
                i = end
                continue
            if run >= 3:
                end = _fence_end(s, i)
                body = s[i + 3:end - 3] if end != -1 else ""
                head, nl, rest = body.partition("\n")
                if nl and _LANG.fullmatch(head):
                    body = rest  # language tag is dropped, never sent
                if body.endswith("\n"):
                    body = body[:-1]
                if end == -1 or not body.strip() or room[0] <= 0:
                    emit(s[i:i + run] if end == -1 else s[i:end])
                    i = i + run if end == -1 else end
                    continue
                room[0] -= 1
                ents.append({"type": "pre", "offset": pos, "length": _u16(body)})
                emit(body)
                i = end
                continue
            end = _code_end(s, i)
            if end == -1 or room[0] <= 0:
                emit(s[i:i + run] if end == -1 else s[i:end])
                i = i + run if end == -1 else end
                continue
            room[0] -= 1
            body = s[i + 1:end - 1]
            ents.append({"type": "code", "offset": pos, "length": _u16(body)})
            emit(body)
            i = end
            continue
        if ch in "*_":
            mark = "**" if s.startswith("**", i) else ch
            if mark == "_" and s.startswith("__", i):
                emit("__")  # __underline__ is not supported: keep it literal
                i += 2
                continue
            after = i + len(mark)
            close = _find_close(s, after, mark, memo[mark])
            # every check by index first: a rejected opener must not copy up to a far closer
            ok = (close > after and not s[after].isspace()
                  and not s[close - 1].isspace() and room[0] > 0
                  and (mark != "_" or i == 0 or not s[i - 1].isalnum()))
            if not ok:
                emit(mark)
                i = after
                continue
            inner = s[after:close]
            room[0] -= 1
            sub_plain, sub_ents = _parse(inner, room, True)
            kind = "bold" if mark == "**" else "italic"
            ents.append({"type": kind, "offset": pos, "length": _u16(sub_plain)})
            for e in sub_ents:
                ents.append(dict(e, offset=e["offset"] + pos))
            emit(sub_plain)
            i = close + len(mark)
            continue
        j = i + 1
        while j < n and s[j] not in "`*_":
            j += 1
        emit(s[i:j])
        i = j
    return "".join(out), ents


def to_entities(text):
    """Return (plain, entities); unknown or unmatched markup stays as plain text."""
    plain, ents = _parse(text, [MAX_ENTITIES], False)
    ents.sort(key=lambda e: (e["offset"], -e["length"]))
    return plain, ents


def validate_entities(plain, entities):
    """None when Telegram would accept entities for plain, else a short reason."""
    if not isinstance(entities, list):
        return "entities is not a list"
    if len(entities) > MAX_ENTITIES:
        return f"more than {MAX_ENTITIES} entities"
    if not isinstance(plain, str):
        return "text is not a string"
    size = _u16(plain)
    spans = []
    for e in entities:
        if not isinstance(e, dict) or set(e) != _KEYS:
            return "entity keys must be exactly type, offset, length"
        if not isinstance(e["type"], str) or e["type"] not in ALLOWED_TYPES:
            return f"entity type not allowed: {e['type']!r}"
        off, length = e["offset"], e["length"]
        if type(off) is not int or type(length) is not int:
            return "offset and length must be integers"
        if off < 0 or length < 1 or off + length > size:
            return "entity outside the text"
        spans.append((off, off + length, e["type"]))
    for a, (s1, e1, t1) in enumerate(spans):
        for s2, e2, t2 in spans[a + 1:]:
            if s1 >= e2 or s2 >= e1:
                continue
            if not ((s1 <= s2 and e2 <= e1) or (s2 <= s1 and e1 <= e2)):
                return "entities overlap without nesting"
            if {t1, t2} & {"code", "pre"}:
                return "code or pre cannot nest with another entity"
    return None
