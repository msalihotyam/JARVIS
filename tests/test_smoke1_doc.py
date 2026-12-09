"""SMOKE1-PS: named tests for docs/SMOKE1.md acceptance 1-4 and the module-name negative."""
import pathlib
import re
import unicodedata
import unittest
from tests import adversarial
ROOT = pathlib.Path(__file__).resolve().parents[1]
DOC = (ROOT / 'docs' / 'SMOKE1.md').read_text(encoding='utf-8')
ALLOWED = {'python -m jarvis.face.service_host', 'python -m jarvis.face.shell',
           r'python -m jarvis.face.devices --root C:\dev\JARVIS list'}
PROT = re.compile(r'jarvis\.db|\.jarvis\b|\.env\b|\bdata[\\/]')
BAD = re.compile(PROT.pattern + r'|[\u0370-\u052f]|[>|;&]|\b(push|reset|clean|restore|stash|rm|del|erase|ri|rd|rmdir|mv|cp|sc|ni|ac|iex'
                 r'|(remove|set|add|clear|new|move|copy|rename)-(item|content|itemproperty)|out-file|(stop|tee|export|invoke|uninstall|format)-\w+'
                 r'|reg\s+delete|taskkill)\b')
CMD = re.compile(r'(python\d*|py|git|uv|pip\d*|pwsh|powershell|cmd|start|\.[\\/])\b')
PROSE_CMD = re.compile(r"\b(python\d*|py|cmd)\b(?!['’])|\b(pwsh|powershell)(\.exe)?\s+-\w|\b\w+-(item|content|file)\b"  # PowerShell'de is prose
                       r'|\bgit\s+(push|pull|reset|clean|restore|stash|checkout|switch|commit|rm|mv|add|merge|rebase|branch)\b'
                       r'|\b(del|erase|rmdir|taskkill)\b|\breg\s+delete\b')
LABEL = re.compile(r'\s*[-*]\s*+\**+(?!(Makine|Yap|Beklenen|Olmazsa|Not)\b)[A-Za-z][A-Za-z ]*:')  # only Turkish labels
def visible(t): return re.sub(r'(?s)<!--.*?-->', '', t)
def norm(s): return unicodedata.normalize('NFKC', ''.join(c for c in s if unicodedata.category(c) != 'Cf')).casefold()
def steps(t): return re.split(r'(?m)^##? *(?=\d+[.)])', t)[1:]
def a1(t):
    n = [int(x) for x in re.findall(r'(?m)^##? *([0-9]+)[.)]', t)]
    return [] if n == list(range(1, 11)) and all(
        s.count('\n- Beklenen:') == 1 and s.count('\n- Olmazsa:') == 1 for s in steps(visible(t))) else ['a1']
def a2(t):
    out = []
    for i, s in enumerate(steps(t), 1):
        k = ''.join(re.findall(r'(?s)<!-- kanıt:(.*?)-->', s))
        refs = re.findall(r'jarvis[\\/][\w/\\.-]*\.\w+', k)  # every cited path must exist, :N or not
        if not re.search(r'jarvis/[\w/.-]+\.\w+:\d+', k) or not all(
                '\\' not in p and '..' not in p and (ROOT / p).is_file() for p in refs):
            out.append(i)
    return out
def a3(t):
    v = visible(t)  # fenced (``` or ~~~), indented, <code>/<pre> and inline spans are code; command words left in prose fail
    fence = r'(?s)(```|~~~)[^\n]*\n(.*?)\1'
    spans = [m[1] for m in re.findall(fence, v)] + re.findall(r'(?m)^(?: {4,}|\t+)(\S.*)', re.sub(fence, '', v))
    rest = re.sub(r'`[^`]+`', '', re.sub(fence, '', v))
    spans += re.findall(r'`([^`]+)`', re.sub(fence, '', v)) + [x for x in rest.splitlines() if PROSE_CMD.search(norm(x))]
    spans += [m[1] for m in re.findall(r'(?si)<(code|pre)>(.*?)</\1>', v)] + [x for x in v.splitlines() if PROT.search(norm(x))]
    return [s for s in spans for n in [norm(s).strip()] if BAD.search(n) or (CMD.match(n) or PROSE_CMD.search(n)) and n not in {norm(a) for a in ALLOWED}]
def a4(t):
    lines = visible(t).splitlines()
    return [x for x in lines if len(x.expandtabs()) > 80 or x.strip().strip('|').count('|') > 2
            or LABEL.match(x)] + ([] if re.search('[ğışçöüİ]', t) else ['tr'])
