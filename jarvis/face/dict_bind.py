"""FACEDICTBIND1: plain glue between one dictation flow and the window; no Qt, no I/O.

The flow is built by the injected flow_factory(on_draft); every effect goes through that flow.
Dictated text waits in a one-slot holder until the window takes it; it is never sent from here.
A failed dictation is offered as one notice (id "dict") with "Tekrar dene" / "Vazgeç".
No public method raises.
"""

from dataclasses import dataclass

from jarvis.face import draft_insert

SOURCES = ("button", "ring", "hotkey")
NOTICE_ID = "dict"
_FLOW_SOURCE = {"button": "button", "ring": "button", "hotkey": "hotkey"}  # the flow has no "ring" source
_LABELS = {"retry": "Tekrar dene", "cancel": "Vazgeç"}


@dataclass(frozen=True)
class Refused:
    reason: str


class DictBind:
    def __init__(self, flow_factory):
        self.ignored = 0
        self._held = None
        try:
            flow = flow_factory(self._hold)
        except Exception:
            flow = None
        self._flow = None if flow is None or type(flow) is Refused else flow

    # -- inputs ------------------------------------------------------------------------------------

    def toggle(self, source):
        if type(source) is not str or source not in SOURCES:
            self.ignored += 1
            return
        self._call("toggle", _FLOW_SOURCE[source])

    def cancel(self):
        self._call("cancel")

    def retry(self):
        self._call("retry")

    def tick(self, view):
        self._call("tick", view)

    def action(self, notice_id, name):
        """Handle a click on the "dict" notice; only an action the current notice offers is run."""
        try:
            shown = self.notice()
            if type(notice_id) is not str or notice_id != NOTICE_ID or shown is None:
                return False
            if type(name) is not str or name not in shown["actions"]:
                return False
            self._call(name)
            return True
        except Exception:
            return False

    # -- outputs -----------------------------------------------------------------------------------

    def available(self, has_service):
        return has_service is True and self._flow is not None

    def composer_state(self, text_empty=True):
        """A composer contract word while dictating, else None (the window keeps its own word)."""
        state = self._get("state")
        if state == "recording":
            return "listening"
        if state in ("uploading", "transcribing"):
            return "transcribing"
        return None

    def ring(self):
        return self._call("ring")

    def take_draft(self):
        held, self._held = self._held, None
        return held

    def notice(self):
        """The failed-dictation notice in the window's notice shape, else None."""
        if self._get("state") != "failed":
            return None
        message = self._get("message")
        actions = ["retry", "cancel"] if self._get("has_audio") is True else ["cancel"]
        first = actions[0]
        return {"id": NOTICE_ID, "kind": "error", "strong": "",
                "text": message if type(message) is str else "", "mono": "", "tail": "",
                "actions": actions, "actionLabel": _LABELS[first], "actionId": first + ":" + NOTICE_ID}

    # -- internals ---------------------------------------------------------------------------------

    def _hold(self, text, truncated=False):
        """on_draft: append to the held text; nothing is dropped or sent."""
        try:
            if type(text) is not str:
                return
            joined = draft_insert.append(self._held or "", text).text
            self._held = joined or None
        except Exception:
            pass

    def _get(self, name):
        try:
            return getattr(self._flow, name, None) if self._flow is not None else None
        except Exception:
            return None

    def _call(self, name, *args):
        try:
            fn = getattr(self._flow, name, None) if self._flow is not None else None
            return fn(*args) if callable(fn) else None
        except Exception:
            return None
