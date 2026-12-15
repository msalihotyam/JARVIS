"""DICTATE3A: the dictation key (Delete) as three presses: start, stop, send. Pure: no Qt, no I/O.

idle -press-> recording -press-> transcribing -draft inserted-> review -press-> send.
review -> edit on a user edit or a user caret move; in edit the key does nothing here.
Esc in recording or review gives back the composer's pre-dictation text.
Nothing is sent from here: press() only names what the window does. No public method raises.
"""

from dataclasses import dataclass

# A key press this soon after the last accepted one or after the draft landed is a bounce: 3 x the window's 100 ms dictation
# tick and above the ~250 ms keyboard auto-repeat delay, so a held or double-struck Delete cannot send.
DEBOUNCE = 0.3
EMPTY_NOTE = "Gönderilecek metin yok"


@dataclass(frozen=True)
class Refused:
    reason: str


class Dictate3:
    def __init__(self, clock):
        self._clock = clock
        self.state = "idle"
        self.ignored = 0
        self.note = ""
        self._before = None
        self._caret = None
        self._at = None
        self._last = None  # the last accepted key press; _idle keeps it so a bounce after a send is still one

    def press(self, flow_word, text, key=True):
        """One press -> "toggle", "send", "empty", "key" or "ignore"; a Refused on bad input.

        key=False is a button or ring press: it shares the states (a start leaves review or edit, a stop
        arms review once the draft lands) but is never debounced, held while transcribing or a send.
        """
        try:
            self.note = ""
            if flow_word is not None and type(flow_word) is not str or type(text) is not str:
                self.ignored += 1
                return Refused("bad_input")
            if key is not False:
                if self.state == "edit":
                    return "key"  # the user is editing: Delete is their key, never the shortcut
                now = self._now()
                # every key press (start, stop, send) within DEBOUNCE of the last accepted one is a bounce;
                # no rounding, a negative elapsed time (clock stepped back) or no clock fails closed
                if now is None or self._last is not None and now - self._last < DEBOUNCE or \
                        flow_word == "transcribing" or \
                        self.state == "review" and (self._at is None or now - self._at < DEBOUNCE):
                    self.ignored += 1
                    return "ignore"
                self._last = now
                if self.state == "review":
                    if not text.strip():
                        self.note = EMPTY_NOTE
                        return "empty"
                    return "send"  # review stays until the window's send took (a refused send can be retried)
            if self.state in ("idle", "review", "edit") or flow_word is None:
                self._idle()
                self.state, self._before = "recording", text
            return "toggle"
        except Exception:
            return Refused("internal")

    def sync(self, flow_word):
        """Follow the flow after a press or a tick; a flow that ended without a draft leaves idle."""
        try:
            if flow_word == "transcribing" and self.state == "recording":
                self.state = "transcribing"
            elif flow_word is None and self.state in ("recording", "transcribing"):
                self._idle()  # a failure (the "dict" notice shows it) or a cancel
            elif flow_word is not None and self.state in ("review", "edit"):
                self._idle()  # another control started a dictation: this review is over
        except Exception:
            pass

    def inserted(self, caret):
        """The draft landed with the caret at caret (UTF-16 units); a key session enters review."""
        try:
            if self.state in ("recording", "transcribing"):
                self.state, self._caret, self._at = "review", caret, self._now()
        except Exception:
            pass

    def edited(self, text):
        """A user edit: review becomes edit (idle once emptied); while recording it is the new pre-dictation text."""
        try:
            self.note = ""
            if self.state in ("review", "edit"):
                self.state = "edit" if text != "" else "idle"
            elif self.state == "recording" and type(text) is str:
                self._before = text
        except Exception:
            pass

    def caret(self, cursor, sel_end):
        """A caret move; the insert's own caret placement is not the user's."""
        try:
            if self.state == "review" and not (cursor == sel_end == self._caret):
                self.state = "edit"
        except Exception:
            pass

    def cancel(self):
        """Esc: the text to put back in recording or review, else None; always idle afterwards."""
        try:
            back = self._before if self.state in ("recording", "review") else None
            self._idle()
            return back
        except Exception:
            return None

    def _now(self):
        try:
            now = self._clock()
        except Exception:
            return None
        return float(now) if type(now) in (int, float) and -1e15 < now < 1e15 else None

    def _idle(self):
        self.state, self.note, self._before, self._caret, self._at = "idle", "", None, None, None