def n1(t): return [m for m in ('brain' + '_fs', 'talk' + '_card') if m in norm(t).replace('\\', '')]
PRE = {4: 'Telegram açık (`telegram_live`)', 8: 'beyin açık (`brain_live`)'}  # steps whose Beklenen needs a service flag
def p1(t):  # the precondition line must sit once inside the step's Beklenen item, in a step with no HTML that could hide it
    s = steps(visible(t))
    b = [re.search(r'(?s)\n- Beklenen:(.*?\n)- Olmazsa:', x) for x in s]
    return [i for i, f in PRE.items() if len(b) < i or not b[i - 1] or '<' in s[i - 1] or norm(b[i - 1][1]).count('ön koşul') != 1
            or '\n  Ön koşul: servis ayarında %s; ÖN kurar.\n' % f not in b[i - 1][1]]
COMPOUND = {'if', 'elif', 'else', 'for', 'while', 'with', 'try', 'except', 'finally', 'class', 'match', 'case'}  # one-line def is E704, not selected
def lint(src):  # ruff E401/E701/E702/E703 offline, per logical line: one import per line, nothing after a header ':', no ';'
    import io
    import tokenize
    out, toks = [], []
    skip = {tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT} | {getattr(tokenize, n, -1) for n in ('FSTRING_MIDDLE', 'TSTRING_MIDDLE')}
    for t in tokenize.generate_tokens(io.StringIO(src).readline):
        if t.type not in (tokenize.NEWLINE, tokenize.ENDMARKER):
            if t.type not in skip:  # f-string text is not code: its ';' or '(' must not count
                toks.append(t)
            continue
        depth, lam, colon = 0, 0, False
        for i, k in enumerate(toks):
            depth += (k.string in ('(', '[', '{')) - (k.string in (')', ']', '}'))
            if depth:
                continue
            if k.string == ';' or k.string == ',' and toks[0].string == 'import':
                out.append(k.start[0])
            elif k.string == 'lambda':
                lam += 1
            elif k.string == ':' and lam:
                lam -= 1
            elif k.string == ':' and not colon and (toks[0].string in COMPOUND or toks[0].string == 'async' and toks[1].string != 'def'):
                colon = True
                if i + 1 < len(toks) and not (toks[0].string == 'class' and [x.string for x in toks[i + 1:]] == ['...']):  # ruff allows class A: ...
                    out.append(k.start[0])
        toks = []
    return sorted(set(out))
