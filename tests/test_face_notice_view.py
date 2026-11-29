"""FACENOTICEVIEW1: the pure row notice view (jarvis/face/notice_view.py)."""
import ast
import copy
import sys
import unittest
from pathlib import Path

from jarvis.face import notice_view
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

SOURCE = Path(notice_view.__file__)
KEYS = {"kind", "strong", "text", "mono", "tail", "actionLabel", "actionId"}
ERROR = {"kind": "error", "strong": "Cevap üretilemedi.", "text": "Sözün kayıtta duruyor, kaybolmadı.",
         "mono": "", "tail": ""}
SECRET = {"kind": "secret", "strong": "", "text": "Telefona giden kopya: ", "mono": "[gizli içerik var; PC'de bak]",
          "tail": " · asıl metin yalnız burada.", "actionLabel": "", "actionId": ""}


class _Forged:
    """Not a dict/str, but its __class__ claims one (isinstance reads __class__)."""
    def __init__(self, cls):
        self._cls = cls

    @property
    def __class__(self):
        return self._cls


class _RaisingClass:
    @property
    def __class__(self):
        raise ValueError("boom")


class _BadKey(str):
    def __hash__(self):
        return hash("failed")

    def __eq__(self, other):
        raise ValueError("boom")


def row(entry_id="e1", **extra):
    return {"entry_id": entry_id, **extra}


class ForRowTests(unittest.TestCase):
    def test_failed_without_retry(self):
        for retry in (False, None, 1, "yes"):
            with self.subTest(retry=retry):
                self.assertEqual(notice_view.for_row(row(failed=True), retry),
                                 {**ERROR, "actionLabel": "", "actionId": ""})
        self.assertEqual(notice_view.for_row(row(failed=True))["actionId"], "")

    def test_failed_with_retry(self):
        self.assertEqual(notice_view.for_row(row("abc", failed=True), True),
                         {**ERROR, "actionLabel": "Yeniden dene", "actionId": "retry:abc"})

    def test_redacted_phone_copy(self):
        for retry in (False, True):
            with self.subTest(retry=retry):
                self.assertEqual(notice_view.for_row(row(phone_redacted=True), retry), SECRET)

    def test_failed_wins_over_redacted(self):
        self.assertEqual(notice_view.for_row(row(failed=True, phone_redacted=True), False)["kind"], "error")
        self.assertEqual(notice_view.for_row(row(failed=True, phone_redacted=True), True)["actionId"], "retry:e1")

    def test_neither_is_none(self):
        each(self, [row(), row(failed=False, phone_redacted=False), row(text="x", who="salih")],
             lambda r: self.assertIsNone(notice_view.for_row(r, True)))

    def test_every_record_has_exactly_the_contract_keys_as_str(self):
        for r, retry in [(row(failed=True), True), (row(failed=True), False), (row(phone_redacted=True), True)]:
            out = notice_view.for_row(r, retry)
            self.assertEqual(set(out), KEYS)
            self.assertTrue(all(type(v) is str for v in out.values()))


class NegativeTests(unittest.TestCase):
    def test_bad_entry_id_is_none(self):
        bad = [None, "", 1, 0, True, ["e1"], b"e1", type("S", (str,), {})("e1")] + [n for n in HOSTILE_NUMBERS if type(n) is not str]
        each(self, bad, lambda eid: self.assertIsNone(notice_view.for_row(row(eid, failed=True, phone_redacted=True), True)))
        self.assertIsNone(notice_view.for_row({"failed": True}, True))

    def test_bad_row_shapes_are_none(self):
        each(self, [None, [], "x", 1, (("entry_id", "e1"), ("failed", True)), object()],
             lambda r: self.assertIsNone(notice_view.for_row(r, True)))

    def test_flag_matrix_needs_exact_true(self):
        values = [None, False, 1, 1.0, "True", "true", [True], {"x": True}] + list(HOSTILE_TEXT) + list(HOSTILE_NUMBERS)
        for field in ("failed", "phone_redacted"):
            for value in values:
                with self.subTest(field=field, value=repr(value)[:40]):
                    if value is True:
                        continue
                    self.assertIsNone(notice_view.for_row(row(**{field: value}), True))

    def test_raising_or_forged_never_raises(self):
        def check(fake):
            self.assertIsNone(notice_view.for_row(fake, True))
            self.assertIsNone(notice_view.for_row(row(fake, failed=True), True))
            self.assertIsNone(notice_view.for_row(row(failed=fake, phone_redacted=fake), True))
            self.assertEqual(notice_view.for_row(row(failed=True), fake)["actionId"], "")
        each(self, [_Forged(cls) for cls in (str, dict, bool, 5, None)] + [_RaisingClass()], check)
        self.assertIsNone(notice_view.for_row({_BadKey("x"): 1, "entry_id": "e1"}, True))

    def test_dict_subclass_lookup_cannot_be_overridden(self):
        class Row(dict):
            __class__ = property(lambda self: str)

            def get(self, key, default=None):
                return True

            def __getitem__(self, key):
                return "forged"
        self.assertEqual(notice_view.for_row(Row(entry_id="e1", failed=True), True)["actionId"], "retry:e1")
        self.assertIsNone(notice_view.for_row(Row(entry_id="e1"), True))

    def test_action_id_is_only_retry_plus_own_id(self):
        ids = ["e1", "a:b", "x" * 5000, "retry:e1", "\u202e\x00", " ", "ş"] + [t for t in HOSTILE_TEXT if type(t) is str and t]
        for eid in ids:
            with self.subTest(eid=repr(eid)[:40]):
                out = notice_view.for_row(row(eid, failed=True, other="evil"), True)
                self.assertEqual(out["actionId"], "retry:" + eid)
                self.assertEqual(notice_view.for_row(row(eid, phone_redacted=True), True)["actionId"], "")

    def test_deterministic_and_input_not_mutated(self):
        values = row(failed=True, phone_redacted=True)
        before = copy.deepcopy(values)
        first, second = notice_view.for_row(values, True), notice_view.for_row(values, True)
        self.assertEqual(first, second)
        self.assertIsNot(first, second)
        self.assertEqual(values, before)
        first["kind"] = "changed"
        self.assertEqual(notice_view.for_row(values, True)["kind"], "error")
        secret = notice_view.for_row(row(phone_redacted=True))
        secret["mono"] = "changed"
        self.assertEqual(notice_view.for_row(row(phone_redacted=True))["mono"], SECRET["mono"])

    def test_static_no_port_and_standard_library_only(self):
        text = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(text)
        imports = {(n.module if isinstance(n, ast.ImportFrom) else a.name)
                   for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        self.assertTrue(all(name.split(".")[0] in sys.stdlib_module_names for name in imports), imports)
        self.assertFalse(any(name.startswith("jarvis") for name in imports), imports)
        for word in ("jarvis.face.port", "def heartbeat", "project_folders", "os.environ", "subprocess",
                     "socket", "open("):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
