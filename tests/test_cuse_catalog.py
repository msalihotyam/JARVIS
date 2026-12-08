"""CUSECAT1: the static computer-use task catalog (dev/cuse/catalog.json).

Static JSON only; no runtime reader exists yet (wiring is a later N3 slice).
The strict loader and validator live here, in the test, and never raise.
"""

import copy
import json
import re
import socket
import unittest
from pathlib import Path
from unittest import mock

from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "dev" / "cuse" / "catalog.json"
MAX_BYTES = 64 * 1024
MAX_TEXT = 200
MAX_ID = 48
TRIAL = "%USERPROFILE%\\Documents\\jarvis-cuse-trial"
RISKS = ("low", "medium", "high")
FILE_KINDS = ("file_text", "file_exists", "file_absent")
KINDS = FILE_KINDS + ("window_text", "setting_value")
TOP_KEYS = {"version", "risk_classes", "tasks"}
TASK_KEYS = {"id", "app", "steps", "verify", "risk"}
VERIFY_KEYS = {"kind", "target", "expect"}
ID_RE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
# ASCII allowlist: no controls, bidi, look-alikes, markup or link brackets.
TEXT_RE = re.compile(r"[A-Za-z0-9 .,:;'%\\+*=()_-]+")
FORBIDDEN = re.compile(
    r"\b(?:passw|credential|log ?in|sign ?in|token|api ?key|otp|2fa|pay|card|credit"
    r"|bank|iban|checkout|purchas|buy|wallet|sifre|parola|odeme|kredi|kart|satin)",
    re.IGNORECASE,
)
PROTECTED = re.compile(r"jarvis\.db|\.jarvis|\.env|(?:^|\\)data\\", re.IGNORECASE)
DELETE = object()


class _Reject(ValueError):
    pass


