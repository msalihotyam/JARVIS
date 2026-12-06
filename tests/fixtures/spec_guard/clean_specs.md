=== docs_only
SPEC (DOCS1): a note only; no guard covers it.
DOKUNULAN KORUMALAR: yok
OWNED: docs/notes/DOCS1.md (new), build/reports/DOCS1.md (new)
=== conveyor_only
SPEC (CONV1): a conveyor change that does not touch the backlog writer.
DOKUNULAN KORUMALAR: conveyor.protected
OWNED: scripts/conveyor.py, tests/test_conveyor.py
=== qml_tokens
SPEC (PANEL1): a new QML panel using tokens that are on main.
DOKUNULAN KORUMALAR: tokens
TOKEN: color.base, space.8, space.space_4
OWNED: jarvis/face/qml/Panel.qml (new), tests/test_face_tokens.py
=== new_face_module
SPEC (BADGE1): a new face module; owns its allow line and the bulk import rows.
DOKUNULAN KORUMALAR: face_shell.allow, face_shell.imports, talk_redact.importers, {bf}.users, {card}.name, conv_request.importers, engine_proc.importers, outbox.importers
OWNED: jarvis/face/badge.py (new), tests/test_face_badge.py (new), tests/test_face_shell.py, tests/test_talk_redact.py, tests/test_{bf}.py, tests/test_{card}.py, tests/test_conv_request.py, tests/test_engine_proc.py, tests/test_face_outbox.py
