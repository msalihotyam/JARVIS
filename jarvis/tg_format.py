"""Pure phone-text formatter: light markdown -> (plain, Telegram entities).

to_entities turns **bold**, *italic* / _italic_, `code` and ``` fenced ``` blocks
into plain text plus entity dicts {"type", "offset", "length"} whose offsets and
lengths count UTF-16 code units, as Telegram expects. Anything it does not
recognise, or cannot close, stays in the text unchanged. A small markdown table
becomes one "pre" entity of aligned text (table_to_pre); one that is refused
stays as it was written, markup included. validate_entities lets a sender
re-check a list before it goes out. A long text is cut into several messages
later, so MAX_ENTITIES counts per message, not per text. No I/O; stdlib only.
"""

import re

ALLOWED_TYPES = frozenset({"bold", "italic", "code", "pre"})
MAX_ENTITIES = 100  # Telegram's per-message cap
_MESSAGE_UNITS = 4096  # Telegram's longest message, in UTF-16 units
_KEYS = frozenset({"type", "offset", "length"})
_LANG = re.compile(r"[A-Za-z0-9_+#.-]*")
_TICKS = re.compile("`+|\n")

MAX_TABLE_COLS = 4
MAX_TABLE_ROWS = 15  # body rows
MAX_TABLE_WIDTH = 32  # display columns of a padded row on a portrait phone
_GAP = "  "
_RULE_CELL = re.compile(r":?-+:?")
_PIPE = re.compile(r"\\.|\|", re.S)  # a backslash pair, or a pipe that none escapes (\| is cell text)
# East Asian wide/fullwidth blocks plus emoji (also those Unicode calls narrow, such as U+26A0)
_WIDE = re.compile(
    "[\u1100-\u115f\u231a\u231b\u2329\u232a\u23cf\u23e9-\u23f3\u23f8-\u23fa\u25b6\u25c0\u25fd\u25fe"
    "\u2600-\u2604\u260e\u2611\u2614\u2615\u2618\u261d\u2620\u2622\u2623\u2626\u262a\u262e\u262f"
    "\u2630-\u263a\u2640\u2642\u2648-\u2653\u265f\u2660\u2663\u2665\u2666\u2668\u267b\u267e\u267f"
    "\u268a-\u268f\u2692-\u2697\u2699\u269b\u269c\u26a0\u26a1\u26a7\u26aa\u26ab\u26b0\u26b1\u26bd\u26be\u26c4\u26c5"
    "\u26c8\u26ce\u26cf\u26d1\u26d3\u26d4\u26e9\u26ea\u26f0-\u26f5\u26f7-\u26fa\u26fd\u2702\u2705"
    "\u2708-\u270d\u270f\u2712\u2714\u2716\u271d\u2721\u2728\u2733\u2734\u2744\u2747\u274c\u274e"
    "\u2753-\u2755\u2757\u2763\u2764\u2795-\u2797\u27a1\u27b0\u27bf\u2b1b\u2b1c\u2b50\u2b55"
    "\u2e80-\u303e\u3041-\ua4cf\ua960-\ua97f\uac00-\ud7a3\uf900-\ufaff\ufe10-\ufe19\ufe30-\ufe6f"
    "\uff01-\uff60\uffe0-\uffe6\U00016fe0-\U00018dff\U0001aff0-\U0001b2ff"
    "\U0001d300-\U0001d356\U0001d360-\U0001d376\U0001f004\U0001f0cf"
    "\U0001f170\U0001f171\U0001f17e\U0001f17f\U0001f18e\U0001f191-\U0001f19a\U0001f200-\U0001f265"
    "\U0001f300-\U0001faff\U00020000-\U0003fffd]")
