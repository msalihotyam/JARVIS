"""N6TRAINBLAME1: a member is named with evidence or nobody is; every refusal has its own test."""

from __future__ import annotations

import unittest

from jarvis.n6_trainblame import KINDS, REASONS, NotKnown, blame

ONE = {"ALPHA1": ["jarvis/x.py", "tests/test_x.py"], "BETA1": ["jarvis/y.py", "tests/test_y.py"]}
X = ("tests.test_x.CaseTests.test_one",)


class _Text(str):
    """A str that is not exactly str."""


class NamedTests(unittest.TestCase):
    def test_neg_two_members_match_is_not_known(self) -> None:
        ids = [*X, "tests.test_y.CaseTests.test_one"]
        self.assertEqual(blame("test", ids, ONE, ()), NotKnown("two_members"))
        split = {"ALPHA1": ["jarvis/x.py"], "BETA1": ["tests/test_x.py"]}  # one module, two files
        self.assertEqual(blame("test", X, split, ()), NotKnown("two_members"))

    def test_neg_one_unmapped_id_is_not_known(self) -> None:
        ids = [*X, "tests.test_z.CaseTests.test_one"]
        self.assertEqual(blame("test", ids, ONE, ()), NotKnown("unmapped_id"))

    def test_neg_no_ids_is_not_known(self) -> None:
        for ids in ([], ()):
            self.assertEqual(blame("test", ids, ONE, ()), NotKnown("no_ids"))

    def test_neg_kind_timeout_is_not_known(self) -> None:
        self.assertEqual(blame("timeout", X, ONE, ()), NotKnown("not_a_test_red"))

    def test_neg_file_shared_by_two_members_is_not_known(self) -> None:
        for shared in ("tests/test_x.py", "jarvis/x.py"):
            members = {**ONE, "BETA1": ["jarvis/y.py", shared]}
            self.assertEqual(blame("test", X, members, ()), NotKnown("file_shared"), shared)

    def test_neg_id_red_elsewhere_without_member_is_not_known(self) -> None:
        self.assertEqual(blame("test", X, ONE, [(X, ["BETA1"])]), NotKnown("red_elsewhere"))

    def test_own_test_names_member(self) -> None:
        self.assertEqual(blame("test", X, ONE, ()), ("ALPHA1", "E1", "tests/test_x.py"))


