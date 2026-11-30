"""A stand-in face object for drawing surfaces offscreen (FACESHOTRUN1).

Adapted from the FakeFace in tests/test_face_pane_qml.py (copied, not imported: dev/ never imports tests).
Values are fixed for one drawing, so every property is constant. A missing key, or a value of the wrong
type, reads as empty ({} / "" / false) so a surface draws its empty state instead of warning. Slot calls are
only recorded.
"""

from __future__ import annotations

from PySide6.QtCore import Property, QObject, Slot

from jarvis.face.tokens import as_qml_dict


def _prop(key, kind, empty):
    return Property(kind, lambda self: self.get(key, empty), constant=True)


class FakeFace(QObject):
    """face.* for the drawn surfaces: built from one sample dict (name -> value)."""

    def __init__(self, values=None) -> None:
        super().__init__()
        self._values = dict(values) if isinstance(values, dict) else {}
        self._values.setdefault("tokens", as_qml_dict())
        self.calls: list[tuple] = []

    def get(self, key, empty):
        value = self._values.get(key)
        return value if type(value) is type(empty) else empty

    tokens = _prop("tokens", "QVariantMap", {})
    cards = _prop("cards", "QVariantMap", {})
    notices = _prop("notices", "QVariantMap", {})
    pair = _prop("pair", "QVariantMap", {})
    pairCode = _prop("pairCode", "QVariantMap", {})
    pane = _prop("pane", "QVariantMap", {})
    board = _prop("board", "QVariantMap", {})
    remaining = _prop("remaining", "QVariantMap", {})
    topics = _prop("topics", "QVariantMap", {})
    ring = _prop("ring", str, "")
    recapAvailable = _prop("recapAvailable", bool, False)
    topicSwitchAvailable = _prop("topicSwitchAvailable", bool, False)

    @Slot(str, str)
    def cardTap(self, card_id, choice) -> None:
        self.calls.append(("cardTap", card_id, choice))

    @Slot(str)
    def cardBasis(self, card_id) -> None:
        self.calls.append(("cardBasis", card_id))

    @Slot(str)
    def noticeAction(self, action_id) -> None:
        self.calls.append(("noticeAction", action_id))

    @Slot(str, str)
    def pairEdit(self, key, text) -> None:
        self.calls.append(("pairEdit", key, text))

    @Slot()
    def pairSubmit(self) -> None:
        self.calls.append(("pairSubmit",))

    @Slot()
    def pairCodeHide(self) -> None:
        self.calls.append(("pairCodeHide",))

    @Slot(str)
    def paneTab(self, name) -> None:
        self.calls.append(("paneTab", name))

    @Slot(str)
    def topicOpen(self, topic_id) -> None:
        self.calls.append(("topicOpen", topic_id))

    @Slot()
    def recap(self) -> None:
        self.calls.append(("recap",))