# signs inside the last blocks above that Unicode calls narrow and that are no emoji: one column
_NARROW = re.compile(
    "[\U0001f322\U0001f323\U0001f394\U0001f395\U0001f398\U0001f39c\U0001f39d\U0001f3f1\U0001f3f2\U0001f3f6"
    "\U0001f4fe\U0001f53e-\U0001f548\U0001f54f\U0001f568-\U0001f56e\U0001f571\U0001f572"
    "\U0001f57b-\U0001f586\U0001f588\U0001f589\U0001f58e\U0001f58f\U0001f591-\U0001f594"
    "\U0001f597-\U0001f5a3\U0001f5a6\U0001f5a7\U0001f5a9-\U0001f5b0\U0001f5b3-\U0001f5bb"
    "\U0001f5bd-\U0001f5c1\U0001f5c5-\U0001f5d0\U0001f5d4-\U0001f5db\U0001f5df\U0001f5e0\U0001f5e2"
    "\U0001f5e4-\U0001f5e7\U0001f5e9-\U0001f5ee\U0001f5f0-\U0001f5f2\U0001f5f4-\U0001f5f9"
    "\U0001f650-\U0001f67f\U0001f6c6-\U0001f6ca\U0001f6d3\U0001f6d4\U0001f6e6-\U0001f6e8\U0001f6ea"
    "\U0001f6f1\U0001f6f2\U0001f700-\U0001f776\U0001f77b-\U0001f7d9\U0001f800-\U0001f80b"
    "\U0001f810-\U0001f847\U0001f850-\U0001f859\U0001f860-\U0001f887\U0001f890-\U0001f8ad"
    "\U0001f8b0\U0001f8b1\U0001f900-\U0001f90b\U0001f93b\U0001f946\U0001fa00-\U0001fa53"
    "\U0001fa60-\U0001fa6d]")
_TONE = re.compile("[\U0001f3fb-\U0001f3ff]")  # skin tone
# Unicode's Emoji_Modifier_Base: only right after one of these is a skin tone drawn on the emoji
_TONE_BASE = re.compile(
    "[\u261d\u26f9\u270a-\u270d\U0001f385\U0001f3c2-\U0001f3c4\U0001f3c7\U0001f3ca-\U0001f3cc"
    "\U0001f442\U0001f443\U0001f446-\U0001f450\U0001f466-\U0001f478\U0001f47c\U0001f481-\U0001f483"
    "\U0001f485-\U0001f487\U0001f48f\U0001f491\U0001f4aa\U0001f574\U0001f575\U0001f57a\U0001f590"
    "\U0001f595\U0001f596\U0001f645-\U0001f647\U0001f64b-\U0001f64f\U0001f6a3\U0001f6b4-\U0001f6b6"
    "\U0001f6c0\U0001f6cc\U0001f90c\U0001f90f\U0001f918-\U0001f91f\U0001f926\U0001f930-\U0001f939"
    "\U0001f93c-\U0001f93e\U0001f977\U0001f9b5\U0001f9b6\U0001f9b8\U0001f9b9\U0001f9bb"
    "\U0001f9cd-\U0001f9cf\U0001f9d1-\U0001f9dd\U0001fac3-\U0001fac5\U0001faf0-\U0001faf8]")
_SPACE = re.compile("[\u00a0\u2000-\u200a\u202f\u205f]")  # not "printable" for Python, one column here
_ENCLOSING = re.compile("[\u0488\u0489\u1abe\u20dd-\u20e0\u20e2-\u20e4\ua670-\ua672]")
# legal inside an identifier like a combining mark, but a visible character
_NOT_MARK = frozenset("_\u00b7\u0387\u203f\u2040\u2054\u2118\u212e\u30fb\ufe33\ufe34\ufe4d\ufe4e\ufe4f\uff3f\uff65")


def _u16(text):
    # surrogatepass: a lone surrogate counts as one unit instead of raising
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _code_tokens(s):
    """{start of a backtick run: (index just past its code token, closed?)}: the one rule for what is code.

    A run closes only at the next run of the same length; one or two backticks close on
    their own line, three or more over any lines. A run that never closes is plain text, a
    token by itself. Every pass over the text steps with these tokens, so all agree.
    """
    tokens, opened = {}, {}  # opened: run length -> start of the latest such run
    for m in _TICKS.finditer(s):
        if m.group() == "\n":
            opened.pop(1, None)
            opened.pop(2, None)
            continue
        size = m.end() - m.start()
        if size in opened:
            tokens[opened[size]] = (m.end(), True)
        opened[size] = m.start()
        tokens[m.start()] = (m.end(), False)
    return tokens


def _find_close(s, start, mark, memo, tables, tokens):
    """First usable closing `mark` at/after start, skipping code spans; -1 if none before a table.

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
        if s[j] == "\n" or j in tables:
            break  # emphasis never spans lines, and never reaches into a table
        if s[j] == "`":
            j = tokens[j][0]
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


def _is_mark(ch):
    """True for a combining mark (Unicode category M), told by Python's identifier rules."""
    if _ENCLOSING.match(ch):
        return True
    return (ch.isprintable() and not ch.isalnum() and ch not in _NOT_MARK
            and ("a" + ch).isidentifier())