class RefusalTests(unittest.TestCase):
    def test_neg_other_kinds_and_values_are_not_a_test_red(self) -> None:
        for kind in ("type", "check", "push", "", "TEST", None, 1, ["test"], {}, _Text("test")):
            self.assertEqual(blame(kind, X, ONE, ()), NotKnown("not_a_test_red"), repr(kind))

    def test_neg_ids_that_are_not_a_list_are_bad(self) -> None:
        for ids in (None, X[0], 5, set(X), {X[0]: 1}, iter(X)):
            self.assertEqual(blame("test", ids, ONE, ()), NotKnown("bad_ids"), repr(ids))

    def test_neg_an_item_that_is_not_an_id_is_bad(self) -> None:
        for item in (None, 5, [], _Text(X[0])):
            self.assertEqual(blame("test", [*X, item], ONE, ()), NotKnown("bad_ids"), repr(item))

    def test_neg_an_id_of_another_shape_is_bad(self) -> None:
        for item in ("", "test_x", "tests.x", "tests.test_x.", X[0] + "\n", X[0] + " ",
                     "tests/test_x.py", X[0] + ".test_two", "unittest.loader._FailedTest.test_x"):
            self.assertEqual(blame("test", [*X, item], ONE, ()), NotKnown("bad_ids"), repr(item))

    def test_neg_members_that_are_not_a_dict_are_bad(self) -> None:
        for members in (None, "ALPHA1", 5, [("ALPHA1", ["tests/test_x.py"])]):
            self.assertEqual(blame("test", X, members, ()), NotKnown("bad_members"), repr(members))

    def test_neg_a_member_name_of_another_shape_is_bad(self) -> None:
        for name in (None, 5, "", "A B", "-x", "ALPHA1\n", _Text("GAMMA1")):
            members = {**ONE, name: ["jarvis/z.py"]}
            self.assertEqual(blame("test", X, members, ()), NotKnown("bad_members"), repr(name))

    def test_neg_member_files_that_are_not_a_list_are_bad(self) -> None:
        for files in (None, "z", 5, {"jarvis/z.py"}, {"jarvis/z.py": 1}):
            members = {**ONE, "GAMMA1": files}
            self.assertEqual(blame("test", X, members, ()), NotKnown("bad_members"), repr(files))

    def test_neg_a_member_without_files_is_bad(self) -> None:
        for files in ([], ()):
            members = {**ONE, "GAMMA1": files}
            self.assertEqual(blame("test", X, members, ()), NotKnown("bad_members"))

    def test_neg_a_file_that_is_not_text_is_bad(self) -> None:
        for file in (None, 5, [], _Text("jarvis/z.py")):
            members = {**ONE, "GAMMA1": ["jarvis/z.py", file]}
            self.assertEqual(blame("test", X, members, ()), NotKnown("bad_members"), repr(file))

    def test_neg_a_file_that_is_not_a_repo_path_is_bad(self) -> None:
        for file in ("", "/jarvis/x.py", "jarvis//x.py", "jarvis/", "./jarvis/x.py",
                     "jarvis/../x.py", "jarvis\\x.py", "C:/jarvis/x.py", '"jarvis/x.py"'):
            members = {**ONE, "GAMMA1": [file]}
            self.assertEqual(blame("test", X, members, ()), NotKnown("bad_members"), repr(file))

    def test_neg_history_left_out_is_not_known(self) -> None:
        self.assertEqual(blame("test", X, ONE), NotKnown("no_history"))
        self.assertEqual(blame("test", X, ONE, None), NotKnown("no_history"))

    def test_neg_history_that_is_not_a_list_is_bad(self) -> None:
        for history in ("", 5, {}, False, iter(())):
            self.assertEqual(blame("test", X, ONE, history), NotKnown("bad_history"), repr(history))

    def test_neg_a_history_row_of_another_shape_is_bad(self) -> None:
        for row in (None, 5, "ab", {}, (), (X,), (X, ["ALPHA1"], 1)):
            self.assertEqual(blame("test", X, ONE, [row]), NotKnown("bad_history"), repr(row))

    def test_neg_history_ids_of_another_shape_are_bad(self) -> None:
        for ids in (None, X[0], ["test_x"], [5]):
            self.assertEqual(
                blame("test", X, ONE, [(ids, ["ALPHA1"])]), NotKnown("bad_history"), repr(ids))

    def test_neg_history_names_of_another_shape_are_bad(self) -> None:
        for names in (None, "ALPHA1", ["A B"], [5]):
            self.assertEqual(
                blame("test", X, ONE, [(X, names)]), NotKnown("bad_history"), repr(names))

    def test_neg_only_a_file_that_is_not_python_is_unmapped(self) -> None:
        members = {"ALPHA1": ["jarvis/face/qml/x.qml", "docs/x.md"]}
        self.assertEqual(blame("test", X, members, ()), NotKnown("unmapped_id"))

    def test_neg_a_file_of_that_stem_in_another_member_blocks(self) -> None:
        for file in ("dev/x.json", "scripts/x.py"):
            members = {**ONE, "GAMMA1": [file]}
            self.assertEqual(blame("test", X, members, ()), NotKnown("two_members"), file)

    def test_neg_red_elsewhere_by_module_or_class(self) -> None:
        for ours, theirs in ((X[0], "tests.test_x"), (X[0], "tests.test_x.CaseTests"),
                             ("tests.test_x", X[0]), ("tests.test_x.CaseTests", X[0])):
            self.assertEqual(blame("test", [ours], ONE, [([theirs], [])]),
                             NotKnown("red_elsewhere"), (ours, theirs))

    def test_neg_one_of_many_history_rows_is_enough(self) -> None:
        history = [((), []), (X, ["ALPHA1"]), (X, ["BETA1"])]
        self.assertEqual(blame("test", X, ONE, history), NotKnown("red_elsewhere"))


