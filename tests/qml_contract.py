"""Check QML written by our lanes, which is assumed to be non-hostile.

Non-goals for review include hidden or obfuscated code, escaped identifiers,
regex literals, template strings, multi-line strings, code built at run time,
and JavaScript function bodies beyond the specified line rules.
"""

import re
from dataclasses import dataclass


HEX = re.compile(r'"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})"')
BARE = re.compile(
    r"^\s*(?:anchors\.)?"
    r"(width|height|implicitWidth|implicitHeight|radius|spacing|padding|"
    r"leftPadding|rightPadding|topPadding|bottomPadding|margins|leftMargin|"
    r"rightMargin|topMargin|bottomMargin|font\.pixelSize|border\.width|x|y)"
    r"\s*:\s*\+?0*"
    r"(?:(?:[3-9]|[1-9][0-9]+)(?:\.[0-9]*)?|2\.0*[1-9][0-9]*)\s*$"
)
HOLD = re.compile(r"\b(?:onPressAndHold|pressAndHoldInterval)\b")
ACCESS = re.compile(
    r"\b(?:XMLHttpRequest|Qt\.openUrlExternally|Qt\.createQmlObject|WebSocket)\b"
    r"|^\s*import\s+(?!QtQuick(?:\.(?:Controls|Layouts|Window|Shapes|Effects))?"
    r"(?=\s|;|$)"
    r"|JarvisFace\s+1\.0\s*;?\s*$)\S+"  # ASTRA1BRFIXRFIX: our own Theme singleton module (view.py), exactly
)
RICH = re.compile(r"\btextFormat\s*:(?!\s*Text\.PlainText\s*(?:[;}]|$))\s*\S.*")
TIMER = re.compile(r"\bTimer\s*\{")
NAME = re.compile(r'\bobjectName\s*:\s*"([^"]*)"')

_COMMENT_OR_STRING = re.compile(r'//|/\*|"[^"\\]*(?:\\.[^"\\]*)*(?:"|\\?$)')
_STRING = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*(?:"|\\?$)')
_BARE_EXEMPTION =re.compile(r"// contract-ok:\s*\S.*$")
_RULES = (
    ("HEX", HEX),
    ("BARE", BARE),
    ("HOLD", HOLD),
    ("ACCESS", ACCESS),
    ("RICH", RICH),
    ("TIMER", TIMER),
)


@dataclass(frozen=True)
class Finding:
    rule: str
    line: int
    detail: str


def _blank_comments(line, in_block):
    parts = []
    position = 0
    while position < len(line):
        if in_block:
            end = line.find("*/", position)
            if end == -1:
                parts.append(" " * (len(line) - position))
                break
            end += 2
            parts.append(" " * (end - position))
            position = end
            in_block = False
            continue

        match = _COMMENT_OR_STRING.search(line, position)
        if match is None:
            parts.append(line[position:])
            break
        parts.append(line[position:match.start()])
        token = match.group()
        position = match.end()
        if token == "//":
            parts.append(" " * (len(line) - match.start()))
            break
        if token == "/*":
            parts.append("  ")
            in_block = True
        else:
            parts.append(token)

    return "".join(parts), in_block


def check(text, clickable_names=()) -> list[Finding]:
    """Scan QML and return findings sorted by line, rule, and detail."""
    findings = []
    missing_names = set(clickable_names)
    in_block = False
    for number, original in enumerate(text.splitlines(), start=1):
        line, in_block = _blank_comments(original, in_block)
        if missing_names:
            missing_names.difference_update(NAME.findall(line))
        for rule, pattern in _RULES:
            # RICH is unanchored, so a "textFormat:" inside a string must not count.
            match = pattern.search(_STRING.sub('""', line) if rule == "RICH" else line)
            if match is None or (rule == "BARE" and _BARE_EXEMPTION.search(original)):
                continue
            findings.append(Finding(rule, number, match.group().strip()))

    findings.extend(Finding("NAME", 0, name) for name in missing_names)
    return sorted(findings, key=lambda finding: (finding.line, finding.rule, finding.detail))


def check_file(path) -> list[Finding]:
    """Read a UTF-8 QML file and report read or decode errors at line zero."""
    try:
        with open(path, encoding="utf-8") as source:
            text = source.read()
    except (OSError, ValueError, TypeError) as error:
        return [Finding("READ", 0, str(error))]
    return exempt(str(path).replace("\\", "/").rsplit("/", 1)[-1], check(text))


def exempt(name, findings) -> list[Finding]:
    """FACEEXPORT1: FaceWindow.qml alone may import QtQuick.Dialogs (its one save dialog)."""
    return [finding for finding in findings
            if not (name == "FaceWindow.qml" and finding.rule == "ACCESS" and "QtQuick.Dialogs" in finding.detail)]