def _width(text):
    """Display columns of text, or None when a control or format character makes that unknown."""
    total = last = 0  # last = width of the latest character that is not a mark
    for before, ch in zip(" " + text, text):
        if ch == "\ufe0f":  # emoji presentation: a narrow base is drawn two columns wide
            total += last == 1
            last = 2 if last else 0
        elif _is_mark(ch):
            continue
        elif _TONE.match(ch) and _TONE_BASE.match(before):
            continue
        elif _WIDE.match(ch) and not _NARROW.match(ch):
            total, last = total + 2, 2
        elif ch.isprintable() or _SPACE.match(ch) or _NARROW.match(ch):  # an older Python does not know every sign
            total, last = total + 1, 1
        else:
            return None
    return total


def _cells(line):
    """Raw cells of one table line; the outer pipes are optional."""
    line = line.strip(" \t\r")
    if line.startswith("|"):
        line = line[1:]
    cells, start = [], 0
    for m in _PIPE.finditer(line):
        if m.group() == "|":
            cells.append(line[start:m.start()])
            start = m.end()
    if start < len(line) or not cells:  # nothing after the closing pipe: no extra cell
        cells.append(line[start:])
    return [c.strip(" \t") for c in cells]


def _is_rule(line):
    return all(_RULE_CELL.fullmatch(c) for c in _cells(line))


def table_to_pre(lines):
    """Aligned text for a small markdown table (header, separator, body rows), else None.

    None means not a well-formed table, or over MAX_TABLE_COLS / MAX_TABLE_ROWS /
    MAX_TABLE_WIDTH. Inline markup inside a cell is dropped: a pre block shows it raw.
    """
    if not 3 <= len(lines) <= MAX_TABLE_ROWS + 2 or not _is_rule(lines[1]):
        return None
    if any("|" not in line or "```" in line for line in lines):
        return None  # a fence marker belongs to the code block, not to a table
    rows = [_cells(line) for line in lines]
    cols = len(rows[0])
    if cols > MAX_TABLE_COLS or any(len(row) != cols for row in rows):
        return None
    del rows[1]
    rows = [[_parse(c.replace("\\|", "|"), [], 0, 0)[0] for c in row] for row in rows]
    sizes = [[_width(c) for c in row] for row in rows]
    if any(w is None for row in sizes for w in row):
        return None
    widths = [max(1, *column) for column in zip(*sizes)]
    if sum(widths) + len(_GAP) * (cols - 1) > MAX_TABLE_WIDTH:
        return None
    out = [_GAP.join(c + " " * (w - size) for c, size, w in zip(row, row_sizes, widths)).rstrip(" ")
           for row, row_sizes in zip(rows, sizes)]
    out.insert(1, _GAP.join("-" * w for w in widths))
    return "\n".join(out).strip("\n")  # an all-empty first or last row leaves no newline at the edge


def _block_open(s, i, eol, tokens):
    """Index in s[i:eol] of a backtick run whose block closes after eol, or -1."""
    while (i := s.find("`", i, eol)) != -1:
        end = tokens[i][0]
        if end > eol:
            return i
        i = end
    return -1


def _tables(s):
    """{start index: (end index, pre text)} of the table text in s; None as text means literal.

    A table is a line, a separator line with a pipe in it, and the lines with a pipe that follow.
    One that is refused is literal as a whole. So are the cells left outside a code block that
    opens in a table or closes in one: they are never parsed for markup.
    """
    lines, found, tokens = s.split("\n"), {}, _code_tokens(s)
    count = len(lines)
    ends, eol = [], -1
    for line in lines:
        eol += 1 + len(line)
        ends.append(eol)
    rule = ["|" in line and _is_rule(line) for line in lines] + [False]
    rows, run = [], False  # rows[k]: line k is a table row when code blocks are ignored
    for k, line in enumerate(lines):
        run = "|" in line and (run or (k > 0 and rule[k]))
        rows.append(run or rule[k + 1])

    k = pos = 0  # pos: where the text outside code blocks goes on, in line k
    broken = goes_on = False  # in a table that a code block cut; its last row had cells left
    cut = False  # the block that closes in line k opened in such a table: the line is still its row
    while k < count:
        begin = ends[k] - len(lines[k])
        block = _block_open(s, pos, ends[k], tokens)
        if pos == begin and rule[k + 1] and block == -1 and not goes_on:
            last = k + 1
            while (last < count and "|" in lines[last]
                   and _block_open(s, ends[last - 1] + 1, ends[last], tokens) == -1):
                last += 1
            broken = last < count and "|" in lines[last]
            # the \r of the last line belongs to the line break after the table
            end = ends[last - 1] - lines[last - 1].endswith("\r")
            found[pos] = (end, None if broken else table_to_pre(lines[k:last]))
            k, pos = last, ends[last - 1] + 1
            continue
        stop = ends[k] if block == -1 else block
        cells = "|" in s[pos:stop] or (cut and s[pos:stop].strip() != "")
        broken = (cut or "|" in lines[k]) and (broken or (rows[k] and (pos > begin or cells)))
        goes_on = broken and cells
        if broken and stop > pos:
            found[pos] = (stop, None)
        if block == -1:
            k, pos, cut = k + 1, ends[k] + 1, False
            continue
        cut, pos = broken, tokens[block][0]
        while ends[k] < pos:
            k += 1
    return found