class EvidenceTests(unittest.TestCase):
    def test_source_of_the_same_stem_names_member(self) -> None:
        members = {**ONE, "ALPHA1": ["scripts/x.py", "jarvis/w.py"]}
        self.assertEqual(blame("test", X, members, ()), ("ALPHA1", "E2", "scripts/x.py"))

    def test_a_ci_red_can_name(self) -> None:
        self.assertEqual(blame("ci", X, ONE, ()), ("ALPHA1", "E1", "tests/test_x.py"))

    def test_the_weakest_tier_needed_is_returned(self) -> None:
        members = {"ALPHA1": ["tests/test_a.py", "jarvis/x.py", "jarvis/z.py"]}
        ids = ["tests.test_z", "tests.test_a", *X]
        self.assertEqual(blame("test", ids, members, ()), ("ALPHA1", "E2", "jarvis/x.py"))

    def test_order_and_repeats_change_nothing(self) -> None:
        members = {name: files * 2 for name, files in reversed(ONE.items())}
        self.assertEqual(blame("test", X * 3, members, ()),
                         ("ALPHA1", "E1", "tests/test_x.py"))

    def test_red_elsewhere_with_the_member_or_with_another_id_does_not_block(self) -> None:
        history = [(X, ["BETA1", "ALPHA1"]), (["tests.test_x.CaseTests.test_one_more"], []),
                   (["tests.test_x.OtherTests"], []), (["tests.test_x_more"], [])]
        self.assertEqual(blame("test", X, ONE, history), ("ALPHA1", "E1", "tests/test_x.py"))

    def test_the_lists_are_closed(self) -> None:
        self.assertEqual(KINDS, {"test", "ci"})
        self.assertEqual(len(set(REASONS)), 10)


# The 25 red trains of the map: kind, failing ids without "tests.", answer.
_GATE = "test_n6_group_drill."
_FACE = "test_face_view.QmlSmokeTest.test_reading_view_and_composer_load_without_warnings"
_SIX = ("test_voice_decode.StaticTest.test_only_the_decoder_adds_subprocess_and_names_ffmpeg",
        "test_talk_tg_in_offset.SingleWriterTests.test_no_other_offset_writer_in_jarvis",
        "test_talk_tg_in_offset.OffsetGitStatusTests.test_module_flows_leave_git_status_unchanged")
_TWICE = (_GATE + "NamedTests.test_receipt_accepted_by_the_gate",
          _GATE + "RetractionTests."
          "test_neg_receipt_held_open_after_the_retraction_does_not_pass")
