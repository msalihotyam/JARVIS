@jarvis lane=KONTROLLISTE1 model=opus effort=high base=0000000000000000000000000000000000000000
SPEC (KONTROLLISTE1):
id: KONTROLLISTE1 | tier: T2 | effort: high
objective: A checklist of triggers that the conveyor evaluates before dispatch.
acceptance: 1) every trigger is read from dev/checklist/triggers.json. 2) the conveyor refuses dispatch while a trigger is open.
Tonight's STOP: the conveyor writes the backlog file, so the backlog CRLF guard row had to be owned; the spec did not declare it.
DOKUNULAN KORUMALAR: conveyor.protected, durations
OWNED: dev/checklist/triggers.json (new), scripts/checklist.py (new), tests/test_checklist.py (new), scripts/conveyor.py, scripts/test_durations.d/KONTROLLISTE1.json (new), build/reports/KONTROLLISTE1.md (new)
