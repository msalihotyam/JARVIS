# JARVIS Active State

Snapshot of NOW (runbook "Active state file"); last refreshed at main
53d80bf87b75ab5b7e456b7328d5c0a367c67af0 (STATEDOCS2, 2026-12-09).

## PROJECT STATE

Main = origin/main = 53d80bf (INT-TRAIN420). The last 20 commits on main
(`git log -20 --oneline`) are conveyor lanes and their review fixes:
POLISHC5/FIX (brain CLI starts suspended, is assigned to the job, then
resumed), N1GUARD1/FIX/FIX2/FIXCI (service_host import closure guard),
CIBRANCHRE1, SVCLAUNCH1/FIX/FIXCI2 (face launcher), DICTHIDE1/FIX (the
conversation stays visible in every dictation state), N5DORAGATE1-PS,
N3PIN1/FIX (service_host reaches no computer-use executor),
FACEEXPORT1/FIX/FIX2/FIX3 (export answer and table from the local window).
Roadmap: `JARVIS_V2PLUS_ROADMAP_AND_DECISIONS.md`; whether it is current:
emin değilim (not read for this refresh).

Delivery path: the conveyor (`scripts/conveyor.py`, runtime `build/conveyor/`,
RUNBOOK "Konveyor"). Lanes work in their own worktrees and commit only to
their branch; integration lanes (INT<n> / INT-TRAIN<n>) cherry-pick finished
lanes onto a candidate, push only `ci/*` and GitHub CI runs the full suite
(LANE_RULES I1-I7). `main` is pushed only by the conveyor's two-key gate
(key 1 = orchestrator approval file `build/approvals/push-<sha>`, key 2 =
the deterministic checks; RUNBOOK "Auto-push of main (two keys)"). Lane
events reach Salih through the pager (ntfy; RUNBOOK "Attention and pager").

## Open items

- Live status is not kept in this file: read the "JARVIS Pano" artifact
  (link below). `build/orch/ROUND_TODO.md` is the orchestrator's own round
  list, not a bootstrap source for interactive sessions.

## Decisions / external / backlog

- Load-sensitive list (RUNBOOK rule D; only the orchestrator edits):
  `test_ui.RailSwitchTests.test_switching_cards_closes_a_then_opens_b`,
  `test_ui.PrePolishTests.test_the_gauges_show_the_kernel_s_figures_or_nothing_at_all`
  and
  `test_browser_lifecycle.FailClosedTests.test_a_refusal_the_browser_will_not_acknowledge_destroys_the_tab`
  (orchestrator 2026-10-08: CDP timing under load; passes alone 3/3; follow-up
  F-bl makes its wait event-driven),
  `test_ui.ConversationUxTests.test_a_new_reply_glides_once_to_the_end_and_idle_does_not_move`
  and
  `test_ui.ConversationSurfaceTests.test_conversation_scrolling_keeps_the_reading_position`
  (orchestrator 2026-10-08: scroll-animation timing under load; pass alone;
  follow-up F-sc makes their waits event-driven),
  `test_ui.AuthorityTests.test_background_work_does_not_block_the_gui_thread`
  (orchestrator 2026-10-10: GUI-thread SQLite commit + WAL checkpoint takes
  0.03 s alone, 0.57 s only under full-suite disk load; follow-up F-gt (T2,
  memory.py/bridge save order, V2.1): move the user-turn save and checkpoint
  off the GUI thread; Gate 6G C-7: it stays on this list only until F-gt
  lands in V2.1 and must not hide a real stall),
  `test_task_chain.DriverConcurrencyTests.test_two_runners_never_duplicate_a_step_task`
  (orchestrator G6TCFLAKE 2026-10-11: one runner died on CI shard 3/4, run
  38093652961, test 26.6 s there vs 1.3 s locally; a runner whose write waits
  past the store's 5 s busy timeout raises `database is locked` out of
  `run_chain`; the test now puts each runner's traceback in its failure
  message),
  `test_bg_run_6g` (whole module; orchestrator G6BGFLAKE 2026-10-11:
  `test_t4_the_running_conversation_refuses_its_mutations_with_zero_writes`
  timed out its 10 s wait for the approval card on CI shard 4/4, run
  38109324177, test 15.3 s and module 74 s there vs 7 s locally; every test
  pauses a real worker thread, so all of them depend on timing. Its waits are now
  60 s and a timeout names its condition and the bridge state),
  `test_dfreply.LongMarkdownTests.test_a_50000_character_markdown_reply_renders_whole`
  and
  `test_dfwin.WindowPowerV2Tests.test_the_power_up_ignites_the_core_then_unfolds_the_content`
  (orchestrator 2026-10-13: render/animation timing under parallel lanes; pass alone)
  and
  `test_live_stop.RaceTests.test_11_a_simultaneous_signal_and_completion_finalize_once`
  (orchestrator LOADSENS1 2026-11-15: CI took 49.7 s on a 10 s wait under load,
  INT-TESTSTR1-AFX; code unrelated).
  `scripts/test_parallel.py` reruns every listed `module.Class.test` id itself; rule D
  for whole-module entries is applied by hand.
- Push: `main` only via the conveyor two-key gate; `ci/*` standing-authorized
  (RUNBOOK "Push"). Pace lives in `build/conveyor/pace.json` (re-read every
  pass; RUNBOOK "Konveyor"); at this refresh: `mode` full_burn, `max_lanes` 8,
  `lanes_present`/`lanes_away` 8, `reset_alert_pct` 90, `full_burn_limit_pct`
  95, `codex_max` 4, `jules_max` 0. No local full suite in integration lanes
  (LANE_RULES I1; GitHub CI runs it). Board: "JARVIS Pano"
  (https://claude.ai/artifact/LboCEVPnvVb9QapsNbD8GZ).
- Rollback/safety: `1.0.0-df463a5` active, `1.0.0-3d6400b` rollback; backups
  `%USERPROFILE%\JARVIS-backups`; `SCHEMA_VERSION` stays 10; dashboard WIP in
  stash (never stage `dev/dashboard/*`); never stage `uv.lock`.

## Next action (in order)

The order is set by the orchestrator and the conveyor, not by this file: read
the "JARVIS Pano" artifact and the pager's attention list before starting.
Which lanes are queued or running at this refresh: emin değilim (not read
from git or repo files for this refresh).