TRAINS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "641": ("ci", (), NotKnown("no_ids")),
    "648": ("ci", (), NotKnown("no_ids")),
    "674": ("check", (), NotKnown("not_a_test_red")),
    "694": ("test", _SIX, NotKnown("unmapped_id")),
    "696": ("test", _SIX, NotKnown("unmapped_id")),
    "711": ("test", ("test_work_proc.ServiceHostTest.test_no_wire_or_phone_start_path",),
            NotKnown("unmapped_id")),
    "716": ("ci", (), NotKnown("no_ids")),
    # 719 had about 50 ids, all of this module; one or two per class are kept.
    "719": ("test", (_GATE + "InboxTests.test_a_disagreement_is_handled",
                     _GATE + "LockTests.test_a_left_over_lock_is_taken_over",
                     _GATE + "DoubtfulInboxTests.test_crlf_and_mixed_line_ends_pass",
                     _GATE + "FolderAndReceiptTests.test_the_newest_rehearsal_wins",
                     _GATE + "CommandLineTests.test_exit_codes", *_TWICE),
            ("N6GROUPDRILL2FIX5", "E1", "tests/test_n6_group_drill.py")),
    "724": ("test", _TWICE, NotKnown("unmapped_id")),
    "727": ("push", (), NotKnown("not_a_test_red")),
    "729": ("ci", (_FACE,), NotKnown("unmapped_id")),
    "734": ("ci", (_FACE, "test_project_instructions.IntentInstructionTests."
                   "test_d_g_structural_contract_with_a_hostile_instruction",
                   "test_v21win.WindowPowerFxTests."
                   "test_a_stalled_timeline_still_minimizes_and_still_ends_at_full_content"),
            NotKnown("unmapped_id")),
    "736": ("ci", (_FACE,), NotKnown("unmapped_id")),
    "740": ("type", (), NotKnown("not_a_test_red")),
    "743": ("timeout", (), NotKnown("not_a_test_red")),
    "744": ("test", ("test_dfwin2.WindowPowerCloseTests.test_a_close_outranks_a_pending_minimize",
                     "test_dfwin2b.TrayQuitPowerDownTests."
                     "test_tray_quit_with_nothing_on_screen_quits_at_once"),
            NotKnown("unmapped_id")),
    "756": ("timeout", (), NotKnown("not_a_test_red")),
    "758": ("timeout", (), NotKnown("not_a_test_red")),
    "775": ("test", ("test_wintray2.RingMenuTests.test_ring_menu_and_tray_use_the_same_words",
                     "test_wintray2.OrderTests.test_module_runs_after_a_qguiapplication"),
            NotKnown("unmapped_id")),
    "796": ("ci", ("test_skill_history_count.SkillHistoryCountTests."
                   "test_counts_with_an_active_skill",), NotKnown("unmapped_id")),
    "805": ("test", ("test_n6_sensors.SensorShadowAndParityTests."
                     "test_nothing_in_the_app_imports_the_sensors",), NotKnown("unmapped_id")),
    "816": ("ci", ("test_studio_xlsx.DeriveTests."
                   "test_derive_refuses_a_text_of_spaces_that_loses_its_mark",
                   "test_studio_xlsx.DeriveTests."
                   "test_derive_refuses_an_empty_text_openpyxl_would_drop"),
            ("XLSXDERIVE1RLFIX4", "E1", "tests/test_studio_xlsx.py")),
    "838": ("timeout", (), NotKnown("not_a_test_red")),
    "845": ("test", ("test_chart_fence.ChartSpecItemsTest."
                     "test_acceptance_5_fence_taught_only_in_the_formats_file",),
            NotKnown("unmapped_id")),
    "855": ("test", ("test_studio_deps.IsolationTests."
                     "test_only_brain_out_and_the_pdf_producer_use_the_docx_producer",),
            NotKnown("unmapped_id")),
}

