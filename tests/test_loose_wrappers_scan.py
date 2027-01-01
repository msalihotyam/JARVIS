"""FLAKE13: no test asks a QML object for its metaObject(); tests/loose_wrappers.py asks for it and leaves no wrapper.

The wrapper outlives the object, and a window made later at that address comes back from QML as a QMetaObject: a test
is red by chance. The code is read, not the text, so a comment or a docstring may name metaObject()."""
import ast
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from PySide6.QtCore import QObject, QTimer

from tests.loose_wrappers import _kept, class_name

TESTS = Path(__file__).resolve().parent
HELPER = "loose_wrappers.py"
NAME = "meta" + "Object"  # in two pieces: this file is scanned too
PYTHON_MADE = "a class written in Python: the type owns this wrapper, it lives as long as the process"
ON_PURPOSE = "LooseWrapperTests makes a loose wrapper on purpose, to prove it is seen and collected"

#: (file, line of code) -> (how many such lines, why it stays). An entry whose line is gone must go too.
STAYS = {
    ("test_e3_view.py", "self.obj.metaObject().className()"): (2, ON_PURPOSE),
    ("test_e3_view.py", "self.assertEqual(there, self.obj.metaObject().indexOfProperty(name) >= 0, name)"
                        "  # as it was asked before"): (1, "compares has_property with the old question"),
    ("test_face_refresh.py", "mo = face.metaObject()"): (1, PYTHON_MADE),
    ("test_ui.py", "names = [str(bridge.metaObject().property(i).name()) for i in "
                   "range(bridge.metaObject().propertyCount())]"): (1, PYTHON_MADE),
    ("test_ui.py", "receiver.metaObject().method(receiver.metaObject().indexOfSlot(\"changed()\")))"): (1, PYTHON_MADE),
    ("test_ui.py", "slot = receiver.metaObject().method(receiver.metaObject().indexOfSlot(\"changed()\"))"):
        (1, PYTHON_MADE),
}


def asked(root: Path) -> Counter:
    """(file, line) of every use of .metaObject under root, outside the helper, with how many such lines."""
    found = Counter()
    for path in sorted(root.rglob("*.py")):
        name = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8-sig")
        if name == HELPER or NAME not in text:
            continue
        lines = text.split("\n")  # not splitlines(): it cuts at U+2028 too, ast does not
        uses = {node.end_lineno for node in ast.walk(ast.parse(text))
                if NAME in (getattr(node, "attr", None), getattr(node, "value", None))}
        found.update((name, lines[number - 1].strip()) for number in uses)
    return found


def refused(root: Path) -> list[str]:
    """The uses that are not in STAYS, or are there more often than it says."""
    return [f"{name}: {line}  -> use tests/{HELPER}" for (name, line), count in sorted(asked(root).items())
            if count > STAYS.get((name, line), (0, ""))[0]]


class MetaObjectScanTests(unittest.TestCase):
    def test_neg_a_new_metaobject_call_in_a_test_is_refused(self):
        known = "slot = receiver.metaObject().method(receiver.metaObject().indexOfSlot(\"changed()\"))\n"
        cases = {
            "a new line": ("test_new.py", "found = o.metaObject().className()\n", 1),
            "the call on a later line": ("test_new.py", "found = (o\n         .metaObject().className())\n", 1),
            "the method without a call": ("test_new.py", "ask = o.metaObject\n", 1),
            "the name as a string": ("test_new.py", "ask = getattr(o, 'metaObject')\n", 1),
            "in a folder": ("helpers/new.py", "o.metaObject()\n", 1),
            "a kept line once more": ("test_ui.py", known * 2, 1),
            "a kept line in another file": ("test_new.py", known, 1),
            "a kept line": ("test_ui.py", known, 0),
            "the helper": (HELPER, "o.metaObject()\n", 0),
            "only words": ("test_new.py", "\"\"\"o.metaObject()\"\"\"  # o.metaObject()\n", 0),
        }
        for what, (name, code, count) in cases.items():
            with self.subTest(what), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp, name)
                path.parent.mkdir(exist_ok=True)
                path.write_text(code, encoding="utf-8")
                self.assertEqual(len(refused(Path(tmp))), count)
        self.assertEqual(refused(TESTS), [])

    def test_the_list_of_exceptions_is_exact(self):
        self.assertEqual(dict(asked(TESTS)), {key: count for key, (count, _why) in STAYS.items()})

    def test_neg_the_wrapper_of_a_python_type_is_kept(self):
        class Mine(QObject):
            pass

        mine = Mine()
        self.assertEqual(class_name(mine), "Mine")
        self.assertEqual(Mine.staticMetaObject.className(), "Mine")  # RuntimeError when it was made invalid
        # an object wrapped as its base: the owner is no type of the object, only a PySide6 type of that name
        self.assertTrue(_kept(QObject(), QTimer.staticMetaObject, "QTimer"))
        self.assertFalse(_kept(QObject(), QTimer.staticMetaObject, "QObject"))


if __name__ == "__main__":
    unittest.main()
