"""Plan outbound conversation actions from log entries without performing I/O."""

_VIEWS = ("pc", "telegram")
_KINDS = ("text", "voice", "image", "file", "transcript", "approval_card")
_LABELS = {"pc": "Sen (PC): ", "telegram": "Telefon: "}
_TEXT_LIMIT = 4000


def _fences(text):
    """(opener start, body start, end, closing marker) per fence by the PC reader's rules (pure).

    An unclosed fence ends with the text. The end includes the closing line's newline.
    """
    fences, pos, current = [], 0, None
    for line in text.split("\n"):
        after = min(pos + len(line) + 1, len(text))
        if current is None:
            body = (line.expandtabs(4) if "\t" in line else line).lstrip(" ")
            char = body[:1]
            size = len(body) - len(body.lstrip(char)) if char in ("`", "~") else 0
            if size >= 3 and not (char == "`" and "`" in body[size:]):
                current = (pos, after, char * size)
        elif len(s := line.strip()) >= len(current[2]) and s == current[2][0] * len(s):
            fences.append((*current[:2], after, current[2]))
            current = None
        pos += len(line) + 1
    if current is not None:
        fences.append((*current[:2], len(text), current[2]))
    # shortcut: an opener line over 100 chars splits as plain text; the bound keeps every cut moving forward.
    return [fence for fence in fences if fence[1] - fence[0] <= 100]


def _text_parts(text, label):
    if len(label) + len(text) <= _TEXT_LIMIT:
        return [label + text]

    fences = _fences(text)
    digits = 1
    while True:
        # Reserve enough room for both numbers on every part, including the label.
        capacity = _TEXT_LIMIT - len(label) - (2 * digits + 4)
        parts = []
        start, carry = 0, ""
        while True:
            if not carry and any(fence[0] == start for fence in fences):
                carry = "\n"  # a fence opener must begin its own line after the "(i/n) " prefix
            if len(carry) + len(text) - start <= capacity:
                break
            end = start + capacity - len(carry)
            # A separator that straddles the cut still marks a paragraph end: cut before it.
            # A whole separator wins over a later straddling one only when it ends later (newline runs).
            paragraph_end = max(
                [boundary + len(separator)
                 for separator in ("\n\n", "\r\n\r\n")
                 if (boundary := text.rfind(separator, start, end)) != -1]
                + [boundary
                   for separator in ("\n\n", "\r\n\r\n")
                   if (boundary := text.rfind(separator, start, end + len(separator) - 1)) > start],
                default=end,
            )
            if text[paragraph_end - 1:paragraph_end + 1] == "\r\n" and paragraph_end - 1 > start:
                paragraph_end -= 1  # never split a CRLF pair
            cut, closer, reopen = paragraph_end, "", ""
            fence = next((fence for fence in fences if fence[0] < cut < fence[2]), None)
            if fence is not None:
                # The cut falls inside a fence: end the part on a line end inside it, close it there and
                # reopen it with the same opener line at the start of the next part.
                opened, body, closed, marker = fence
                line_end = text.rfind("\n", max(body, start), end - len(marker))
                if closed <= end:
                    cut = closed
                elif line_end != -1:
                    cut, closer, reopen = line_end + 1, marker, "\n" + text[opened:body]
                elif opened > start:
                    cut = opened
                else:  # one body line longer than a part: cut inside it
                    cut, closer, reopen = end - len(marker) - 1, "\n" + marker, "\n" + text[opened:body]
            parts.append(carry + text[start:cut] + closer)
            start, carry = cut, reopen
        parts.append(carry + text[start:])

        total = len(parts)
        if len(str(total)) <= digits:
            return [f"{label}({index}/{total}) {part}"
                    for index, part in enumerate(parts, 1)]
        digits = len(str(total))


def plan_mirror(entry: dict, *, audio=None) -> list[dict]:
    """Return action dictionaries in view order and then in message part order.

    `delivered` maps views to booleans, with absent views pending. For a JARVIS
    voice reply, `source` is the request view and `audio` is an optional opaque
    payload for that view. System entries have no outbound route.
    """
    source, who, kind, text = (entry[key] for key in ("source", "who", "kind", "text"))
    needs_you = entry.get("needs_you", False)
    delivered = entry.get("delivered", {})
    if source not in _VIEWS:
        raise ValueError("Unknown entry source")
    if kind not in _KINDS:
        raise ValueError("Unknown entry kind")
    if who not in ("salih", "jarvis", "system"):
        raise ValueError("Unknown entry author")
    if not isinstance(needs_you, bool) or (needs_you and who != "jarvis"):
        raise ValueError("Only JARVIS entries may have needs_you set to true")
    if not isinstance(text, str):
        raise ValueError("Entry text must be a string")
    if not isinstance(delivered, dict) or any(
        view not in _VIEWS or not isinstance(sent, bool) for view, sent in delivered.items()
    ):
        raise ValueError("Delivery state must map views to booleans")
    if who == "system":
        return []

    label = _LABELS[source] if who == "salih" else ""
    actions = []
    for view in _VIEWS:
        if delivered.get(view) or (who == "salih" and view == source):
            continue
        for index, part in enumerate(_text_parts(text, label)):
            action = {
                "entry_id": entry["id"],
                "view": view,
                "kind": "text",
                "text": part,
                "silent": view == "telegram" and not needs_you,
            }
            if index == 0 and view == source and who == "jarvis" and kind == "voice" and audio is not None:
                action.update(kind="voice", audio=audio)
            actions.append(action)
    return actions