# Their members and files, from git over the picks of each train. Shortened: the duration files
# (kept where a member would have nothing else), files with a name that other guards search for,
# and for a train without ids all but one file per member. None of those maps to a failing id.
FILES = """\
== 641
APIPAR1FIX2: scripts/api_lane_policy.py
QAUDIOSLOT1: jarvis/face/mic_qt.py
== 648
QAUDIOSLOT1FIXCI: jarvis/face/mic_qt.py
DICTREASON1-PSRB: jarvis/face/dictation.py
== 674
N6P4INBOX1: scripts/n6_shadow_run.py
N6DRILLTABLE1: dev/n6/DRILL_TABLE.md
== 694
N6P4R26: jarvis/n6_reader.py scripts/conveyor.py scripts/n6_shadow_run.py tests/test_conveyor.py
    tests/test_n6_reader.py tests/test_n6_shadow_run.py
TGLINKMD1RB: jarvis/telegram_out.py tests/test_talk_tg_out.py tests/test_telegram_out.py
TGRENDER1: jarvis/face/tg_render.py tests/test_face_shell.py tests/test_tg_render.py
BRAINMAXTURN1RB2: jarvis/face/local_service.py tests/test_fail_show.py
WARMTTL1B: scripts/test_durations.d/WARMTTL1B.json
== 696
TGRENDER1: jarvis/face/tg_render.py tests/test_face_shell.py tests/test_tg_render.py
BRAINMAXTURN1RB2: jarvis/face/local_service.py tests/test_fail_show.py
== 711
SKRUNID5: jarvis/skill_store.py tests/test_skill_learn.py tests/test_skill_store.py
AC2QUEUE1: jarvis/work_queue.py tests/test_work_queue.py
CARDLEDGER1FIX: scripts/test_durations.d/CARDLEDGER1.json
    scripts/test_durations.d/CARDLEDGER1FIX.json
== 716
N6PUSHREC1FIX2: jarvis/n6_pushjudge.py
KEYHUSH1FIX: jarvis/face/qml/Composer.qml
== 719
N6GROUPDRILL2FIX5: scripts/n6_group_drill.py tests/test_n6_group_drill.py
CISHARDOUT1: .github/workflows/tests.yml tests/test_test_parallel.py
CONVPACK2: scripts/conveyor.py tests/test_conveyor.py tests/test_conveyor_collect.py
    tests/test_conveyor_passfast.py tests/test_conveyor_softgrant.py
AC3PORT1: jarvis/face/port.py jarvis/face/wire.py tests/test_face_net_client.py
    tests/test_face_port.py tests/test_face_wire.py
== 724
KEYHUSH1FIX: jarvis/face/qml/Composer.qml jarvis/face/view.py tests/test_face_composer_qml.py
    tests/test_face_view.py tests/test_face_view_dict.py
AC3PREVIEW1FIX3: jarvis/work_preview.py tests/test_work_preview.py
CLOCK1RB: scripts/test_durations.d/CLOCK1RB.json
AC7CONTRACT1: jarvis/work_contract.py tests/test_work_contract.py
N6E8GROUP1RL2FIX5: scripts/n6_group_gate.py tests/test_n6_gate_feed.py tests/test_n6_group_gate.py
    tests/test_n6_shadow_run.py tests/test_n6_takeover.py
== 727
CLOCK1RB: scripts/test_durations.d/CLOCK1RB.json
AC7CONTRACT1: jarvis/work_contract.py
N6ACTPUSH1FIX6: jarvis/n6_act_push.py
AC7CORE1: jarvis/core.py
TOPICNEW1FIX2: jarvis/talk_topics.py
AC7PLANMODEL1: jarvis/work_plan_model.py
== 729
CLOCK1RB: scripts/test_durations.d/CLOCK1RB.json
AC7CONTRACT1: jarvis/work_contract.py tests/test_work_contract.py
N6ACTPUSH1FIX6: jarvis/n6_act_push.py tests/test_n6_act_push.py
== 734
N6ACTPUSH1FIX6: jarvis/n6_act_push.py tests/test_n6_act_push.py
AC7CORE1: jarvis/core.py tests/test_work_approval.py
TOPICNEW1FIX2: jarvis/talk_topics.py tests/test_talk_topics.py
AC7PLANMODEL1: jarvis/work_plan_model.py tests/test_work_plan_model.py
BRAINMENU1: scripts/test_durations.d/BRAINMENU1.json
AC2ACCEPT1FIX: tests/test_ac2_acceptance.py
== 736
N6ACTPUSH1FIX6: jarvis/n6_act_push.py tests/test_n6_act_push.py
AC7CORE1: jarvis/core.py tests/test_work_approval.py
TOPICNEW1FIX2: jarvis/talk_topics.py tests/test_talk_topics.py
== 740
V21WINCLOCK1: tests/test_v21win.py
FLAKEMIN1: tests/test_project_instructions.py
N6SHADOWREADY1FIX6: jarvis/n6_shadow.py
N6AMEND1: jarvis/n6_pushjudge.py
CHAINEFF1: scripts/conveyor.py
N6ACTPUSH1FIX6: jarvis/n6_act_push.py
== 743
V21WINCLOCK1: tests/test_v21win.py
FLAKEMIN1: tests/test_project_instructions.py
N6AMEND1: jarvis/n6_pushjudge.py
N6E8GROUP1RL3: scripts/n6_group_gate.py
CHAINEFF1: scripts/conveyor.py
N6ACTPUSH1FIX6: jarvis/n6_act_push.py
== 744
UIGC1RL: dev/face_pack/build.py jarvis/face/shell.py jarvis/face/ui_gc.py
    tests/test_face_localoff.py tests/test_face_pack.py tests/test_face_shell.py
    tests/test_face_ui_gc.py tests/test_face_view.py tests/test_face_view_dict.py
N6INBOXPACK1RL2: scripts/conveyor.py scripts/n6_shadow_run.py tests/test_conveyor.py
    tests/test_n6_shadow_run.py
V21WINCLOCK1: tests/test_v21win.py
== 756
N6RESTART1FIX2RB: scripts/n6_group_gate.py
N6ACTREAD1: jarvis/n6_act_reader.py
XLSXEDIT1FIX2: jarvis/xlsx_edit.py
E7VER1: jarvis/app_version.py
QUARLOCK1: scripts/orch_decisions.py
E7STATE1: tests/test_app_state_back.py
== 758
N6RESTART1FIX2RB: scripts/n6_group_gate.py
N6ACTREAD1: jarvis/n6_act_reader.py
XLSXEDIT1FIX2: jarvis/xlsx_edit.py
== 775
E3NIGHT1: jarvis/attn_events.py jarvis/attn_plan.py jarvis/attn_tiers.py tests/test_attn_events.py
    tests/test_attn_plan.py tests/test_attn_tiers.py tests/test_attn_words.py
WINCTL3: jarvis/face/qml/FaceWindow.qml jarvis/face/qml/Header.qml tests/test_face_cila2_qml.py
    tests/test_face_shell2.py tests/test_winctl1.py
E7PACK1: dev/face_pack/prune.py tests/test_face_pack_prune.py
N6INBOXPACK1RL3RBFIX2: scripts/conveyor.py scripts/n6_shadow_run.py tests/test_conveyor.py
    tests/test_n6_shadow_run.py
V21WINCLOCK1FIX4: tests/test_dfwin2.py tests/test_v21win.py
TGSTATUSWIRE1: jarvis/talk_tg_wire.py jarvis/tg_status.py tests/test_talk_tg_wire.py
== 796
PK2DIALOG1FIX: jarvis/contract_dialog.py tests/test_contract_dialog.py
CONVLAND1FIX3: scripts/conveyor.py tests/test_conveyor.py tests/test_conveyor_collect.py
    tests/test_conveyor_guard_preflight.py tests/test_conveyor_rebasegate.py
    tests/test_n6_reader_path.py
E1RUNTIME1FIX2: tests/test_face_transcript_truth.py
E7HOME2GRL: jarvis/cmd_guard.py jarvis/job_sources.py jarvis/memory_import.py jarvis/settings.py
    jarvis/work_planner.py jarvis/work_scout.py tests/test_app_home_paths.py
    tests/test_cmd_guard.py tests/test_work_planner.py tests/test_work_proc.py
    tests/test_work_scout.py
== 805
AC2WIRE1RL3: jarvis/face/local_service.py jarvis/face/service_host.py jarvis/face/voice_cmd.py
    jarvis/job_sources.py tests/test_day_tick.py tests/test_face_host_parity.py
    tests/test_face_local_service.py tests/test_face_net_server.py tests/test_face_service_host.py
    tests/test_face_shell.py tests/test_job_sources.py tests/test_voice_cmd.py
PK2APPS1: jarvis/app_store.py jarvis/app_switch.py jarvis/app_version.py tests/test_app_store.py
    tests/test_app_switch.py tests/test_app_version.py
MOTIONFW2: jarvis/face/qml/FaceWindow.qml tests/test_face_motion_fw_qml.py tests/test_winctl1.py
PK3ATT1: jarvis/office_zip.py jarvis/talk_attach.py jarvis/telegram_files.py
    tests/test_office_zip.py tests/test_talk_attach.py tests/test_telegram_files.py
PK3MOTCARD1: jarvis/face/qml/Arrive.qml jarvis/face/qml/JarvisTurn.qml
    jarvis/face/qml/NoticeBar.qml jarvis/face/qml/SalihTurn.qml
== 816
PHONETOGGLESW1: jarvis/face/local_service.py jarvis/face/port.py tests/test_face_dictavail.py
    tests/test_face_net_server.py tests/test_face_phonetoggle.py tests/test_face_port.py
    tests/test_fail_show.py
XLSXDERIVE1RLFIX4: jarvis/studio_xlsx.py tests/test_studio_xlsx.py
CIOFFICE1RL: .github/workflows/tests.yml jarvis/xlsx_verify.py scripts/test_parallel.py
    tests/test_ci_skips.py tests/test_office_real.py tests/test_test_parallel.py
    tests/test_xlsx_verify.py
== 838
E7REL1FIX: jarvis/app_release.py
READERKEY1: scripts/conveyor.py
FUJOBS1-PS: jarvis/work_queue.py
BLOCKPNG1: jarvis/face/qml/BlockMenu.qml
== 845
PLANWORDS1: jarvis/job_sources.py jarvis/work_intake.py jarvis/work_plan.py
    tests/test_first_use_plan.py tests/test_job_sources.py tests/test_work_intake.py
    tests/test_work_plan.py
XLSXFROM1RL: jarvis/studio_xlsx.py jarvis/xlsx_edit.py tests/test_studio_xlsx.py
AC2LIVEFINISH1RLFIX: jarvis/work_deliver.py jarvis/work_finish.py jarvis/work_live_finish.py
    tests/test_work_deliver.py tests/test_work_finish.py tests/test_work_live_finish.py
CMDOEM1FIX3: jarvis/cmd_run.py tests/test_cmd_run.py
== 855
PPTXWIRE1FIX: tests/test_face_port.py tests/test_studio_pptx.py
DEVWRITE1: tests/test_face_devices.py
E3QUIET1: jarvis/attn_events.py tests/test_attn_events.py tests/test_e3_service.py
"""


