@jarvis lane={ID} model=sonnet effort=medium base={MAIN}
LANE RULES: read build/conveyor/notes/LANE_RULES.md (CORE + INT). Integration of {SRC} ({TIER}), written by the pre-approved chain (no new authority).
CANDIDATE FLOW (CONVINT; do NOT move local main yourself):
0. PREFLIGHT (BLOCKED if any fails): local main == origin/main == {MAIN}; build/reports/{SRC}.md names COMMIT {SHA}.
1. In your worktree: git switch -c cand/{BRANCH} {MAIN}; git cherry-pick {SHA} (one commit, never merge).
   Expected files only: {FILES}. Paths under build/reports/ are not counted. Anything else or a conflict: STATUS BLOCKED naming it.
2. Checks: git diff --check {MAIN}..HEAD; python scripts/test_parallel.py <the test modules of the touched modules> plus, when this prompt has a "GUARD MODULES:" line, every module on it, always and in the same run (a member entry never drops one; a red guard is a red run) (C3: exit 0, report planned units). NO local full suite. No live calls.
2b. Type gate (TRAINGUARD1B; after 2, before the push): python scripts/type_gate.py --check <each path printed by git diff --name-only --diff-filter=d {MAIN}..HEAD -- "*.py">. A nonzero exit is BLOCKED, the same as a red test. Copy its one line into the report: "type gate skipped: <reason>" as "TYPE GATE: skipped (<reason>)"; "type gate: no listed files" as "TYPE GATE: ok (no listed files)"; any other exit-0 line as "TYPE GATE: ok". Never run it with --install.
3. git push origin HEAD:refs/heads/ci/{BRANCH} (never --force, never main).
Report <report> = build/reports/{ID}.md: STATUS: CI_PENDING (or BLOCKED); exactly ONE "CANDIDATE SHA: <40 hex>" line and NO "NEW MAIN SHA" line;
CI BRANCH: ci/{BRANCH}; a PICKS block + FILES line + test counts. Name NO other CI branch. Do NOT restart the conveyor.
REPORT WRITE: C7 (write "<report>.part", then move it onto "<report>" once, as the last command; also when the run stops early).