def _pairs(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise _Reject("duplicate key")
    return dict(pairs)


def _no_float(text):
    raise _Reject("float " + text[:20])


def _no_constant(text):
    raise _Reject("constant " + text)


def read_catalog(path=CATALOG):
    """Raw bytes (one past the cap, so oversize shows); b"" on OS error; never raises."""
    try:
        with open(path, "rb") as fh:
            return fh.read(MAX_BYTES + 1)
    except OSError:
        return b""


def load_bytes(raw):
    """Strict byte-level load: returns (doc, problems); never raises."""
    if not isinstance(raw, bytes):
        return None, ["not bytes"]
    if len(raw) > MAX_BYTES:
        return None, ["too large"]
    if raw.startswith(b"\xef\xbb\xbf"):
        return None, ["utf-8 BOM"]
    try:
        text = raw.decode("utf-8", errors="strict")
        doc = json.loads(
            text, object_pairs_hook=_pairs, parse_float=_no_float, parse_constant=_no_constant
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        return None, [type(exc).__name__]
    return doc, []


def _text(where, value, out):
    if type(value) is not str or len(value) > MAX_TEXT or not TEXT_RE.fullmatch(value):
        out.append(where + ": bad text")
        return
    if value != value.strip():
        out.append(where + ": outer spaces")
    if FORBIDDEN.search(value):
        out.append(where + ": credential or payment word")
    if PROTECTED.search(value):
        out.append(where + ": protected path")


def _task(i, task, seen):
    where = "tasks[%d]" % i
    if type(task) is not dict or set(task) != TASK_KEYS:
        return [where + ": keys must be " + ", ".join(sorted(TASK_KEYS))]
    out = []
    tid, risk, steps, verify = task["id"], task["risk"], task["steps"], task["verify"]
    if type(tid) is not str or len(tid) > MAX_ID or not ID_RE.fullmatch(tid):
        out.append(where + ".id: bad id")
    elif tid in seen:
        out.append(where + ".id: duplicate " + tid)
    else:
        seen.add(tid)
    _text(where + ".app", task["app"], out)
    if type(steps) is not list or not 1 <= len(steps) <= 8:
        out.append(where + ".steps: need a list of 1..8")
        steps = []
    for j, step in enumerate(steps):
        _text("%s.steps[%d]" % (where, j), step, out)
    if type(risk) is not str or risk not in RISKS:
        out.append(where + ".risk: must be low, medium or high")
    if type(verify) is not dict or set(verify) != VERIFY_KEYS:
        return out + [where + ".verify: needs exactly kind, target, expect"]
    kind, target = verify["kind"], verify["target"]
    if type(kind) is not str or kind not in KINDS:
        out.append(where + ".verify.kind: unknown")
    _text(where + ".verify.target", target, out)
    _text(where + ".verify.expect", verify["expect"], out)
    # The risk_classes text promises these; enforce them.
    is_file = kind in FILE_KINDS
    if is_file and not (type(target) is str and target.startswith(TRIAL)):
        out.append(where + ": file target outside the trial folder")
    if risk == "low" and kind != "window_text":
        out.append(where + ": low risk must only read a window")
    if risk == "medium" and not is_file:
        out.append(where + ": medium risk must write in the trial folder")
    if risk == "high" and not any(type(s) is str and s.startswith("Undo: ") for s in steps):
        out.append(where + ": high risk needs an Undo step")
    if kind == "setting_value" and risk != "high":
        out.append(where + ": a setting change is high risk")
    return out


def validate(doc):
    """Schema problems of a parsed catalog; [] means valid; never raises."""
    if type(doc) is not dict or set(doc) != TOP_KEYS:
        return ["top level must be exactly version, risk_classes, tasks"]
    out = []
    if type(doc["version"]) is not int or doc["version"] != 1:
        out.append("version must be the int 1")
    classes = doc["risk_classes"]
    if type(classes) is not dict or set(classes) != set(RISKS):
        out.append("risk_classes must name low, medium, high")
    else:
        for name in RISKS:
            _text("risk_classes." + name, classes[name], out)
    tasks = doc["tasks"]
    if type(tasks) is not list or not 18 <= len(tasks) <= 22:
        return out + ["tasks must be a list of 18..22"]
    seen = set()
    for i, task in enumerate(tasks):
        out.extend(_task(i, task, seen))
    return out


def _strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


def _with(doc, path, value):
    out = copy.deepcopy(doc)
    node = out
    for key in path[:-1]:
        node = node[key]
    if value is DELETE:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return out


def _real():
    doc, problems = load_bytes(read_catalog())
    return doc, problems


class TestCatalogFile(unittest.TestCase):
    def setUp(self):
        self.doc, self.problems = _real()

    def test_loads_strictly_from_bytes(self):
        self.assertEqual(self.problems, [])
        self.assertIsInstance(self.doc, dict)

    def test_schema_valid(self):
        self.assertEqual(validate(self.doc), [])

    def test_about_twenty_tasks_every_risk_class_used(self):
        tasks = self.doc["tasks"]
        self.assertTrue(18 <= len(tasks) <= 22, len(tasks))
        self.assertEqual({t["risk"] for t in tasks}, set(RISKS))

    def test_unique_ids(self):
        ids = [t["id"] for t in self.doc["tasks"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_task_has_verification_target(self):
        for task in self.doc["tasks"]:
            with self.subTest(id=task["id"]):
                verify = task["verify"]
                self.assertIn(verify["kind"], KINDS)
                self.assertTrue(verify["target"].strip())
                self.assertTrue(verify["expect"].strip())

    def test_no_credential_or_payment_task(self):
        for text in _strings(self.doc):
            self.assertIsNone(FORBIDDEN.search(text), text)

    def test_no_protected_path(self):
        for text in _strings(self.doc):
            self.assertIsNone(PROTECTED.search(text), text)


class TestValidatorRejects(unittest.TestCase):
    def setUp(self):
        self.base, _ = _real()

    def _refused(self, raw):
        doc, problems = load_bytes(raw)
        self.assertTrue(problems or validate(doc), raw[:80])

    def test_hostile_json_refused(self):
        each(self, HOSTILE_JSON, lambda text: self._refused(text.encode("utf-8")))

    def test_byte_level_refusals(self):
        good = json.dumps(self.base).encode("utf-8")
        self.assertEqual(load_bytes(good)[1], [])
        for raw in (
            deep_json().encode("ascii"),
            b"\xef\xbb\xbf" + good,
            good.replace(b'"version"', b'"versi\xff"'),
            good + b" " * MAX_BYTES,
            good.replace(b'"version": 1', b'"version": 1.0'),
            good.decode("utf-8"),
            b"",
        ):
            with self.subTest(raw=repr(raw)[:60]):
                self.assertNotEqual(load_bytes(raw)[1], [])

    def test_read_missing_is_empty_and_real_within_cap(self):
        self.assertEqual(len(read_catalog(ROOT / "missing-cuse.json")), 0)
        self.assertLessEqual(len(read_catalog()), MAX_BYTES)

    def test_wrong_types_in_every_field(self):
        fields = (
            ("version",), ("tasks", 0, "id"), ("tasks", 0, "app"), ("tasks", 0, "steps", 0),
            ("tasks", 0, "risk"), ("tasks", 0, "verify", "kind"),
            ("tasks", 0, "verify", "target"), ("tasks", 0, "verify", "expect"),
            ("risk_classes", "low"),
        )
        bad = HOSTILE_NUMBERS + (["x"], {"x": 1})
        for path in fields:
            # A numeric str is still a str: it is wrong only for the int version field.
            values = bad if path == ("version",) else tuple(v for v in bad if type(v) is not str)
            each(self, values, lambda v, p=path: self.assertTrue(validate(_with(self.base, p, v))))

    def test_hostile_text_in_every_text_field(self):
        fields = (
            ("tasks", 0, "id"), ("tasks", 0, "app"), ("tasks", 0, "steps", 0),
            ("tasks", 0, "risk"), ("tasks", 0, "verify", "kind"),
            ("tasks", 0, "verify", "target"), ("tasks", 0, "verify", "expect"),
            ("risk_classes", "low"),
        )
        for path in fields:
            each(self, HOSTILE_TEXT, lambda v, p=path: self.assertTrue(validate(_with(self.base, p, v))))

    def test_mutations_refused(self):
        b = self.base
        first = b["tasks"][0]["id"]
        cases = (
            ("duplicate id", ("tasks", 1, "id"), first),
            ("uppercase id", ("tasks", 0, "id"), "Notepad-New"),
            ("long id", ("tasks", 0, "id"), "a" * (MAX_ID + 1)),
            ("missing verify", ("tasks", 0, "verify"), DELETE),
            ("missing risk", ("tasks", 0, "risk"), DELETE),
            ("empty target", ("tasks", 0, "verify", "target"), ""),
            ("empty expect", ("tasks", 0, "verify", "expect"), ""),
            ("unknown kind", ("tasks", 0, "verify", "kind"), "screenshot"),
            ("extra task key", ("tasks", 0, "url"), "x"),
            ("extra verify key", ("tasks", 0, "verify", "url"), "x"),
            ("extra top key", ("extra",), "x"),
            ("missing risk class", ("risk_classes", "high"), DELETE),
            ("version 2", ("version",), 2),
            ("password step", ("tasks", 0, "steps"), ["Type the password."]),
            ("payment step", ("tasks", 0, "steps"), ["Pay the invoice."]),
            ("card step", ("tasks", 0, "steps"), ["Enter the card number."]),
            ("login app", ("tasks", 0, "app"), "Log in"),
            ("token expect", ("tasks", 0, "verify", "expect"), "token"),
            ("db target", ("tasks", 0, "verify", "target"), TRIAL + "\\jarvis.db"),
            ("env step", ("tasks", 0, "steps"), ["Open .env in Notepad."]),
            ("data dir", ("tasks", 0, "verify", "target"), TRIAL + "\\data\\x.txt"),
            ("home dir", ("tasks", 0, "verify", "target"), "%USERPROFILE%\\.jarvis\\x"),
            ("outside trial", ("tasks", 0, "verify", "target"), "%USERPROFILE%\\x.txt"),
            ("outer spaces", ("tasks", 0, "app"), " Notepad"),
            ("high without undo", ("tasks", 0, "risk"), "high"),
            ("low writes a file", ("tasks", 0, "risk"), "low"),
            ("setting at medium", ("tasks", 0, "verify", "kind"), "setting_value"),
            ("no steps", ("tasks", 0, "steps"), []),
            ("too many steps", ("tasks", 0, "steps"), ["Open Notepad."] * 9),
            ("steps not list", ("tasks", 0, "steps"), "Open Notepad."),
            ("task not object", ("tasks", 0), "x"),
            ("verify not object", ("tasks", 0, "verify"), "x"),
            ("too few tasks", ("tasks",), b["tasks"][:5]),
            ("too many tasks", ("tasks",), b["tasks"] + b["tasks"][:5]),
            ("classes not object", ("risk_classes",), []),
        )
        for name, path, value in cases:
            with self.subTest(name=name):
                self.assertTrue(validate(_with(b, path, value)))
        self.assertTrue(validate([]))


class TestStaticOnly(unittest.TestCase):
    def test_no_runtime_reader_yet(self):
        needle = re.compile(r"\bcuse\b|cuse[/\\]")
        for folder in ("jarvis", "scripts"):
            for path in sorted((ROOT / folder).rglob("*.py")):
                text = path.read_text(encoding="utf-8", errors="replace")
                self.assertIsNone(needle.search(text), str(path))

    def test_load_opens_only_catalog_no_network(self):
        opened = []
        real_open = open

        def spy(path, *args, **kwargs):
            opened.append(Path(path))
            return real_open(path, *args, **kwargs)

        boom = mock.Mock(side_effect=AssertionError("network"))
        with mock.patch("builtins.open", spy), \
                mock.patch.object(socket.socket, "connect", boom), \
                mock.patch.object(socket, "create_connection", boom):
            doc, problems = load_bytes(read_catalog())
            self.assertEqual(problems + validate(doc), [])
        self.assertEqual(opened, [CATALOG])
        boom.assert_not_called()


if __name__ == "__main__":
    unittest.main()
