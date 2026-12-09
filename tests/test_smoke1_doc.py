"""SMOKE1-PS: named tests for docs/SMOKE1.md acceptance 1-4 and the module-name negative."""
import pathlib, re, unicodedata, unittest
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
                '\\' not in p and '..' not in p and (ROOT / p).is_file() for p in refs): out.append(i)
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
         n1: [DOC + '<!-- ' + 'brain' + '_fs -->', DOC + 'talk' + '_card', DOC + 'brain\u200b' + '_fs', DOC + 'brain\\' + '_fs']}
class Smoke1DocTests(unittest.TestCase):
    def test_doc_meets_acceptance(self):
        for check in CASES:
            with self.subTest(check=check.__name__): self.assertEqual(check(DOC), [])
        self.assertEqual(a3(ins("Önce PowerShell penceresini aç. Sırayla git.")), [])  # plain Turkish prose is not a command
    def test_broken_docs_are_rejected(self):
        for check, docs in CASES.items():
            adversarial.each(self, docs, lambda d: self.assertTrue(check(d), check.__name__))
    def test_hostile_text_in_span_never_crashes(self):
        adversarial.each(self, adversarial.HOSTILE_TEXT, lambda h: self.assertIsInstance(a3(ins('`' + h + '`')), list))
if __name__ == '__main__':
    unittest.main()
