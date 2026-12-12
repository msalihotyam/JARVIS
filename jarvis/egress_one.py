"""EGRESSONE1: the one render step for a Telegram text send (K201).

Rule: produce the final text, scan exactly that text, flagged means hold.
Truncation, ellipsis and formatting happen BEFORE egress_render; the bytes in
Rendered.data are the UTF-8 of the very str object the filter saw, with no
transform between scan and encode.

Pure: no I/O, no network, no client import; nothing is sent here. egress_render
never raises: a bad input or a broken detector is a typed Refused (fail closed).
"""

from dataclasses import dataclass, field

from jarvis import talk_redact

# No cap constant exists in the client module (the sender keeps its own MAX_TEXT).
# Telegram counts UTF-16 units; counting them is never below len(), so fail-closed.
TEXT_CAP = 4096

_SEAL = object()  # module-private: only egress_render holds it


@dataclass(frozen=True)
class Refused:
    reason: str  # not_text | empty_text | text_too_long | bad_encoding | redaction_failed


@dataclass(frozen=True)
class Rendered:
    data: bytes  # clean: UTF-8 of exactly the scanned text; held: b""
    verdict: str  # "clean" | "held"
    kinds: tuple
    _seal: object = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        # shortcut: replace() copies the seal; fine for the accidental-API threat model.
        if self._seal is not _SEAL:
            raise TypeError("Rendered comes only from egress_render")


def egress_render(final_text):
    if type(final_text) is not str:
        return Refused("not_text")
    if not final_text.strip():
        return Refused("empty_text")
    try:
        if len(final_text.encode("utf-16-le")) // 2 > TEXT_CAP:
            return Refused("text_too_long")
        data = final_text.encode("utf-8")  # raises on a lone surrogate
    except Exception:
        return Refused("bad_encoding")
    try:
        result = talk_redact.redact(final_text)
        if type(result) is not talk_redact.RedactResult:
            return Refused("redaction_failed")  # a Refusal or anything else
        flagged, kinds, text = result.flagged, tuple(result.kinds), result.text
        if flagged is True and kinds:
            return Rendered(b"", "held", kinds, _SEAL)
        if flagged is False and not kinds and text is final_text:
            return Rendered(data, "clean", (), _SEAL)
    except Exception:
        pass
    return Refused("redaction_failed")
