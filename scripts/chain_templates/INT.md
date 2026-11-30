@jarvis lane={ID} model=sonnet effort=medium base={MAIN}
LANE RULES: read build/conveyor/notes/LANE_RULES.md (CORE + INT). Integration of {SRC} ({TIER}), written by the pre-approved chain (no new authority).
CANDIDATE FLOW (CONVINT; do NOT move local main yourself):
0. PREFLIGHT (BLOCKED if any fails): local main == origin/main == {MAIN}; build/reports/{SRC}.md names COMMIT {SHA}.
1. In your worktree: git switch -c cand/{BRANCH} {MAIN}; git cherry-pick {SHA} (one commit, never merge).
   Expected files only: {FILES}. Paths under build/reports/ are not counted. Anything else or a conflict: STATUS BLOCKED naming it.
2. Checks: git diff --check {MAIN}..HEAD; python scripts/test_parallel.py <the test modules of the touched modules> (C3: exit 0, report planned units). NO local full suite. No live calls.
3. git push origin HEAD:refs/heads/ci/{BRANCH} (never --force, never main).
Report <report> = build/reports/{ID}.md: STATUS: CI_PENDING (or BLOCKED); exactly ONE "CANDIDATE SHA: <40 hex>" line and NO "NEW MAIN SHA" line;
CI BRANCH: ci/{BRANCH}; a PICKS block + FILES line + test counts. Name NO other CI branch. Do NOT restart the conveyor.
REPORT WRITE: write the whole report to "<report>.part" first; do not create, open or write "<report>" itself before the end; as the very last command of the run, move "<report>.part" onto "<report>" in one step (Move-Item -Force on PowerShell, mv -f on bash); after that move, never touch the report again; if the run must stop early, finish "<report>.part" with the blocked verdict and still make that one move.
THREAT MODEL (ÖN FRONT_20261130-0850; severity rule for findings):
- Internal API (callers are only JARVIS's own code: work_*, n6_*, conveyor helpers, pure jarvis/face modules). IN scope: wrong type, None, bool for a number, NaN / inf, huge numbers (10**400, above 2**53), str / dict subclasses, broken / missing / empty / directory files, two-process or two-thread races, symlink and path tricks, Windows-specific path forms. OUT of scope: objects whose metaclass raises; classes that deliberately break dunders (__eq__, __hash__, __name__, __len__, __iter__, __index__ ...); __new__ tricks leaving slots unset; corrupting the runtime with gc / sys.settrace / monkeypatch. An out-of-scope finding is a NIT: it opens no FIX and does not block.
- External boundary (anything that takes bytes or text from outside: wire / port decoding, network requests, files written by another process or the user, brain tool server inputs, Telegram, model answers): additionally IN scope: any byte sequence, broken JSON / UTF-8, duplicate keys, depth and size attacks. Hostile Python objects cannot arise there (data arrives as bytes), so that class is out of scope there too.
- Security invariants are NOT narrowed by this model: the read-only boundary, allow-lists, no leak of secret content and the ban on unauthorised live calls can always be MAJOR / BLOCKER.
