@jarvis lane=JOBCARD1 model=opus effort=high base=0000000000000000000000000000000000000000
SPEC (JOBCARD1):
id: JOBCARD1 | tier: T2 | effort: high
objective: A pure job-status summary module for the job card; reads a status record and returns a redacted one-line summary.
acceptance: 1) every status kind renders one line. 2) secrets in the record are redacted before rendering.
Tonight's STOP: the new module imports the redaction helper, so the redaction importers guard row had to be owned; the spec did not declare it.
DOKUNULAN KORUMALAR: {card}.name, {bf}.users, conv_request.importers, engine_proc.importers, outbox.importers, durations
OWNED: jarvis/job_status.py (new), tests/test_job_status.py (new), scripts/test_durations.d/JOBCARD1.json (new), build/reports/JOBCARD1.md (new)