def _full(starts, at, nested):
    """True when one more entity at `at` could be the 101st of one message, wherever the text is cut.
    One outer span never holds more than that either: nesting stays shallow and the work linear."""
    if nested and len(starts) - nested >= MAX_ENTITIES - 1:
        return True
    return len(starts) >= MAX_ENTITIES and at - starts[-MAX_ENTITIES] < _MESSAGE_UNITS


def _parse(s, starts, base, nested, tables=()):
    """Return (plain, entities) for s, which begins at offset base of the whole plain text; starts = where the
    entities so far begin in it, in order (new ones are added); nested = how many there were with the outer
    span that holds s, or 0; tables from _tables(s)."""
    out, ents, pos = [], [], 0
    i, n, tokens = 0, len(s), _code_tokens(s)
    memo = {"**": {}, "*": {}, "_": {}}

    def emit(text):
        nonlocal pos
        out.append(text)
        pos += _u16(text)

    while i < n:
        if i in tables:
            end, body = tables[i]
            if body is None or _full(starts, base + pos, nested):
                body = s[i:end]  # literal, or no entity left here: never parsed for markup
            else:
                starts.append(base + pos)
                ents.append({"type": "pre", "offset": pos, "length": _u16(body)})
            emit(body)
            i = end
            continue
        ch = s[i]
        if ch == "`":
            end, closed = tokens[i]
            size = 1
            while s.startswith("`", i + size):
                size += 1
            fence = size > 2
            body = s[i + size:end - size]
            if fence:
                head, nl, rest = body.partition("\n")
                if nl and _LANG.fullmatch(head):
                    body = rest  # language tag is dropped, never sent
                if body.endswith("\n"):
                    body = body[:-1]
            # Telegram: bold/italic may not contain code or pre, so there the span stays literal;
            # a double-backtick span is not supported and stays literal everywhere
            if nested or not closed or size == 2 or (fence and not body.strip()) \
                    or _full(starts, base + pos, nested):
                emit(s[i:end])
                i = end
                continue
            starts.append(base + pos)
            ents.append({"type": "pre" if fence else "code", "offset": pos, "length": _u16(body)})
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
            close = _find_close(s, after, mark, memo[mark], tables, tokens)
            # every check by index first: a rejected opener must not copy up to a far closer
            ok = (close > after and not s[after].isspace()
                  and not s[close - 1].isspace() and not _full(starts, base + pos, nested)
                  and (mark != "_" or i == 0 or not s[i - 1].isalnum()))
            if not ok:
                emit(mark)
                i = after
                continue
            inner = s[after:close]
            starts.append(base + pos)
            sub_plain, sub_ents = _parse(inner, starts, base + pos, nested or len(starts))
            kind = "bold" if mark == "**" else "italic"
            ents.append({"type": kind, "offset": pos, "length": _u16(sub_plain)})
            for e in sub_ents:
                ents.append(dict(e, offset=e["offset"] + pos))
            emit(sub_plain)
            i = close + len(mark)
            continue
        j = i + 1
        while j < n and s[j] not in "`*_" and j not in tables:
            j += 1
        emit(s[i:j])
        i = j
    return "".join(out), ents


def to_entities(text):
    """Return (plain, entities); unknown or unmatched markup stays as plain text."""
    plain, ents = _parse(text, [], 0, 0, _tables(text))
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