STEP1 = '## 1. Pencere açılır\n'
def ins(x): return DOC.replace(STEP1, STEP1 + x + '\n')
def kanit(x): return re.sub(r'<!-- kanıt:.*?-->', '<!-- kanıt: jarvis/face/shell.py:2 ' + x.replace('\\', '\\\\') + ' -->', DOC, count=1)
CASES = {a1: [DOC.replace('\n- Olmazsa:', '\n- Hata:', 1), DOC.replace('\n- Beklenen:', '\n- Beklenen:\n- Beklenen:', 1),
              DOC.replace('## 10. ', '## 11. '), DOC.replace('## 2. ', '## 3. ', 1), DOC.split('## 10. ')[0],
              DOC + '\n## 11. Fazla\n- Beklenen: x\n- Olmazsa: y\n', DOC.replace('\n- Beklenen:', '\n<!--\n- Beklenen: -->', 1)],
         a2: [DOC.replace('<!-- kanıt:', '<!-- not:', 1), re.sub(r'<!-- kanıt:.*?-->', '<!-- kanıt: service_host -->', DOC, count=1),
              DOC.replace('jarvis/face/service_host.py:476', 'jarvis/face/nope.py:476', 1), kanit('jarvis/face/gone.py'),
              kanit(r'jarvis\face\shell.py:3'), kanit('jarvis/../CLAUDE.md:1')],
         a3: [ins('`%s`' % c) for c in (
             'del x', 'rm -r x', 'ri x', 'rd /s x', 'Remove-Item x', 'REMOVE-ITEM x', 'rem\u200bove-item x', 'rem\u00adove-item x',
             'Set-Content x y', 'Out-File x', 'ni x', 'echo a > x', 'echo a >> x', 'type x | iex', 'git push', 'git reset --hard',
             'git clean -fdx', r'type data\jarvis.db', 'type data/jarvis.db', r'type ~\.jarvis\x', r'dir $env:USERPROFILE\.jarvis',
             r'dir %USERPROFILE%\.jarvis', 'type .env', 'python -m jarvis.face.wipe', '\uff52\uff4d x', 'a; b', 'a && b',
             'python3 -m jarvis.face.wipe', 'r\u0435move-item x', 'Remove-Item\nx', r'Remove-ItemProperty HKCU:\x y',
             r'reg delete HKCU\x /f', 'taskkill /f /im x.exe', 'Stop-Process -Name x', 'Tee-Object x')]
             + [ins(x) for x in ('```\nRemove-Item x\n```', '~~~\nRemove-Item x\n~~~', '\n    Remove-Item x', 'Komut: Remove-Item x',
                                 'Sonra git push yap.', r'<code>del data\jarvis.db</code>', '\n        rd /s /q C:\\x',
                                 r'Sonra şunu çalıştır: del data\jarvis.db', 'powershell -c x')],
         a4: [ins('x' * 81), ins('| a | b | c | d |'), ins('a | b | c | d'), ins('\t' * 20 + 'x'),
              DOC.replace('\n- Beklenen:', '\n- Expected:', 1), ins('- machine: x'), ins('**Expected:** x'), re.sub('[ğışçöüİ]', 'i', DOC)],
         n1: [DOC + '<!-- ' + 'brain' + '_fs -->', DOC + 'talk' + '_card', DOC + 'brain\u200b' + '_fs', DOC + 'brain\\' + '_fs'],
         p1: [DOC.replace('  \u00d6n ko\u015ful: servis ayar\u0131nda beyin', '  Ko\u015ful yok: beyin', 1),
              DOC.replace('\n  \u00d6n ko\u015ful: servis ayar\u0131nda beyin', '\n<!-- \u00d6n ko\u015ful: servis ayar\u0131nda beyin', 1).replace(
                  '(`brain_live`); \u00d6N kurar.\n', '(`brain_live`); \u00d6N kurar. -->\n', 1),
              DOC.replace('(`brain_live`)', '(`telegram_live`)', 1), DOC.replace('(`telegram_live`); \u00d6N kurar.', '(`telegram_live`).', 1),
              DOC.split('## 8. ')[0], DOC.replace('\n  Ön koşul: servis ayarında beyin açık (`brain_live`); ÖN kurar.\n', '\n', 1).replace(
                  'yapıştırma).\n', 'yapıştırma).\n  Ön koşul: servis ayarında beyin açık (`brain_live`); ÖN kurar.\n', 1)]
             + [DOC.replace('\n  Ön koşul: servis ayarında beyin', '\n  <%s>Ön koşul: servis ayarında beyin' % w, 1).replace(
                 '(`brain_live`); ÖN kurar.\n', '(`brain_live`); ÖN kurar.</%s>\n' % w.split()[0], 1) for w in ('style', 'script', 'details', 'div hidden')]
             + [DOC.replace('(`brain_live`); ÖN kurar.\n', '(`brain_live`); ÖN kurar.\n  Ön koşul: servis ayarında beyin kapalı.\n', 1)]}
class Smoke1DocTests(unittest.TestCase):
    def test_doc_meets_acceptance(self):
        for check in CASES:
            with self.subTest(check=check.__name__):
                self.assertEqual(check(DOC), [])
        self.assertEqual(a3(ins("Önce PowerShell penceresini aç. Sırayla git.")), [])  # plain Turkish prose is not a command
    def test_broken_docs_are_rejected(self):
        for check, docs in CASES.items():
            adversarial.each(self, docs, lambda d: self.assertTrue(check(d), check.__name__))
    def test_hostile_text_in_span_never_crashes(self):
        adversarial.each(self, adversarial.HOSTILE_TEXT, lambda h: self.assertIsInstance(a3(ins('`' + h + '`')), list))
    def test_module_passes_ruff_gate(self):
        self.assertEqual(lint(pathlib.Path(__file__).read_text(encoding='utf-8')), [])
        for bad in ('import a, b\n', 'if x: y\n', 'with x:  pass\n', 'x = 1; y = 2\n', 'for a in b: c\n',
                    'if (a or\n        b): c\n', 'with x(a,\n       b): pass\n', 'while f(\n  1): g()\n',
                    'if a:\n    b\nelse: c\n', 'class A: pass\n', 'try: x\nexcept E:\n    y\n', 'def f():\n    a = 1; b = 2\n',
                    'async def f():\n    async with x: y\n', 'match x:\n    case 1: y\n', 'x = f"("; y = 2\n', 'if f"(": y\n'):
            with self.subTest(bad=bad):
                self.assertTrue(lint(bad))
        self.assertEqual(lint('f = lambda: 1\nif {1: 2}:\n    x = a[1:2]\nfrom a import b, c\ndef g(): return 1\nasync def h(): pass\n'
                              'x = f"{a};{b}"\nclass A: ...\n'), [])
if __name__ == '__main__':
    unittest.main()
