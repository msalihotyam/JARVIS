@jarvis lane=BRAINVIEWSRV1B model=opus effort=high base=0000000000000000000000000000000000000000
SPEC (BRAINVIEWSRV1B):
id: BRAINVIEWSRV1B | tier: T2 | effort: high
objective: Serve the brain view over the local wire and write a per-turn manifest; the brain stays read-only.
acceptance: 1) the view is served read-only. 2) every turn writes one manifest row.
Tonight's STOP: the new manifest module reads brain files, so the brain file-users guard row had to be owned; the spec did not declare it.
DOKUNULAN KORUMALAR: talk_redact.importers, {card}.name, conv_request.importers, engine_proc.importers, outbox.importers, brain_tools.static, brain_runtime.static, durations
OWNED: jarvis/brain_serve.py, jarvis/brain_runtime.py, tests/test_brain_view_wire.py (new), tests/test_brain_serve.py, tests/test_brain_runtime.py, tests/test_brain_canary_run.py, scripts/test_durations.d/BRAINVIEWSRV1.json (new), jarvis/brain_turn_manifest.py (new), tests/test_brain_turn_manifest.py (new), build/reports/BRAINVIEWSRV1B.md (new)