def _files() -> dict[str, dict[str, list[str]]]:
    trains: dict[str, dict[str, list[str]]] = {}
    train = name = ""
    for line in FILES.splitlines():
        if line.startswith("== "):
            train = line[3:]
            trains[train] = {}
            continue
        if not line.startswith(" "):
            name, _, line = line.partition(":")
            trains[train][name] = []
        trains[train][name] += line.split()
    return trains


def _ids(train: str) -> list[str]:
    return ["tests." + i for i in TRAINS[train][1]]


class RealTrainTests(unittest.TestCase):
    def test_the_25_trains_name_two_members_and_leave_23(self) -> None:
        files, history, named = _files(), [], []
        self.assertEqual(list(files), list(TRAINS))
        self.assertEqual(len(TRAINS), 25)
        for train, (kind, _, expected) in TRAINS.items():
            with self.subTest(train=train):
                got = blame(kind, _ids(train), files[train], history)
                self.assertEqual(type(got), type(expected))
                self.assertEqual(got, expected)
                if type(got) is tuple:
                    named.append(train)
            history.append((_ids(train), list(files[train])))
        self.assertEqual(named, ["719", "816"])

    def test_neg_719_with_the_later_red_of_724_is_not_known(self) -> None:
        files = _files()
        history = [(_ids("724"), list(files["724"]))]
        self.assertEqual(blame("test", _ids("719"), files["719"], history),
                         NotKnown("red_elsewhere"))


if __name__ == "__main__":
    unittest.main()
