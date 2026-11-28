"""The QML is written by our lanes and is not hostile.

Non-goals for review include hidden or obfuscated code, escaped identifiers,
regex literals, template strings, multi-line strings, code built at run time,
and JavaScript function bodies beyond the specified line rules.
"""

import ast
import io
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import qml_contract
from tests.adversarial import each
from tests.qml_contract import Finding, check, check_file


class QmlContractTests(unittest.TestCase):
    def test_clean_sample(self):
        text = """import QtQuick
import QtQuick.Controls 2.15 as Controls
import QtQuick.Layouts
import QtQuick.Window
import QtQuick.Shapes
import QtQuick.Effects
Item {
    objectName: "action"
    textFormat: Text.PlainText
    width: face.tokens.x
}
"""
        self.assertEqual(check(text, ("action",)), [])

    def test_each_rule_in_isolation(self):
        cases = (
            ('color: "#abc"', "HEX"),
            ('color: "#abcd"', "HEX"),
            ('color: "#AB01ef"', "HEX"),
            ('color: "#AB01ef09"', "HEX"),
            ("width: 3", "BARE"),
            ("onPressAndHold: activate()", "HOLD"),
            ("pressAndHoldInterval: delay", "HOLD"),
            ("XMLHttpRequest", "ACCESS"),
            ("Qt.openUrlExternally(url)", "ACCESS"),
            ("Qt.createQmlObject(source)", "ACCESS"),
            ("WebSocket {}", "ACCESS"),
            ("import QtQuick.Controls.Other 1.0", "ACCESS"),
            ('import "local"', "ACCESS"),
            ("textFormat: Text.RichText", "RICH"),
            ("textFormat: Text.PlainText + other", "RICH"),
            ("Text { textFormat: Text.RichText }", "RICH"),
            ("Text { text: x; textFormat: Text.StyledText }", "RICH"),
            ("Text { textFormat: Text.PlainTextX }", "RICH"),
            ("Text { textFormat: rich ? Text.RichText : Text.PlainText }", "RICH"),
            ("label.textFormat: Text.MarkdownText", "RICH"),
            ("Timer { interval: delay }", "TIMER"),
        )

        def assert_rule(case):
            line, rule = case
            self.assertEqual(
                [(finding.rule, finding.line) for finding in check("\n" + line)],
                [(rule, 2)],
            )

        each(self, cases, assert_rule)
        self.assertEqual(check("Item {}", ("action",)), [Finding("NAME", 0, "action")])

    def test_plain_text_format_followed_by_other_properties_is_clean(self):
        clean = (
            "textFormat: Text.PlainText; elide: Text.ElideRight",
            "Text { textFormat: Text.PlainText }",
            "Text { text: x; textFormat: Text.PlainText; elide: Text.ElideRight }",
            "Text { textFormat : Text.PlainText ;}",
            "\ttextFormat:Text.PlainText\t",
            "textFormat: Text.PlainText // note",
            "mytextFormat: Text.RichText",
            'Text { text: "textFormat: Text.RichText" }',
        )
        each(self, clean, lambda line: self.assertEqual(check(line), []))

    def test_comments_and_double_quoted_strings(self):
        text = """// color: "#abc"
/* Timer {
   objectName: "ignored"
   color: "#abcd"
*/
objectName: "#x" // color: "#abc"
property string url: "https://example.invalid/*" + "#abcd" // "#123"
/* comment */ height: 44
"""
        self.assertEqual(
            [(finding.rule, finding.line) for finding in check(text, ("#x", "ignored"))],
            [("NAME", 0), ("HEX", 7), ("BARE", 8)],
        )

    def test_bare_number_boundary(self):
        for value in ("0", "1", "2", "1.5", "parent.width", "face.tokens.x"):
            with self.subTest(value=value):
                self.assertEqual(check(f"width: {value}"), [])
        text = "width: 3\nheight: 44\nfont.pixelSize: 12.5\nanchors.leftMargin: 3"
        self.assertEqual(
            [(finding.rule, finding.line) for finding in check(text)],
            [("BARE", 1), ("BARE", 2), ("BARE", 3), ("BARE", 4)],
        )

    def test_contract_ok_only_exempts_bare_with_a_reason(self):
        text = (
            "width: 3 // contract-ok: preview sample\n"
            "height: 44 // contract-ok:   \n"
            "Timer {} // contract-ok: preview sample"
        )
        self.assertEqual(
            [(finding.rule, finding.line) for finding in check(text)],
            [("BARE", 2), ("TIMER", 3)],
        )

    def test_findings_are_sorted_and_repeatable(self):
        text = 'Timer { onPressAndHold: activate("#abc") }\nwidth: 3'
        names = ("z", "a")
        result = check(text, names)
        self.assertEqual(result, check(text, names))
        keys = [(finding.line, finding.rule, finding.detail) for finding in result]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(keys), 6)

    def test_file_reads_utf8_and_reports_read_errors(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).with_name("fixtures")) as tmp:
            path = Path(tmp) / "sample.qml"
            text = 'objectName: "ışık"\nwidth: 3'
            path.write_bytes(text.encode("utf-8"))
            self.assertEqual(check_file(path), check(text))
            path.write_bytes(b"\xff")
            self.assert_read_finding(path)
            self.assert_read_finding(path.with_name("missing.qml"))

    def assert_read_finding(self, path):
        findings = check_file(path)
        self.assertEqual([(finding.rule, finding.line) for finding in findings], [("READ", 0)])
        self.assertTrue(findings[0].detail)

    def test_one_mebibyte_file_within_time_bound(self):
        size = 1024 * 1024
        line = "    width: face.tokens.x\n"
        violation = "height: 44\n"
        text = (line * ((size - len(violation)) // len(line)) + violation).ljust(size)
        self.assertEqual(len(text), size)
        with patch("builtins.open", return_value=io.StringIO(text)):
            start = time.perf_counter()
            findings = check_file("large.qml")
            elapsed = time.perf_counter() - start
        self.assertEqual([finding.rule for finding in findings], ["BARE"])
        self.assertLess(elapsed, 5.0)

    def test_helper_imports_only_re_and_dataclasses(self):
        source = Path(qml_contract.__file__).read_text(encoding="utf-8")
        imports = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.add("." * node.level + (node.module or ""))
        self.assertEqual(imports, {"re", "dataclasses"})
