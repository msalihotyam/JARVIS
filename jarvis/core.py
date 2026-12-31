"""Resumable, API-free JARVIS Agent Loop state machine."""

from __future__ import annotations

import copy
import difflib
import hashlib
import inspect
import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import AbstractSet, Any, Callable
from uuid import NAMESPACE_URL, uuid5

from jarvis.connectors.base import BaseConnector
from jarvis.connectors.claude_code import RETRIEVED_MEMORY_NOTICE
from jarvis.connectors.project_folder import PROJECT_FOLDER_CONNECTOR
from jarvis.contracts import (
    WorkApproval,
    project_instruction_delivery,
    PROJECT_FILE_NOTICE,
    normalize_retrieved_text,
    redact_credentials,
    redact_local_paths,
    truncate_retrieved_text,
    CANONICAL_TARGET_CAPABILITIES,
    CHAIN_ENABLED_WRITE_MODES,
    CHAIN_NO_PREDECESSOR,
    MAX_CHAIN_STEPS,
    COST_CAP_GATE,
    DIAGNOSTIC_DETAIL_MAX_CHARS,
    LOCAL_READ_CAPABILITY,
    LOCAL_READ_CONTEXT_REFERENCE_KEY,
    EXTERNAL_READ_RESULT_KEY,
    LOCAL_READ_RESULT_KEY,
    LOCAL_READ_TASK_REFERENCE_KEY,
    LOCAL_WRITE_CAPABILITY,
    LOCAL_WRITE_RESULT_KEY,
    MAX_SQLITE_INTEGER,
    MODEL_ANSWER_RESULT_KEY,
    PAID_API_GATE,
    RETRIEVAL_MAX_CHARACTERS,
    RETRIEVAL_MAX_ITEMS,
    RETRIEVAL_NEXT_STEP_CAP,
    RETRIEVAL_RATIONALE_CAP,
    RETRIEVAL_SUMMARY_CAP,
    VERIFICATION_MAX_EVIDENCE,
    VISIBILITY_MAX_LIMIT,
    ActionScope,
    AgentRun,
    AttemptState,
    AttestationError,
    Availability,
    BillingClaim,
    BillingClass,
    BillingIntegrityError,
    BillingReconciliation,
    ChainBinding,
    ChainState,
    ChainStatus,
    ChainTaskMode,
    CostEstimate,
    DataClassification,
    DecisionRecord,
    EgressAttestation,
    ErrorCode,
    ExecutionAttempt,
    ExecutionClaimOutcome,
    LedgerSnapshot,
    LocalReadContextKind,
    LocalReadSnapshot,
    LocalWriteRecord,
    LoopStage,
    MemoryLifecycle,
    MemoryOrigin,
    MemoryRecord,
    MemoryRecordActor,
    MemoryRecordCandidate,
    MemoryRecordKind,
    MemoryRecordOrigin,
    MemoryRecordScope,
    MemoryRecordScopeKind,
    MemoryRecordStatus,
    MemoryRetrievalQuery,
    MemoryStore,
    ModelAdapter,
    ModelAnswer,
    MonetaryState,
    OutboundDataPreview,
    OutcomeStatus,
    PermissionGrant,
    PermissionMode,
    PermissionRequest,
    ProgressIssueKind,
    ResultVerifier,
    RetrievedContext,
    RetrievedMemoryItem,
    RetrievedMemoryKind,
    RiskLevel,
    RunStatus,
    SessionState,
    SideEffect,
    SideEffectProfile,
    StructuredError,
    Task,
    TaskStatus,
    ToolResult,
    UsageRecord,
    VerificationRecord,
    VerificationStatus,
    WriteSource,
    canonical_path,
    canonical_usd,
    chain_state_refusal,
    chain_steps_from_declaration,
    chain_task_refusal,
    diagnostic_from_exception,
    format_usd,
    handoff_eligible,
    is_expired,
    local_read_context_refusal,
    local_read_reference_refusal,
    local_read_snapshot_refusal,
    local_write_content_refusal,
    local_write_identity_refusal,
    local_write_record_refusal,
    local_write_source_refusal,
    merge_side_effects,
    model_answer_refusal,
    utc_now,
    nano_usd,
    normalize_locator,
    require_billing_class,
    result_to_dict,
    require_monetary_state,
    retrieval_eligible,
    retrieval_tokens,
    sanitize_diagnostic_text,
    unusable_filesystem_target,
    usd_from_nano,
    validate_cost_estimate,
    validate_project_id,
    validated_measured_cost,
    validated_metered_maximum,
)
from jarvis.destinations import (
    CONNECTOR_DESTINATION_POLICY,
    DestinationGrant,
    canonical_destination,
    connector_destination_refusal,
)
from jarvis.desktop import (
    DESKTOP_READ_CAPABILITIES,
    build_desktop_request_frame,
    desktop_external_read_binding_refusal,
    desktop_resource_from_dict,
)
from jarvis.browser import (
    BROWSER_READ_CAPABILITIES,
    browser_external_read_binding_refusal,
    browser_resource_from_dict,
    build_browser_request_frame,
)
from jarvis.gmail import (
    GMAIL_READ_CAPABILITIES,
    GmailIdentityBinding,
    build_gmail_request_frame,
    gmail_external_read_binding_refusal,
    gmail_identity_binding_refusal,
    gmail_identity_refusal,
    gmail_resource_from_dict,
    is_gmail_destination,
)
from jarvis.github import (
    GITHUB_IDENTITY_BINDING,
    GITHUB_READ_CAPABILITIES,
    GITHUB_READ_OPERATION,
    ExternalReadSnapshot,
    GitHubIdentityBinding,
    GitHubRequestFrame,
    external_read_binding_refusal,
    github_identity_binding_refusal,
    github_identity_refusal,
    github_resource_from_dict,
    is_github_destination,
)
from jarvis.lifecycle import is_terminal, terminal_run_status
from jarvis.planning import build_task_plan
from jarvis.progress import (
    GATE_ISSUE_KINDS,
    NON_FAILURE_ISSUE_KINDS,
    clear_issues,
    mark_stage_completed,
    normalize_session_next_step,
    set_issue,
    set_waiting_issue,
)
from jarvis import memory_capture, memory_retrieval, project_files
from jarvis.memory_lifetime import decide_lifetime
from collections.abc import Mapping, Sequence
from jarvis.conversation import CONVERSATION_ID, ESTIMATOR, RAW_TURNS_MAX, REPLY_MAX_CHARS, TURN_MAX_CHARS, Compacted, Turn
from jarvis.conversation import digest as conversation_digest
from jarvis.memory_doctor import LEGACY_M1_KIND_MAP
from jarvis.memory_filter import classify_candidate_text
from jarvis.memory_guard import (
    REFUSE,
    Provenance,
    RecordGuard,
    SessionTaint,
    content_hash,
    decide_admission,
    dirtiest,
    instruction_likeness,
    is_operational_preference,
    taint_for_capability,
    verify_user_stated,
)
from jarvis.registry import (
    AmbiguousConnectorError,
    ConnectorNotFoundError,
    ConnectorUnavailableError,
    ToolRegistry,
)
from jarvis.settings import Settings
from jarvis import experience as skill_experience
from jarvis import intent as skill_intent
from jarvis import skill_lifecycle
from jarvis.skill_draft import (
    CHAT_CAPABILITIES,
    GLOBAL_SUPPRESSION,
    _find_params,
    _visible,
    _without_params,
    build_drafts,
    should_offer,
    step_family,
    step_signature,
    task_kind,
)
from jarvis.skill_filter import check_fields
from jarvis.skill_match import MatchKind, SkillWithState, match_skills
from jarvis.skill_run_plan import MissingInputsError, SkillPlanContext, plan_steps
from jarvis.skill_store import _text_fields
from jarvis.skill_types import (
    ID_PATTERN,
    LONG_TEXT_MAX,
    MAX_CHECKS,
    TEXT_MAX,
    RunOutcome,
    RunStep,
    RunSummary,
    Skill,
    SkillDraft,
    SkillOrigin,
    SkillRecordError,
    SkillRef,
    SkillStatus,
    fold_token,
)
from jarvis.work_controls import (
    Budget as WorkBudget,
    Usage as WorkUsage,
    budget_for,
    budget_verdict,
)
from jarvis.work_ledger import (
    EventKind,
    RunSize,
    RunState,
    StepState,
    WorkLedgerError,
    WorkRun,
    WorkStep,
    advance_run,
    step_key,
)
from jarvis.work_plan import Plan as WorkPlan, classify as classify_work_plan, known_size
from jarvis.work_plan import validate as validate_work_plan
from jarvis import clarify
from jarvis import work_planner, work_scout
from jarvis.notify import NotificationCore


#: Task preference holding the billing fingerprint that cleared cost preflight.
#: A routing hint only: the proof that a gate was satisfied is always the
#: approved grant record bound to the current attestation, never this marker.
BILLING_PREFLIGHT_KEY = "billing_preflight_fingerprint"
BILLING_REPREFLIGHT_COUNT_KEY = "billing_repreflight_attempts"
#: Bound on gate <-> execute round trips caused by changing route/attestation.
BILLING_REPREFLIGHT_LIMIT = 3

#: Monetary gate actions come from ``jarvis.contracts`` so the loop that issues
#: the request and the storage boundary that re-verifies the persisted grant
#: compare exactly the same action name (imported above).

#: Bound on the non-secret reason tag carried by a billing-integrity failure.
BILLING_REASON_MAX_CHARS = 120


# --------------------------------------------------------------------------
# H4 - exact nested return validation
# --------------------------------------------------------------------------
#
# A stage boundary that only checks the outer object type is not a boundary:
# an exact ``RetrievedMemoryItem`` carrying ``kind="decision"`` instead of the
# ``RetrievedMemoryKind`` member, or an exact ``OutboundDataPreview`` carrying
# ``data_classification="internal"``, passes an outer check and then raises
# ``AttributeError`` on ``.value`` later - during checkpoint serialization,
# fingerprint construction or approval display, all *outside* the protected
# boundary. These helpers validate the authority-bearing nested fields against
# the exact types the contract declares, and raise so the caller's stage
# boundary turns it into deterministic terminal state.
#
# Nothing here coerces. ``str()``, ``int()``, ``bool()`` and ``Enum(value)``
# would turn tampered data into plausible active state, which is the failure
# these checks exist to prevent: a malformed value is refused, never repaired.


def _clarify_proposal(
    propose: Callable[[str, dict[str, Any]], Any], kind: str, context: dict[str, Any]
) -> Any:
    """The model's PM07 proposal as plain JSON data; anything else is refused."""
    try:
        return json.loads(json.dumps(propose(kind, context)))
    except Exception as exc:  # any model failure is a refused proposal
        raise ValueError("clarify proposal is not plain data") from exc


def _exact_type(value: Any, expected: type, name: str) -> Any:
    """Exactly ``expected``; a subclass or an equal-comparing value is not it.

    ``type() is`` rather than ``isinstance``: every classification and kind
    enum here derives from ``str``, so a raw ``"internal"`` compares equal to
    ``DataClassification.INTERNAL`` and satisfies ``isinstance(x, str)`` while
    having no ``.value`` at all.
    """
    if type(value) is not expected:
        raise TypeError(f"{name} is not an exact {expected.__name__}")
    return value


def _exact_text(value: Any, name: str, *, cap: int | None = None) -> str:
    """An actual string, within an existing hard ceiling when one applies."""
    if not isinstance(value, str):
        raise TypeError(f"{name} is not a string")
    if cap is not None and len(value) > cap:
        raise TypeError(f"{name} exceeds its ceiling")
    return value


def _exact_text_tuple(value: Any, name: str) -> tuple[str, ...]:
    """An exact tuple of actual strings; a list or a str is not a tuple."""
    _exact_type(value, tuple, name)
    for item in value:
        _exact_text(item, f"{name} entry")
    return value


def _exact_count(value: Any, name: str, *, cap: int = MAX_SQLITE_INTEGER) -> int:
    """A real non-negative integer inside the persistable range.

    ``True`` is not a count and neither is ``"7"``; the same signed-64-bit
    ceiling every persisted integer already obeys applies here, so an
    oversized value can never reach task JSON.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} is not an integer")
    if not 0 <= value <= cap:
        raise TypeError(f"{name} is outside the persistable range")
    return value


def _exact_flag(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} is not a boolean")
    return value


def _validated_scope(scope: Any, name: str) -> ActionScope:
    """Exactly an ``ActionScope`` whose every typed field is exact."""
    _exact_type(scope, ActionScope, name)
    for field_name in ("action", "target", "connector", "destination"):
        _exact_text(getattr(scope, field_name), f"{name} {field_name}")
    _exact_type(
        scope.data_classification, DataClassification, f"{name} classification"
    )
    return scope


def _validated_side_effect(profile: Any, name: str) -> SideEffectProfile:
    """Exactly a ``SideEffectProfile`` with an exact effect and real booleans."""
    _exact_type(profile, SideEffectProfile, name)
    _exact_type(profile.effect, SideEffect, f"{name} effect")
    _exact_flag(profile.reversible, f"{name} reversible")
    _exact_flag(profile.always_requires_approval, f"{name} approval flag")
    return profile


def _validated_attestation(attestation: Any) -> EgressAttestation:
    """Exactly the attestation contract, every bound field included.

    This is the object whose digest authorizes an external effect, so each
    field that feeds that digest - scope, risk, effect, outbound/gate digests,
    the resource boundary and the tool-grant manifest - must be exactly what
    the contract declares before any fingerprint is computed.
    """
    _exact_type(attestation, EgressAttestation, "attestation")
    _validated_scope(attestation.scope, "attestation scope")
    _exact_type(attestation.risk_level, RiskLevel, "attestation risk level")
    _validated_side_effect(attestation.side_effect, "attestation side effect")
    for field_name in (
        "outbound_digest",
        "billing_gate",
        "cost_gate",
        "working_directory",
    ):
        _exact_text(getattr(attestation, field_name), f"attestation {field_name}")
    _exact_text_tuple(attestation.allowed_roots, "attestation allowed roots")
    _exact_text_tuple(attestation.tool_grants, "attestation tool grants")
    return attestation


def _validated_outbound_preview(preview: Any) -> OutboundDataPreview:
    """Exactly the preview contract; this is what the user reads to approve."""
    _exact_type(preview, OutboundDataPreview, "outbound preview")
    _exact_text(preview.destination, "outbound preview destination")
    _exact_type(
        preview.data_classification,
        DataClassification,
        "outbound preview classification",
    )
    _exact_text_tuple(preview.field_names, "outbound preview field names")
    _exact_count(preview.approximate_bytes, "outbound preview byte count")
    _exact_count(preview.redacted_items, "outbound preview redacted count")
    _exact_text(preview.summary, "outbound preview summary")
    return preview


def _validated_retrieved_item(item: Any) -> RetrievedMemoryItem:
    """Exactly one retrieval item, every field validated by its own type.

    The per-field character ceilings are the same hard retrieval contract
    ``build_retrieved_context`` enforces, so an oversized item is refused
    rather than persisted into the task snapshot.
    """
    _exact_type(item, RetrievedMemoryItem, "retrieved item")
    _exact_type(item.kind, RetrievedMemoryKind, "retrieved item kind")
    _exact_type(item.origin, MemoryOrigin, "retrieved item origin")
    _exact_type(
        item.classification, DataClassification, "retrieved item classification"
    )
    _exact_text(item.record_id, "retrieved item record id")
    _exact_text(item.source_task_id, "retrieved item source task id")
    _exact_text(item.created_at, "retrieved item created_at")
    _exact_text(item.summary, "retrieved item summary", cap=RETRIEVAL_SUMMARY_CAP)
    _exact_text(
        item.rationale, "retrieved item rationale", cap=RETRIEVAL_RATIONALE_CAP
    )
    if item.next_step is not None:
        _exact_text(
            item.next_step, "retrieved item next step", cap=RETRIEVAL_NEXT_STEP_CAP
        )
    _exact_count(item.relevance_score, "retrieved item relevance score")
    _exact_flag(item.truncated, "retrieved item truncated flag")
    return item


def _demote_all_retrieved_rules(retrieved: RetrievedContext) -> RetrievedContext:
    """Fail-closed fallback: strip RULE semantics from a snapshot wholesale.

    Used only where the authoritative re-proof cannot run (a storage fault at
    the loop boundary). Trust requires proof; when proof is unavailable the
    safe direction is to demote every claimed RULE to non-authoritative
    data rather than let a snapshot's self-description stand.
    """
    return replace(
        retrieved,
        items=tuple(
            (
                item
                if (
                    type(item) is not RetrievedMemoryItem
                    or item.kind is not RetrievedMemoryKind.RULE
                )
                else replace(
                    item,
                    kind=RetrievedMemoryKind.FACT,
                    origin=MemoryOrigin.INFERRED,
                )
            )
            for item in retrieved.items
        ),
    )


class _LifecycleLost(Exception):
    """Internal control flow: another writer won authoritative lifecycle.

    A guarded checkpoint that reports failure is a control-flow signal, not a
    harmless persistence miss: the local loop must stop immediately rather than
    keep advancing a stale task through later stages. ``run`` carries the
    authoritative result reloaded from storage.
    """

    def __init__(self, run: AgentRun) -> None:
        super().__init__("lifecycle authority lost to another writer")
        self.run = run


#: Effects whose outcome cannot be known once the connector raised, so the
#: attempt is marked non-replayable instead of becoming a clean, retryable
#: failure. EXTERNAL_EGRESS is the original member and its behaviour is
#: unchanged: the call may already have left the machine.
#:
#: M5 adds the two local effects for the same reason in a different medium. A
#: local write that raised may have completed its atomic replace, so treating
#: it as a clean failure would invite a retry over a file that already
#: changed. Deliberately NOT generalized to every irreversible connector:
#: irreversibility is about undo, while this set is about whether the outcome
#: is knowable at all.
_UNKNOWABLE_ON_RAISE_EFFECTS = frozenset(
    {
        SideEffect.EXTERNAL_EGRESS,
        SideEffect.LOCAL_WRITE,
        SideEffect.DESTRUCTIVE,
    }
)


#: How often the owner-local stop watcher asks storage whether a
#: cancellation has been requested, in seconds. A calibration knob, not a
#: correctness boundary: a longer interval only makes a stop less prompt,
#: never less safe, because the watcher's authority does not depend on how
#: fresh its read is - it can only ask its OWN live operation to stop.
#: Read inside the loop so a test can tighten it without touching behaviour.
_LIVE_STOP_POLL_SECONDS = 0.25

#: How long the owner waits for its watcher to finish after the connector
#: call returns. Sized above the storage busy timeout (5s) plus margin,
#: because the one thing the watcher can be blocked in is a short SELECT on a
#: busy database, which fails on its own within that bound. A watcher still
#: alive after this would be a thread leak rather than a slow poll, so tests
#: assert liveness rather than trusting the number.
_LIVE_STOP_JOIN_SECONDS = 10.0


class _LiveStopWatcher:
    """One claimed execution's advisory, owner-local stop attempt.

    S2B. Stopping live external work needs an external call, and an external
    call cannot be made atomic with the storage decision authorizing it. S2A
    proved that guarding it with a durable claim makes ACQUISITION unique
    without making the SIGNAL safe, because a second actor's permission can
    go stale between the two.

    This dissolves that instead of guarding it. The only actor that ever
    signals is the one that already won ``begin_execution`` and is holding
    the connector object mid-call, in the same process - so "may I still
    signal?" is answered by the connector's own live handle at the instant of
    signalling, under the connector's own lock, not by a storage read that
    could have gone stale. There is no second authority, because there is no
    second actor.

    What it may do: poll one bit of persisted intent, and ask THAT connector
    object to stop THAT task, at most once, ever.

    What it may never do: conclude an attempt, mark an outcome unknown, touch
    a reservation, a grant, an approval or a chain, persist anything at all
    about the stop, or retry. Its return value is ignored, and so is any
    exception it raises: a connector that says True has delivered a local
    signal, which is not evidence that provider-side work stopped, that money
    stopped, or that any effect did not happen. The execution owner's normal
    post-execute path remains the sole finalizer.
    """

    def __init__(
        self,
        memory: MemoryStore,
        session_id: str,
        task_id: str,
        connector: BaseConnector,
    ) -> None:
        self._memory = memory
        self._session_id = session_id
        self._task_id = task_id
        # THE EXACT OBJECT the owner is calling execute on. Never a registry
        # lookup, never task.selected_connector, never a fresh construction:
        # only this instance holds the live operation, and any other one
        # would be signalling somebody else's work or nothing at all.
        self._connector = connector
        self._stop = threading.Event()
        # THE signal-authority lock. It guards three things that must agree:
        # whether authority has been revoked, whether the one attempt is
        # spent, and the connector call itself. Holding it ACROSS the external
        # call is the point - it is what lets ``stop`` mean "no signal can
        # still be on its way", rather than "no signal has started yet".
        self._signal_lock = threading.Lock()
        self._revoked = False
        # One attempt per claimed execution, consumed BEFORE the call so that
        # a raising connector cannot leave a second attempt available.
        self._attempted = False
        self._thread = threading.Thread(
            target=self._watch, name="jarvis-live-stop", daemon=True
        )
        #: Contained failures, kept visible but never consulted by anything
        #: that decides an outcome.
        self.last_read_error: Exception | None = None
        self.last_stop_error: Exception | None = None

    @property
    def attempted(self) -> bool:
        """Whether the single stop attempt has been consumed."""
        return self._attempted

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """REVOKE stop authority, and return only once none can still be used.

        This is a barrier, not a request. Two things have to be true before
        the owner may touch a single piece of lifecycle state, and a timed
        join delivers neither of them:

        * a watcher parked in a slow storage read may wake up long after the
          owner has finalized, so authority is revoked UNDER the signal lock -
          its later ``_signal_once`` sees ``_revoked`` and refuses. The thread
          ending is not what makes this safe; the flag is.
        * a connector call already in flight must be FINISHED, not merely
          started, or the owner would be concluding an execution while an
          external stop is still crossing the boundary. Acquiring the lock
          waits for exactly that.

        So correctness rests on the lock, and nothing rests on the join. If a
        connector ignores its prompt-return contract badly enough, the owner
        waits here - fail-closed, and deliberately: the alternative is moving
        lifecycle forward with an uncontrolled external call still running. A
        process killed while waiting falls back to the existing crash and
        in-doubt semantics, which is a state S2A already handles honestly.
        """
        self._stop.set()
        with self._signal_lock:
            # Crossing this lock is the guarantee. Anything already inside it
            # has finished; anything arriving later finds authority gone.
            self._revoked = True
        # Cleanup only. A thread still parked in a read is now harmless, and
        # its liveness is never treated as authority - which is also why a
        # watcher that never started is stopped just as validly as one that
        # did: revocation above is the whole guarantee.
        if self._thread.ident is not None:
            self._thread.join(timeout=_LIVE_STOP_JOIN_SECONDS)

    @property
    def revoked(self) -> bool:
        """Whether stop authority has been revoked. Never re-granted."""
        return self._revoked

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def _watch(self) -> None:
        while not self._stop.wait(_LIVE_STOP_POLL_SECONDS):
            if self._cancellation_requested():
                self._signal_once()
                return

    def _cancellation_requested(self) -> bool:
        """The one bit, or ``False`` when storage could not be asked.

        A failed poll is not a cancellation and not a reason to give up:
        storage may simply be busy, and the next poll asks again. A
        permanently failing read therefore means no stop is ever attempted -
        exactly the behaviour before this watcher existed.
        """
        try:
            return self._memory.execution_cancellation_requested(
                self._session_id, self._task_id
            )
        except Exception as exc:  # noqa: BLE001 - storage boundary
            self.last_read_error = exc
            return False

    def _signal_once(self) -> None:
        with self._signal_lock:
            if self._revoked:
                # The owner has moved on. A read that started before the
                # barrier and finished after it carries no authority with it.
                return
            if self._attempted:
                return
            # Consumed FIRST. If the call raises, the attempt is still spent:
            # a connector that failed to stop may equally have half-stopped,
            # and asking again would be a second uninvited crossing of the
            # same boundary on no better evidence.
            self._attempted = True
            try:
                self._connector.cancel(self._task_id)
            except Exception as exc:  # noqa: BLE001 - connector boundary
                # Advisory, so a failure is indistinguishable from a refusal
                # and neither is authority. Kept for inspection rather than
                # discarded silently, and read by nothing that decides
                # anything.
                self.last_stop_error = exc


#: The capture origins Core runs, mapped to their ``memory_capture_runs``
#: trigger. Core sets the origin; nothing from model output does.
_CAPTURE_TRIGGERS = {
    MemoryRecordOrigin.CAPTURE_SESSION_END: "session_end",
    MemoryRecordOrigin.CAPTURE_PRECOMPACT: "precompact",
}
#: The named tool every captured record is attributed to.
_CAPTURE_TOOL = "memory_capture"
#: ``source_task_id`` prefix of typed memory records in a retrieval snapshot
#: (V2.1a M3); such items are always re-derived from the store, never trusted.
_TYPED_MEMORY_SOURCE = "memory-record:"
#: DFPAUSE: a task paused, or pausing at its next step boundary.
_PAUSE_STATUSES = frozenset({TaskStatus.PAUSE_REQUESTED, TaskStatus.PAUSED})
#: V2.2 SKCORE. Task preference holding a skill run's state; Core writes it,
#: a new task's copy is dropped (S1: it is bookkeeping, never authority).
_SKILL_RUN_KEY = "skill_run"
#: Objective of the fresh session a skill's chain runs in, followed by the
#: id of the user's task it serves; both sides are checked against each other.
_SKILL_SESSION_PREFIX = "skill-run:"
#: ``source_task_id`` prefix of the one skill reference item (S3).
_SKILL_REFERENCE_SOURCE = "skill-reference:"
#: Clarification keys a skill announcement sets and clears on the user's task.
_SKILL_QUESTION_KEYS = ("needs_clarification", "clarification_question")
#: The offer a stored draft is announced with (SKLEARN); saving needs approval.
_SKILL_OFFER_MESSAGE = "Bunu beceri olarak kaydedeyim mi?"
#: A run is learned from only when everything in it was at most this sensitive.
_SKILL_LEARN_CLASSES = (DataClassification.PUBLIC, DataClassification.INTERNAL)
#: ``_with_typed_memory``'s default: the conversation is the session's link.
_SESSION_CONVERSATION: Any = object()
#: I22: the Core line a memory-on reply gets when no record was delivered.
_MEMORY_NONE_LINE = (
    "Hafızada bu konuyla ilgili kayıt yok; hatırladığını iddia etme. / "
    "No relevant memory; do not claim remembered facts."
)
#: ``source_task_id`` of that line; it names no record.
_MEMORY_NONE_SOURCE = "memory-status:none"
_MEMORY_UNKNOWN = ""  # ``delivered`` key: retrieval failed, so "none" is unknown
#: Undelivered reply-source entries kept at most (oldest go first).
_REPLY_SOURCES_MAX = 64


def _memory_line_tokens(item: RetrievedMemoryItem) -> int:
    """I18 cost of one memory line: the token estimate of the item as it
    leaves the machine (the egress fields), plus its separator."""
    line = {
        "kind": item.kind.value,
        "summary": item.summary,
        "rationale": item.rationale,
        "next_step": item.next_step,
        "classification": item.classification.value,
    }
    return ESTIMATOR.tokens(json.dumps(line, ensure_ascii=False)) + 1


#: I18 reserve: the block header (notice and keys) every memory block carries.
_MEMORY_BLOCK_HEADER_TOKENS = ESTIMATOR.tokens(
    json.dumps({"notice": RETRIEVED_MEMORY_NOTICE, "items": []}, ensure_ascii=False)
)

#: One sample value per draft input kind for the a6 plan dry run.
_SKILL_SAMPLE_VALUES = {"url": "https://example.com/a", "email": "user@example.com", "path": "notes/a.md"}
#: V2.2 SKEXPLICIT. The fixed reasons an explicit skill use is refused with;
#: a refused use creates no session, no task and runs nothing.
SKILL_REFUSED_OFF = "Beceriler kapalı; hiçbir şey çalıştırılmadı."
SKILL_REFUSED_UNKNOWN = "Bu adla bir beceri yok; hiçbir şey çalıştırılmadı."
SKILL_REFUSED_AMBIGUOUS = "Bu ad birden fazla beceriye uyuyor; hiçbir şey çalıştırılmadı."
SKILL_REFUSED_SCOPE = "Bu beceri bu kapsamda kullanılamaz; hiçbir şey çalıştırılmadı."
SKILL_REFUSED_STALE = (
    "Bu beceri eskimiş; önce yeniden doğrulanması gerekir. Hiçbir şey çalıştırılmadı."
)
SKILL_REFUSED_UNAPPROVED = "Bu becerinin onaylı bir sürümü yok; hiçbir şey çalıştırılmadı."
SKILL_REFUSED_DISABLED = "Bu beceri kapalı; hiçbir şey çalıştırılmadı."
SKILL_REFUSED_UNPLANNABLE = "Bu beceri şu an çalıştırılamaz; hiçbir şey çalıştırılmadı."
SKILL_REFUSED_SESSION = "Bu oturumda beceri başlatılamaz; hiçbir şey çalıştırılmadı."


def _retrieved_item_characters(item: RetrievedMemoryItem) -> int:
    """The character contribution ``build_retrieved_context`` counts."""
    return len(item.summary) + len(item.rationale) + len(item.next_step or "")


@dataclass(frozen=True, slots=True)
class MemoryCaptureOutcome:
    """What one ``AgentCore.capture_memory`` call did.

    ``outcome`` is ``ok`` or the fail-closed reason; a refusal before the
    record writes (bad trigger, conversation, run store, provider, answer or
    parse) wrote no record, and ``record_ids`` lists what an ``ok`` run
    wrote. ``duplicate`` means this conversation, trigger and turn
    range was already captured and nothing ran. Counts never carry text.
    """

    run_id: str
    outcome: str
    record_ids: tuple[str, ...] = ()
    approved: int = 0
    pending: int = 0
    refused: int = 0
    dropped: int = 0
    failed: int = 0
    duplicate: bool = False
    #: One reason code per refused or dropped candidate (never text).
    reasons: tuple[str, ...] = ()

    def counts(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "pending": self.pending,
            "refused": self.refused,
            "dropped": self.dropped,
            "failed": self.failed,
            "reasons": dict(Counter(self.reasons)),
        }


#: The tool name a migrated legacy record is written under.
_MIGRATE_TOOL = "memory_migrate"

#: Spells a legacy id's digits as letters for the migrated subject key. A
#: random uuid4 holds digit runs the never-stored filter refuses as a phone,
#: card or ID number (~0.5% of ids) and that refusal is a permanent skip; a
#: digit-free key cannot trip it. Bijective, so keys stay unique per id.
_LEGACY_KEY_DIGITS = str.maketrans("0123456789", "qrtvwyzjgp")


@dataclass(frozen=True, slots=True)
class LegacyMigrationReport:
    """What one ``migrate_legacy_memory`` call did (dry-run: would do).

    ``outcome`` is ``ok`` or the fail-closed reason (``invalid_project``,
    ``store_error``, ``backup_failed``); nothing else wrote anything.
    ``skip_reasons`` pairs a legacy id with a fixed category, never text.
    """

    outcome: str
    dry_run: bool
    backup_path: str | None = None
    migrated: int = 0
    already_migrated: int = 0
    skipped: int = 0
    failed: int = 0
    record_ids: tuple[str, ...] = ()
    skip_reasons: tuple[tuple[str, str], ...] = ()

    def counts(self) -> dict[str, Any]:
        return {
            "migrated": self.migrated,
            "already_migrated": self.already_migrated,
            "skipped": self.skipped,
            "failed": self.failed,
            "reasons": dict(Counter(reason for _, reason in self.skip_reasons)),
        }


def _legacy_skip_reason(item: Any) -> str | None:
    """Why one M1 item is not migrated, or None. The never-store filter runs
    first (I5); an error in it is a refusal."""
    if item is None:
        return "corrupt"
    try:
        verdict = classify_candidate_text(item.text)
        allowed = verdict.allowed is True
    except Exception:  # noqa: BLE001 - fail-closed (I5)
        return "filtered:filter_error"
    if not allowed:
        return f"filtered:{verdict.category or 'filter_error'}"
    if item.lifecycle is not MemoryLifecycle.ACTIVE:
        return "inactive"  # superseded/retired history is not resurrected
    if item.kind.value not in LEGACY_M1_KIND_MAP:
        return "unmapped_kind"
    if item.classification is DataClassification.SECRET:
        return "secret"
    return None


def migrate_legacy_memory(
    memory: Any, project_id: str | None = None, *, dry_run: bool = False
) -> LegacyMigrationReport:
    """One-time, idempotent migration of M1 ``project_memory_items`` (Q4).

    A whole-DB backup comes first; if it fails nothing is written. Each
    item not yet in the ledger is filtered (I5), then guarded with legacy
    provenance and legacy taint (I13, I14): legacy is never clean, so every
    migrated record is PENDING and nothing is approved here. A skip is
    ledgered with its reason, a migration with its new record id, so a
    re-run is a no-op; a failed write is not ledgered and retries next run.
    The M1 rows are only read. ``dry_run`` reads only: no backup, no write.
    """
    if project_id is not None:
        try:
            validate_project_id(project_id)
        except (TypeError, ValueError):
            return LegacyMigrationReport("invalid_project", dry_run)
    try:
        candidates = memory.legacy_migration_candidates(project_id)
        active = {project.id for project in memory.list_projects() if project.active}
    except Exception:  # noqa: BLE001 - no readable store, no migration
        return LegacyMigrationReport("store_error", dry_run)
    todo = [(legacy_id, item) for legacy_id, item, ledgered in candidates if not ledgered]
    already = len(candidates) - len(todo)
    backup = None
    if todo and not dry_run:
        try:
            backup = str(memory.backup_before_migration())
        except Exception:  # noqa: BLE001 - fail-closed: no backup, no migration
            return LegacyMigrationReport("backup_failed", dry_run, already_migrated=already)
    migrated = failed = 0
    record_ids: list[str] = []
    skips: list[tuple[str, str]] = []
    for legacy_id, item in todo:
        reason = _legacy_skip_reason(item)
        if reason is None and item.project_id not in active:
            reason = "inactive_project"  # the store refuses it on every run
        if reason is None:
            kind = LEGACY_M1_KIND_MAP[item.kind.value]
            hits = instruction_likeness(item.text)
            admission = decide_admission(
                kind, Provenance.LEGACY, SessionTaint.LEGACY, hits,
                MemoryRecordScopeKind.PROJECT, item.classification,
            )
            if admission.status == REFUSE:
                reason = admission.reason
        if reason is None and dry_run:
            migrated += 1
            continue
        if reason is None:
            try:
                # The store re-decides kind and status from the guard.
                view = memory.insert_migrated_legacy_record(
                    legacy_id,
                    MemoryRecord(
                        kind=kind,
                        text=item.text,
                        subject_key=f"legacy-{item.id.translate(_LEGACY_KEY_DIGITS)}",
                        scope=MemoryRecordScope(item.project_id),
                        origin=MemoryRecordOrigin.LEGACY_M1,
                        actor=MemoryRecordActor.TOOL,
                        tool=_MIGRATE_TOOL,
                        confidence=0.5,
                        classification=item.classification,
                    ),
                    RecordGuard(
                        provenance=Provenance.LEGACY,
                        session_taint=SessionTaint.LEGACY,
                        instruction_like=hits,
                        proposed_kind=kind,
                        content_hash=content_hash(item.text),
                    ),
                )
            except ValueError as exc:
                # MemoryRecordRefused (filter, guard, tombstone) is final and
                # ledgered; any other refusal retries on the next run.
                reason = getattr(exc, "category", None)
                if reason is None:
                    failed += 1
                    continue
            except Exception:  # noqa: BLE001 - one bad write never stops the run
                failed += 1
                continue
            else:
                record_ids.append(view.record.record_id)
                migrated += 1
                continue
        if not dry_run:
            try:
                memory.record_legacy_migration_skip(legacy_id, reason)
            except Exception:  # noqa: BLE001 - not ledgered: retried next run
                failed += 1
                continue
        skips.append((legacy_id, reason))
    return LegacyMigrationReport(
        "ok", dry_run, backup, migrated, already, len(skips), failed,
        tuple(record_ids), tuple(skips),
    )


def _validated_capture_candidate(
    value: Any, known_turn_ids: frozenset[str], user_turn_ids: frozenset[str]
) -> MemoryRecordCandidate | None:
    """Re-check one parsed candidate in Core before it reaches the store.

    The parser already refused authority keys and unknown evidence; this is
    Core's own deterministic check, so a parser regression cannot widen what
    is stored. At least one evidence turn must be the user's own: a reply or
    a tool result (web, file, GitHub content) alone is not something the user
    stated, and FACT/LESSON would be auto-approved from it. ``None`` means
    refuse.
    """
    if type(value) is not MemoryRecordCandidate:
        return None
    if type(value.kind) is not MemoryRecordKind:
        return None
    if type(value.text) is not str or type(value.subject_key) is not str:
        return None
    if type(value.evidence_turn_ids) is not tuple or not value.evidence_turn_ids:
        return None
    if not all(turn_id in known_turn_ids for turn_id in value.evidence_turn_ids):
        return None
    if not any(turn_id in user_turn_ids for turn_id in value.evidence_turn_ids):
        return None
    for text in (value.text, value.subject_key):
        try:
            if not classify_candidate_text(text).allowed:
                return None
        except Exception:  # noqa: BLE001 - a filter error refuses
            return None
    return value


def _is_under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _file_input_taint(path: Any, roots: Sequence[Path]) -> SessionTaint:
    """A file input is ``local_trusted_file`` only inside a trusted root (F7).

    The path must be absolute and inside a root both lexically (``..``
    collapsed) and resolved (links and junctions followed); a UNC/network
    path, an escape, or anything unresolvable is ``import``.
    """
    def unc(value: str) -> bool:  # any mix of separators ("/\\host") is UNC too
        return value.replace("/", "\\").startswith("\\\\")

    try:
        # Refused before resolve(): resolving a UNC path would open the share.
        if type(path) is not str or unc(path) or not os.path.isabs(path):
            return SessionTaint.IMPORT
        lexical, resolved = Path(os.path.abspath(path)), Path(path).resolve()
        if unc(str(resolved)):
            return SessionTaint.IMPORT
        for root in roots:
            if _is_under(lexical, Path(os.path.abspath(root))) and _is_under(
                resolved, Path(root).resolve()
            ):
                return SessionTaint.LOCAL_TRUSTED_FILE
    except (OSError, ValueError, RuntimeError, TypeError):
        pass
    return SessionTaint.IMPORT


def _proved_file_taint(relative: Any, roots: Sequence[Path]) -> SessionTaint:
    """F7 for a file result turn: its connector-proved root-relative path,
    joined to each trusted root. Empty, missing, absolute/anchored or a bare
    name (the connector's no-root fallback) is ``import``.
    """
    if type(relative) is not str or not relative or Path(relative).anchor:
        return SessionTaint.IMPORT
    if "/" not in relative and "\\" not in relative:
        return SessionTaint.IMPORT
    if ".." in relative.replace("\\", "/").split("/"):
        return SessionTaint.IMPORT
    # The taint is never laundered through a second root: the originating
    # root is the ONE root the file exists under (else, when it exists under
    # none, the one root the path proves under), and a root where it exists
    # but escapes (a link out) refuses. Two candidates cannot say which root
    # the connector read, so they are ``import``. The read and write
    # connectors usually share a root: it counts once.
    # ponytail: the turn carries no root, so an escaping link removed after
    # the read is not seen; carry the root in the envelope to close it.
    proving: set[str] = set()
    present: set[str] = set()
    for root in roots:
        joined = os.path.join(root, relative)
        proved = _file_input_taint(joined, (root,)) is SessionTaint.LOCAL_TRUSTED_FILE
        key = os.path.normcase(os.path.realpath(root))
        if os.path.lexists(joined):
            if not proved:
                return SessionTaint.IMPORT
            present.add(key)
        if proved:
            proving.add(key)
    return SessionTaint.LOCAL_TRUSTED_FILE if len(present or proving) == 1 else SessionTaint.IMPORT


def _capture_session_taint(
    turns: Sequence[Any], trigger: MemoryRecordOrigin, roots: Sequence[Path]
) -> SessionTaint:
    """The dirtiest input the session saw (I13).

    The person's own words are ``user_typed`` and a reply is the model's
    own text; every other turn is a tool result tainted by its capability
    (unknown -> ``web``), a file one by the path its connector proved
    (never its destination, which is planner text). What a user turn attached
    is a file input (its snapshot path), what it quoted is ``import``: both
    reach the capture prompt through the turn's text. A compacted digest
    keeps its turn's refs; one stored before that (refs None) is ``import``.
    """
    taints = [SessionTaint.USER_TYPED]
    if trigger is MemoryRecordOrigin.IMPORT:
        taints.append(SessionTaint.IMPORT)
    for turn in turns:
        if getattr(turn, "refs", ()) is None:
            taints.append(SessionTaint.IMPORT)
            continue
        if turn.kind == "user":
            for ref in getattr(turn, "refs", ()):
                is_file = isinstance(ref, Mapping) and ref.get("type") == "file"
                taints.append(_file_input_taint(ref.get("path"), roots) if is_file else SessionTaint.IMPORT)
            continue
        if turn.kind == "reply":
            continue
        taint = taint_for_capability(turn.capability)
        if taint is SessionTaint.LOCAL_TRUSTED_FILE:
            # ponytail: a top-level file (bare name) reads as import, since the
            # connector's no-root fallback is a bare name too. Upgrade: the
            # envelope names its root.
            taint = _proved_file_taint(getattr(turn, "path", None), roots)
        taints.append(taint)
    return dirtiest(*taints)


def _capture_run_connection(store: Any) -> Any:
    # ponytail: MemoryStore has no capture-run API yet (jarvis/memory.py is
    # another lane's), so the ledger uses the SQLite store's write transaction.
    # Any other store has no ledger: capture fails closed before the model call.
    # Upgrade: public claim/finish methods on MemoryStore, then drop this.
    connection = getattr(store, "_connection", None)
    if not callable(connection):
        raise RuntimeError("the memory store has no capture-run ledger")
    return connection(write=True)


def _global_memory_ever_used(store: Any, conversation_id: str) -> bool:
    """Whether "all projects memory" was EVER on for the conversation.

    Other projects' memory may then sit in its turns, so capturing it into
    this project would leak scope; the same rule refuses attach. An
    unreadable toggle record counts as used.
    """
    # ponytail: same missing MemoryStore API as the ledger; reuses the
    # store's attach refusal. Upgrade: a public "ever used" read, then drop.
    check = getattr(type(store), "_attach_toggle_refusal", None)
    connection = getattr(store, "_connection", None)
    if not callable(check) or not callable(connection):
        raise RuntimeError("the memory store cannot answer the all-projects toggle")
    with connection() as reader:
        return check(reader, conversation_id) is not None


def capture_gate_open(store: Any, conversation_id: str) -> bool:
    """Core's own pre-run capture refusals as one predicate, for a trigger
    that must not start work Core would refuse: an unknown or Global
    conversation, or one that ever used "all projects memory". Any read
    error closes it. ``capture_memory`` still re-checks (Core decides)."""
    try:
        record = store.load_conversation(conversation_id)
        return (record is not None and record.project_id is not None
                and not _global_memory_ever_used(store, conversation_id))
    except Exception:  # noqa: BLE001 - an unreadable gate is closed
        return False


class CaptureCancelled(Exception):
    """A capture write or model call was refused: shutdown stopped capture."""


class CaptureStop:
    """Shutdown's stop for running captures.

    Every capture write runs inside ``write()`` and every model call is
    announced through ``calling()``; both refuse once ``stop()`` set the flag.
    ``stop`` takes the same lock, so after it returns no write starts and
    none is still in progress (unless one outlived ``timeout``), and it asks
    each announced model call to terminate its process.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stopped = False
        self._calls: dict[str, Any] = {}

    @property
    def stopped(self) -> bool:
        return self._stopped

    @contextmanager
    def write(self):
        with self._lock:
            if self._stopped:
                raise CaptureCancelled
            yield

    def calling(self, model: Any, task_id: str) -> None:
        with self._lock:
            if self._stopped:
                raise CaptureCancelled
            self._calls[task_id] = model

    def returned(self, task_id: str) -> None:
        with self._lock:
            self._calls.pop(task_id, None)

    def stop(self, timeout: float = 0.0) -> bool:
        """Set the flag; ``False`` if a write in progress outlived ``timeout``."""
        held = self._lock.acquire(timeout=max(0.0, timeout))
        try:
            self._stopped = True
            calls = list(self._calls.items())
        finally:
            if held:
                self._lock.release()
        # A cancel that lands before the adapter spawns is kept by the adapter,
        # which then never starts the CLI (claude_code / codex cancel-before-spawn).
        for task_id, model in calls:
            try:
                model.cancel(task_id)
            except Exception:  # noqa: BLE001 - advisory; shutdown proceeds
                pass
        return held


def _capture_writing(stop: CaptureStop | None):
    return nullcontext() if stop is None else stop.write()


def _session_user_turns(session_turns: tuple[Any, ...], batch: tuple[Any, ...]) -> list[Turn]:
    """The session's user turns, once each (by seq: a turn id is ``t<seq>-``);
    a raw or batch turn's own words win over its compacted digest."""
    words = {e.seq: e.digest for e in session_turns if type(e) is Compacted and e.role == "user"}
    words.update(
        {t.seq: t.message for t in (*session_turns, *batch) if type(t) is Turn and t.role == "user"}
    )
    return [Turn(id=f"t{seq}", seq=seq, role="user", kind="user", text="", message=message)
            for seq, message in words.items()]


def _claim_capture_run(store: Any, run_id: str, conversation_id: str, trigger: str,
                       through_seq: int | None = None) -> bool:
    """Insert the run row first, as the idempotency claim; ``False`` if it exists.

    ``through_seq`` (the batch's last seq) rides on the claim itself: a run
    that dies or whose finish write fails still covers its range."""
    counts = "{}" if through_seq is None else json.dumps({"through_seq": through_seq})
    with _capture_run_connection(store) as connection:
        try:
            connection.execute(
                "INSERT INTO memory_capture_runs (run_id, conversation_id, trigger, started_at, counts) "
                "VALUES (?, ?, ?, ?, ?)",
                (run_id, conversation_id, trigger, utc_now(), counts),
            )
        except sqlite3.IntegrityError:
            return False
    return True


def _validated_capture_turns(turns: Any, state: Any) -> tuple[Turn, ...] | None:
    """The caller's turns if every one provably belongs to ``state``; else ``None``.

    Fail-closed: a non-empty tuple of at most ``RAW_TURNS_MAX`` ``Turn``s
    with consecutive seqs (so the first and last id name the range, as on the
    stored path) and text within the store's own clip. A turn still raw must
    equal the stored turn exactly; a compacted one (the PreCompact batch, once
    the compaction committed) must match its checkpoint entry's seq, role,
    kind, capability and digest. Text stays untrusted data.
    """
    # ponytail: a checkpoint keeps no turn id and only a 240-char digest, so
    # a compacted turn's id hash and text past the digest are unverifiable.
    # Upgrade: the id and a full-text hash in Compacted (jarvis/conversation.py).
    if type(turns) is not tuple or not turns or len(turns) > RAW_TURNS_MAX:
        return None
    raw = {turn.seq: turn for turn in state.turns}
    compacted = {entry.seq: entry for entry in state.compacted}
    for index, turn in enumerate(turns):
        if type(turn) is not Turn or type(turn.seq) is not int or type(turn.text) is not str:
            return None
        if index and turn.seq != turns[index - 1].seq + 1:
            return None
        limit = REPLY_MAX_CHARS + 64 if turn.kind == "reply" else TURN_MAX_CHARS
        prefix = f"t{turn.seq}-"
        if len(turn.text) > limit or type(turn.id) is not str or not turn.id.startswith(prefix):
            return None
        suffix = turn.id[len(prefix):]
        if len(suffix) != 10 or not set(suffix) <= set("0123456789abcdef"):
            return None
        stored = raw.get(turn.seq)
        if stored is not None:
            if stored != turn:
                return None
            continue
        entry = compacted.get(turn.seq)
        if entry is None or (entry.role, entry.kind, entry.capability, entry.digest) != (
            turn.role, turn.kind, turn.capability, conversation_digest(turn.text)
        ):
            return None
    # A compacted turn's path is bound to nothing stored: it reads as import (F7).
    return tuple(turn if turn.seq in raw else replace(turn, path="") for turn in turns)


def _finish_capture_run(store: Any, result: MemoryCaptureOutcome,
                        through_seq: int | None = None) -> None:
    """The one finish write: outcome, counts and the durable mark together."""
    counts = result.counts()
    if through_seq is not None:
        counts["through_seq"] = through_seq
    with _capture_run_connection(store) as connection:
        connection.execute(
            "UPDATE memory_capture_runs SET finished_at = ?, outcome = ?, counts = ? "
            "WHERE run_id = ? AND finished_at IS NULL",
            (utc_now(), result.outcome, json.dumps(counts, sort_keys=True), result.run_id),
        )


#: Run outcomes Core returns before any record write: a run that ended with
#: one of these and no approved/pending record leaves its turns uncaptured.
CAPTURE_NOTHING_WRITTEN = frozenset({
    "invalid_trigger", "unknown_conversation", "no_project", "invalid_turns", "no_turns",
    "global_memory_used", "run_store_error", "provider_error", "malformed_answer", "parse_error",
})


def capture_wrote_nothing(outcome: Any) -> bool:
    """True only for an outcome Core returns before writing any record."""
    return type(outcome) is str and (outcome in CAPTURE_NOTHING_WRITTEN or outcome.startswith("skipped:"))


def _captured_through(store: Any, conversation_id: str) -> int:
    """The highest seq any run of the conversation may have captured.

    Every run counts - ok, aborted, internal_error, unfinished, unknown -
    except one finished with a nothing-written outcome and no record - and
    every turn a capture record cites. Raises when the ledger or a cited
    turn id is unreadable or a row's mark is malformed (fail closed)."""
    with store._connection() as connection:
        rows = connection.execute(
            "SELECT outcome, counts FROM memory_capture_runs WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchall()
        # A row older than the mark carries no through_seq: the turns its
        # records cite are covered whatever its range was (t<seq>-<hash>).
        cited = connection.execute(
            "SELECT source_turn_ids FROM memory_records WHERE source_conversation_id = ? "
            "AND origin IN ('capture_session_end', 'capture_precompact')",
            (conversation_id,),
        ).fetchall()
    mark = 0
    for (raw,) in cited:
        turn_ids = json.loads(raw)
        if type(turn_ids) is not list:
            raise ValueError("capture record source_turn_ids is not a list")
        for turn_id in turn_ids:
            seq = turn_id[1:].split("-", 1)[0] if type(turn_id) is str and turn_id[:1] == "t" else ""
            if not (seq.isascii() and seq.isdigit()):
                raise ValueError("capture record cites an unreadable turn id")
            mark = max(mark, int(seq))
    for outcome, raw in rows:
        counts = json.loads(raw)
        if type(counts) is not dict:
            raise ValueError("capture run counts is not an object")
        if "through_seq" not in counts:
            continue  # an idle window claim, or a row older than the mark (cited above)
        top = counts["through_seq"]
        if type(top) is not int or top < 0:
            raise ValueError("capture run through_seq is not a seq")
        written = [counts.get(key, 0) for key in ("approved", "pending")]
        if any(type(value) is not int for value in written):
            raise ValueError("capture run counts are not integers")
        if capture_wrote_nothing(outcome) and not any(written):
            continue
        mark = max(mark, top)
    return mark


#: A claimed run open this long has no live owner: every capture call is
#: bounded by its adapter timeout, far below this.
CAPTURE_RUN_STALE_SECONDS = 3600


def _release_stale_capture_runs(store: Any, now: str) -> int:
    """Startup sweep: a claimed run whose process died (still open past
    ``CAPTURE_RUN_STALE_SECONDS``) is closed as ``aborted``. Never replayed -
    its run id stays claimed - and a finished row (``unknown_outcome``
    included) is never touched. Returns how many it released."""
    # ponytail: the row has no owner pid (schema 10 stays), so age stands in
    # for "owner gone". Upgrade: an owner column in an additive table.
    before = (datetime.fromisoformat(now) - timedelta(seconds=CAPTURE_RUN_STALE_SECONDS)).isoformat()
    with _capture_run_connection(store) as connection:
        return connection.execute(
            "UPDATE memory_capture_runs SET finished_at = ?, outcome = 'aborted' "
            "WHERE finished_at IS NULL AND started_at < ?",
            (now, before),
        ).rowcount


@dataclass(frozen=True)
class ResumeRefused:
    """PM05: why an explicit resume was refused; the run stays interrupted.

    ``code`` is the first failed check, in resume order: ``not_interrupted``,
    ``policy``, ``scope_narrowed``, ``plan``, ``lease``, ``budget``,
    ``approval``."""

    code: str
    detail: str


# PM12: who may approve a plan. Only explicit Core calls carry one; a model
# has no approver identity. The D9 read-back approval ("readback") is written
# by Core alone, for small/medium runs, bound to the confirmed brief.
_PLAN_APPROVERS = frozenset({"operator"})
# A read-back approval lapses after a day at most, whatever the plan claims.
_READBACK_TTL_S = 86_400
# Event keys that bind a run to a plan or approve it; advance_project_run
# refuses them in ``extra`` on every transition.
_BINDING_KEYS = frozenset({
    "plan", "plan_hash", "brief_hash", "approval", "project_root", "jarvis_repo",
    "size", "size_reasons", "facts",
})


def _lease_fold(target: str) -> str:
    # Mirrors SQLiteMemoryStore._work_lease_fold: a subtree keeps its "/".
    return target.replace("\\", "/").upper().casefold()


def _lease_covers(outer: str, inner: str) -> bool:
    """Whether folded ``outer`` is ``inner`` or a subtree containing it."""
    return outer == inner or (outer.endswith("/") and inner.startswith(outer))


# PM26W1FIX2: how a driven project step's outcome maps onto its chain task.
# Only these end the task FAILED; the waiting/movable ones leave it resumable.
_STEP_TERMINAL_FAILED = frozenset({StepState.FAILED_AFTER_CAP, StepState.CANCELLED})
_RUN_TERMINAL_FAILED = frozenset({RunState.PAUSED, RunState.FAILED, RunState.CANCELLED})
_RUN_WAITING = frozenset({RunState.BLOCKED_BUDGET, RunState.NEEDS_INPUT})
# With the run still BUILDING: unbooted (PENDING) plus work_driver._REVISABLE (ACCEPTING, BLOCKED_BY_GATE,
# TIMEOUT), joined at use so the two cannot drift. INTERRUPTED is left out: nothing moves it back to
# PENDING, so waiting on it never ends.
_STEP_MOVABLE = frozenset({StepState.PENDING})


def _plan_targets(plan: WorkPlan) -> tuple[str, ...]:
    """Every target the plan names, deduplicated as the PM10 validator does."""
    return tuple(dict.fromkeys(
        [*plan.targets, *(target for item in plan.slices for target in item.targets)]
    ))


def _lease_targets(targets: tuple[str, ...]) -> tuple[str, ...]:
    """The minimal lease set: a target inside another target's subtree (or a
    fold-duplicate) is already covered, and claiming it would overlap."""
    folded = [_lease_fold(target) for target in targets]
    kept: list[str] = []
    seen: set[str] = set()
    for target, key in zip(targets, folded):
        # "src" and "src/" overlap in the store; keep only the subtree form.
        if key.rstrip("/") in seen or (not key.endswith("/") and key + "/" in folded):
            continue
        if any(other != key and _lease_covers(other, key) for other in folded):
            continue
        seen.add(key.rstrip("/"))
        kept.append(target)
    return tuple(kept)


class AgentCore:
    def __init__(
        self,
        registry: ToolRegistry,
        memory: MemoryStore,
        settings: Settings | None = None,
        verifier: ResultVerifier | None = None,
        *,
        destination_policy: AbstractSet[DestinationGrant] | None = None,
        github_identity: GitHubIdentityBinding | None = None,
        gmail_identity: GmailIdentityBinding | None = None,
        skill_store: Any | None = None,
    ) -> None:
        self.registry = registry
        # V2.2 SKCORE: the skill store (``SkillStore``), composition state read
        # only while ``settings.skills_enabled``. A skill only proposes steps.
        self.skill_store = skill_store
        self.memory = memory
        self.settings = settings or Settings()
        self.verifier = verifier
        # I22: what typed_memory_for delivered per memory-call task id, until
        # record_reply_sources writes it against the reply turn.
        self._reply_sources: dict[str, tuple[str, tuple[tuple[str, MemoryRecordKind, int], ...]]] = {}
        self._reply_sources_lock = threading.Lock()
        # FREEZE: an optional LIVE execution gate a composer may install (the
        # desktop app reads the persisted switch through it). It is consulted
        # together with the settings snapshot, so it can only narrow what the
        # snapshot allows, and it is re-read at every stage boundary - which is
        # what lets a freeze stop running work at its next safe point.
        self.execution_gate: Callable[[], bool] = lambda: True
        # PM26B: (run_id, step) -> build_ports deps plus resume inputs
        # (boot_id, now, lease, granted_targets, usage, ...); None fails closed.
        self.project_drive = None
        # The closed (connector, capability, destination) authorization table
        # this build runs under. It is COMPOSITION state, fixed here and never
        # touched again: no connector, task, chain declaration or model answer
        # can add a row, and the frozen copy means a caller that keeps a
        # mutable reference cannot widen it after construction either. The
        # default is the shipped Core policy.
        self.destination_policy: frozenset[DestinationGrant] = frozenset(
            CONNECTOR_DESTINATION_POLICY
            if destination_policy is None
            else destination_policy
        )
        # THE expected GitHub identity, and Core's own. Composition state on
        # exactly the same footing as ``destination_policy``: fixed here,
        # validated here, and never reachable by a connector, a manifest, a
        # ``can_handle``, a task, a model answer or anything a request
        # carries. A connector may later report which account a local CLI
        # session belongs to; Core compares that report against THIS and
        # never against something the reporter also chose.
        #
        # The shipped default is ``None`` - this build establishes no account,
        # and inventing a plausible login here would be Core asserting an
        # identity nobody established. ``None`` is a REFUSAL, not a waiver:
        # see ``_github_identity_refusal``.
        if github_identity is None:
            github_identity = GITHUB_IDENTITY_BINDING
        if github_identity is not None:
            reason = github_identity_binding_refusal(github_identity)
            if reason is not None:
                raise ValueError(
                    f"AgentCore was composed with an unusable GitHub "
                    f"identity binding: {reason}."
                )
        self.github_identity: GitHubIdentityBinding | None = github_identity
        # Gmail minimum: THE expected mailbox identity, on exactly the same
        # footing. ``None`` is a refusal, not a waiver - see
        # ``_gmail_identity_refusal``.
        if gmail_identity is not None:
            reason = gmail_identity_binding_refusal(gmail_identity)
            if reason is not None:
                raise ValueError(
                    f"AgentCore was composed with an unusable Gmail "
                    f"identity binding: {reason}."
                )
        self.gmail_identity: GmailIdentityBinding | None = gmail_identity
        # PM07: conversation id -> the project-looking text awaiting "evet".
        self._clarify_pending: dict[str, str] = {}
        self._clarify_lock = threading.Lock()

    # PM05: the project-run lifecycle. Every transition goes through the PM01
    # ledger types and is recorded as an append-only work_event whose payload
    # names the boot that made it; the first event also binds the plan. No
    # worker is started here, and nothing resumes on its own.

    def _project_run_payloads(self, run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """The (latest plan-bearing, latest owned) event payloads: the plan
        binding and the owner. A clarify-born run binds its plan on a later
        event (PM11), and a replan rebinds it; the PM12 gate approves exactly
        this latest binding. Notification events carry no boot_id, so they
        never own a run."""
        events = [json.loads(event.payload_json) for event in self.memory.work_events(run_id)]
        if not events:
            return {}, {}
        first = next((payload for payload in reversed(events) if "plan" in payload), events[0])
        for payload in reversed(events):
            if "boot_id" in payload:
                return first, payload
        return first, events[-1]

    def create_project_run(
        self,
        run_id: str,
        plan: WorkPlan,
        *,
        project_root: str,
        jarvis_repo: bool,
        size: RunSize,
        boot_id: str,
        at: datetime,
        brief_hash: str | None = None,
    ) -> WorkRun:
        """Record a new run in ``planning`` bound to a plan the PM10 validator
        accepts; resume revalidates against exactly this binding. ``brief_hash``
        (64 lowercase hex) binds the brief too: approve, resume and finish check it."""
        if brief_hash is not None and (
            type(brief_hash) is not str or re.fullmatch(r"[0-9a-f]{64}", brief_hash) is None
        ):
            raise WorkLedgerError("brief_hash must be 64 lowercase hex characters")
        # the size bound to the plan below; anything but a RunSize counts as small
        refusals = validate_work_plan(
            plan, project_root, jarvis_repo=jarvis_repo, size=known_size(getattr(size, "value", None)))
        if refusals:
            raise WorkLedgerError(
                "plan refused: " + ", ".join(refusal.code for refusal in refusals)
            )
        if self.memory.latest_work_run(run_id) is not None:
            raise WorkLedgerError("project run already exists")
        run = WorkRun(run_id=run_id, state=RunState.PLANNING, created_at=at, updated_at=at, size=size)
        self.memory.append_work_run(run, event_kind=EventKind.RUN_STATE, event_payload={
            "to": run.state.value, "boot_id": boot_id, "plan": plan.to_dict(),
            "plan_hash": plan.plan_hash, "project_root": project_root,
            "jarvis_repo": jarvis_repo, "size": size.value,
            **({} if brief_hash is None else {"brief_hash": brief_hash}),
        }, prior=None)
        return run

    def advance_project_run(
        self,
        run_id: str,
        to: RunState,
        *,
        boot_id: str,
        at: datetime,
        extra: dict[str, Any] | None = None,
    ) -> WorkRun:
        """One legal ledger transition plus its event; illegal ones raise.
        Building needs a valid PM12 approval of the bound plan."""
        run = self.memory.latest_work_run(run_id)
        if run is None:
            raise WorkLedgerError("unknown project run")
        # PM12FIX: only the planner and approve_project_plan write a binding;
        # exact str keys, so no str subclass can serialise as one.
        if any(type(key) is not str or key in _BINDING_KEYS for key in extra or {}):
            raise WorkLedgerError(
                "a plan binding or approval is recorded only by the planner or approve_project_plan")
        payload = {**(extra or {}), "from": run.state.value, "to": to.value, "boot_id": boot_id}
        if to is RunState.BUILDING:
            reason = self._approval_gate(run, at, pending=payload)
            if reason is not None:
                raise WorkLedgerError(f"approval refused: {reason}")
        moved = advance_run(run, to, at=at)
        kind = EventKind.INTERRUPTED if to is RunState.INTERRUPTED else EventKind.RUN_STATE
        self.memory.append_work_run(moved, event_kind=kind, event_payload=payload, prior=run)
        return moved

    def _approval_refusal(
        self, run: WorkRun, record: Any, bound: dict[str, Any] | None, now: datetime
    ) -> str | None:
        """Why ``record`` does not let ``run`` build its ``bound`` plan now,
        or None. The hash is recomputed from the plan, never trusted."""
        if bound is None:
            return "no plan"
        try:
            plan = WorkPlan.from_dict(bound["plan"])
        except (KeyError, TypeError, ValueError):
            return "no readable plan"
        if plan.plan_hash != bound.get("plan_hash"):
            return "the plan does not match its bound hash"
        if not isinstance(record, dict):
            return "no approval"
        if record.get("run_id") != run.run_id or record.get("plan_hash") != plan.plan_hash:
            return "the approval is for another run or plan"
        approver, brief = record.get("approver"), bound.get("brief_hash")
        same_brief = type(brief) is str and brief != "" and record.get("brief_hash") == brief
        if approver == "readback":
            if run.size not in (RunSize.SMALL, RunSize.MEDIUM) or not same_brief:
                return "the read-back does not bind this plan"
        elif type(approver) is not str or approver not in _PLAN_APPROVERS:
            return "approver not allowed"
        # A create_project_run call without a brief_hash binds no brief; then the record has none either.
        elif ("brief_hash" in bound or "brief_hash" in record) and not same_brief:
            return "the approval does not bind this brief"
        try:
            approval = WorkApproval(
                plan.plan_hash, plan.grant_envelope(), approver,
                record.get("approved_at"), record.get("expires_at"),
            )
        except ValueError:
            return "malformed approval"
        if not approval.valid_at(int(now.timestamp())):
            return "the approval is expired or not yet valid"
        return None

    def _approval_gate(
        self, run: WorkRun, now: datetime, pending: dict[str, Any] | None = None
    ) -> str | None:
        """PM12: the latest approval checked against the latest bound plan,
        counting the ``pending`` event payload as already recorded."""
        events = [json.loads(event.payload_json) for event in self.memory.work_events(run.run_id)]
        if pending is not None:
            events.append(pending)
        bound = next((payload for payload in reversed(events) if "plan" in payload), None)
        record = next((payload["approval"] for payload in reversed(events) if "approval" in payload), None)
        return self._approval_refusal(run, record, bound, now)

    def project_approval_refusal(self, run_id: str, *, at: datetime) -> str | None:
        """Read-only: why the recorded approval does not cover the run's bound
        plan and brief at ``at``, or None. It judges the approval, not the run
        state. Bad input is a reason too; only a storage failure raises."""
        if type(run_id) is not str:
            return "unknown project run"
        if not isinstance(at, datetime) or at.utcoffset() is None:
            return "the check time is not an aware datetime"
        try:
            run = self.memory.latest_work_run(run_id)
            return "unknown project run" if run is None else self._approval_gate(run, at)
        except ValueError:
            return "the run record is unreadable"

    def approve_project_plan(
        self,
        run_id: str,
        plan_hash: str,
        *,
        approver: str,
        boot_id: str,
        at: datetime,
        expires_at: datetime,
    ) -> WorkRun:
        """PM12: the explicit approval of a large run's plan (the PM29 card
        calls this). ``plan_hash`` is the plan the approver saw; a mismatch,
        an unknown approver or a lapsed time raises and the run stays
        awaiting approval. The record also takes the bound plan's brief. On
        success the run moves to building."""
        run = self.memory.latest_work_run(run_id)
        if run is None or run.state is not RunState.AWAITING_APPROVAL:
            raise WorkLedgerError("only a run awaiting approval can be approved")
        if approver not in _PLAN_APPROVERS:
            raise WorkLedgerError("approver not allowed")
        record = {
            "run_id": run_id, "plan_hash": plan_hash, "approver": approver,
            "approved_at": int(at.timestamp()), "expires_at": int(expires_at.timestamp()),
        }
        events = [json.loads(event.payload_json) for event in self.memory.work_events(run_id)]
        bound = next((payload for payload in reversed(events) if "plan" in payload), None)
        if bound is not None and "brief_hash" in bound:
            record["brief_hash"] = bound["brief_hash"]
        reason = self._approval_refusal(run, record, bound, at)
        if reason is not None:
            raise WorkLedgerError(f"approval refused: {reason}")
        moved = advance_run(run, RunState.BUILDING, at=at)
        self.memory.append_work_run(moved, event_kind=EventKind.RUN_STATE, event_payload={
            "approval": record, "from": run.state.value, "to": moved.state.value,
            "boot_id": boot_id,
        }, prior=run)
        return moved

    def reject_project_plan(
        self, run_id: str, *, approver: str, boot_id: str, at: datetime, reason: str = ""
    ) -> WorkRun:
        """PM12: the explicit rejection of a plan; the run ends cancelled."""
        run = self.memory.latest_work_run(run_id)
        if run is None or run.state is not RunState.AWAITING_APPROVAL:
            raise WorkLedgerError("only a run awaiting approval can be rejected")
        if approver not in _PLAN_APPROVERS:
            raise WorkLedgerError("approver not allowed")
        return self.advance_project_run(
            run_id, RunState.CANCELLED, boot_id=boot_id, at=at,
            extra={"rejected": True, "approver": approver, "reason": reason},
        )

    def _release_project_leases(
        self, targets: tuple[str, ...], run_id: str, boot_id: str, now: datetime
    ) -> None:
        for target in targets:
            try:
                self.memory.release_work_lease(target, run_id, boot_id, now=now)
            except WorkLedgerError:
                pass  # expired or never claimed: no live lease to end

    def recover_project_runs(self, boot_id: str, *, now: datetime) -> list[str]:
        """Boot sweep: every non-terminal run last touched by another boot is
        marked interrupted and that boot's leases are released. It never
        resumes anything - resume is ``resume_project_run`` only. Returns the
        interrupted run ids."""
        interrupted: list[str] = []
        for run in self.memory.work_runs_open():
            if run.state is RunState.INTERRUPTED:
                continue
            run_id = run.run_id
            first, latest = self._project_run_payloads(run_id)
            old_boot = latest.get("boot_id")
            if old_boot == boot_id:
                continue
            try:
                moved = self.advance_project_run(
                    run_id, RunState.INTERRUPTED, boot_id=boot_id,
                    at=max(now, run.updated_at), extra={"old_boot_id": old_boot},
                )
            except ValueError:
                continue  # one unreadable run must not stop the sweep for the others
            interrupted.append(run_id)
            # PM27EMIT: one per run per boot; best effort like every _clarify_notify
            self._clarify_notify(moved, "interrupted", f"boot:{boot_id}")
            if not isinstance(old_boot, str) or not old_boot:
                continue
            try:
                targets = _plan_targets(WorkPlan.from_dict(first["plan"]))
            except (KeyError, TypeError, ValueError):
                continue  # no readable plan: its leases expire on their own
            self._release_project_leases(_lease_targets(targets), run_id, old_boot, now)
        return interrupted

    def resume_project_run(
        self,
        run_id: str,
        *,
        boot_id: str,
        now: datetime,
        granted_targets: AbstractSet[str],
        lease: timedelta,
        usage: WorkUsage,
        quota_available: bool = True,
        large_budget: WorkBudget | None = None,
        claimed: list[str] | None = None,
    ) -> WorkRun | ResumeRefused:
        """Explicit resume of an interrupted run. Revalidates in a fixed order
        before any work - policy and granted scope, the plan through the PM10
        validator, every target lease re-claimed, the D3 budget - and refuses
        on the first failure, leaving the run interrupted with no lease held.
        On success the run returns to its saved phase; no worker is started.
        A caller-given ``claimed`` list receives every target this call claimed."""
        run = self.memory.latest_work_run(run_id)
        if run is None or run.state is not RunState.INTERRUPTED or run.resume_state is None:
            return ResumeRefused("not_interrupted", "only an interrupted run can resume")
        if not self.execution_gate():
            return ResumeRefused("policy", "execution is frozen")
        first, _ = self._project_run_payloads(run_id)
        try:
            plan = WorkPlan.from_dict(first["plan"])
        except (KeyError, TypeError, ValueError):
            return ResumeRefused("plan", "the run has no readable plan binding")
        targets = _plan_targets(plan)
        granted = [_lease_fold(target) for target in granted_targets]
        missing = [
            target for target in targets
            if not any(_lease_covers(grant, _lease_fold(target)) for grant in granted)
        ]
        if missing:
            return ResumeRefused("scope_narrowed", "no longer granted: " + ", ".join(missing))
        if plan.plan_hash != first.get("plan_hash"):
            return ResumeRefused("plan", "the plan no longer matches its bound hash")
        # the size bound with the plan; where the planner's facts are bound too, they must give the same
        size = known_size(first.get("size"))
        if "facts" in first and classify_work_plan(first["facts"], plan)[0] != size:
            return ResumeRefused("plan", "the bound size is not the plan's own")
        refusals = validate_work_plan(
            plan, first.get("project_root"), jarvis_repo=first.get("jarvis_repo") is True, size=size
        )
        if refusals:
            return ResumeRefused("plan", ", ".join(refusal.code for refusal in refusals))
        claimed = [] if claimed is None else claimed
        try:
            for target in _lease_targets(targets):
                self.memory.claim_work_lease(target, run_id, boot_id, now=now, lease=lease)
                claimed.append(target)
        except ValueError as exc:
            self._release_project_leases(tuple(claimed), run_id, boot_id, now)
            return ResumeRefused("lease", str(exc))
        try:
            caps = plan.budgets
            d3 = budget_for(
                getattr(run.size, "value", ""), model_calls=caps.model_calls,
                large=large_budget,
            )
            # The approved plan's own caps can only tighten the D3 envelope.
            budget = WorkBudget(
                min(d3.sessions, caps.worker_sessions),
                min(d3.wall_seconds, caps.wall_clock_seconds), d3.model_calls,
            )
            verdict = budget_verdict(
                budget, usage, started_at=run.created_at.timestamp(),
                now=now.timestamp(), quota_available=quota_available,
            )
        except ValueError as exc:
            verdict = f"invalid budget: {exc}"
        if verdict != "continue":
            self._release_project_leases(tuple(claimed), run_id, boot_id, now)
            return ResumeRefused("budget", verdict)
        if run.resume_state is RunState.BUILDING:
            reason = self._approval_gate(run, now)
            if reason is not None:
                self._release_project_leases(tuple(claimed), run_id, boot_id, now)
                return ResumeRefused("approval", reason)
        try:
            return self.advance_project_run(
                run_id, run.resume_state, boot_id=boot_id, at=now, extra={"resumed": True},
            )
        except ValueError:
            self._release_project_leases(tuple(claimed), run_id, boot_id, now)
            raise

    def create_project_slice_tasks(self, session_id: str, run_id: str, *, at: datetime) -> list[Task]:
        """PM26B: one chain Task per plan slice, each with a PENDING ledger
        step; a slice advances only through resume()."""
        first, _ = self._project_run_payloads(run_id)
        plan = WorkPlan.from_dict(first["plan"])
        tasks = []
        for ordinal, piece in enumerate(plan.slices, start=1):
            slug = piece.slice_id.lower()
            self.memory.append_work_step(WorkStep(
                run_id, step_key(run_id, ordinal, slug), ordinal, slug, StepState.PENDING, at,
            ))
            task = Task(
                objective=piece.goal, capability="project_slice",
                scope=ActionScope(action="project_slice", target=run_id),
                preferences={"project_run": run_id, "project_step": ordinal},
            )
            self.memory.save_task(session_id, task)
            tasks.append(task)
        return tasks

    def drive_project_step(self, session: SessionState, task: Task) -> AgentRun:
        """PM26B: advance one project slice as a chain step. resume_project_run
        revalidates policy, scope, plan hash, PM10, leases and the D3 budget
        before every step; a refusal returns before any port exists, so no
        worker starts and nothing applies. drive runs exactly once per call
        and apply/undo are the work_ports ones; a completed task is reported
        by _terminal_run and never driven again."""
        from jarvis import work_driver, work_ports

        run_id = task.preferences["project_run"]
        ordinal = task.preferences.get("project_step")
        if self.project_drive is None:
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, "refused: project drive is not configured", session,
            )
        run = self.memory.latest_work_run(run_id)
        steps = {item.key: item for item in self.memory.work_steps(run_id)}
        step = next((item for item in steps.values() if item.ordinal == ordinal), None)
        # An INTERRUPTED run saved in another phase (AWAITING_APPROVAL) must never be forced to BUILDING.
        if run is None or step is None or run.state not in (RunState.BUILDING, RunState.INTERRUPTED) or (
            run.state is not RunState.BUILDING and run.resume_state is not RunState.BUILDING
        ):
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, f"refused: not_resumable ({run_id})", session,
            )
        provided = self.project_drive(run_id, step)
        # A wiring mistake is a typed refusal before any state change, never a TypeError/KeyError mid-resume.
        granted = provided.get("granted_targets") if isinstance(provided, Mapping) else None
        if not (
            isinstance(provided, Mapping)
            and isinstance(provided.get("boot_id"), str) and provided["boot_id"].strip()
            and isinstance(provided.get("now"), datetime) and isinstance(provided.get("lease"), timedelta)
            and isinstance(granted, (list, tuple, set, frozenset))
            and all(isinstance(item, str) and item for item in granted)
            and isinstance(provided.get("usage"), WorkUsage)
            and isinstance(provided.get("large_budget"), (WorkBudget, type(None)))
        ):
            return self._input_failure(
                task, ErrorCode.INVALID_TASK,
                "refused: drive_deps (boot_id, now, lease, granted_targets and usage are required)", session,
            )
        deps = dict(provided)
        boot_id, now, lease = deps.pop("boot_id"), deps.pop("now"), deps.pop("lease")
        boot = {name: deps.pop(name) for name in ("boot_scan", "boot_record", "boot_resume") if name in deps}
        # The two optional ports of one more round (work_driver); a value that is not callable stays and is refused below.
        boot.update({name: deps.pop(name) for name in ("root_cause", "gate_findings") if callable(deps.get(name))})
        resume_args = {
            name: deps.pop(name)
            for name in ("granted_targets", "usage", "quota_available", "large_budget") if name in deps
        }
        # A slice with no target has nothing to lease: refuse it before any run or lease state changes.
        first, _ = self._project_run_payloads(run_id)
        try:
            plan = WorkPlan.from_dict(first["plan"])
        except (KeyError, TypeError, ValueError):
            plan = None  # resume_project_run refuses an unreadable plan below
        slices = None if plan is None else plan.slices
        if slices is not None and step.ordinal > len(slices):
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, f"refused: no_slice ({step.key})", session,
            )
        # A crash mid create_project_slice_tasks can store fewer steps than slices: never take them as the whole plan.
        if slices is not None and set(steps) != {
            step_key(run_id, index, piece.slice_id.lower()) for index, piece in enumerate(slices, start=1)
        }:
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, f"refused: steps_incomplete ({len(steps)} of {len(slices)})", session,
            )
        piece_targets = None if slices is None else slices[step.ordinal - 1].targets
        if piece_targets is not None and not piece_targets:
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, f"refused: no_targets ({step.key})", session,
            )
        # A missing or unknown provider key is a typed refusal here, not a TypeError after the run moved.
        try:
            inspect.signature(work_ports.build_ports).bind(
                store=self.memory, run_id=run_id, boot_id=boot_id, lease=lease, lease_target=(),
                targets={}, jarvis_repo=False, plan_hash=None, **deps,
            )
        except TypeError as exc:
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, f"refused: drive_deps ({exc})", session,
            )
        if run.state is RunState.BUILDING:
            self.advance_project_run(run_id, RunState.INTERRUPTED, boot_id=boot_id, at=now)
        # The revalidation claims are proof only; the step's port claims its own lease. Released in
        # finally so no exception inside or after resume strands them (a double release is a no-op);
        # only what this call claimed, never a live lease of the same run and boot it did not take.
        claimed: list[str] = []
        try:
            resumed = self.resume_project_run(
                run_id, boot_id=boot_id, now=now, lease=lease, claimed=claimed, **resume_args,
            )
        finally:
            self._release_project_leases(tuple(claimed), run_id, boot_id, now)
        if isinstance(resumed, ResumeRefused):
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, f"refused: {resumed.code}: {resumed.detail}", session,
            )
        if plan is None:  # unreachable: resume refuses an unreadable plan
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, f"refused: plan unreadable ({run_id})", session,
            )
        if resumed.state is not RunState.BUILDING:
            resumed = self.advance_project_run(run_id, RunState.BUILDING, boot_id=boot_id, at=now)
        piece = plan.slices[step.ordinal - 1]
        ports = work_ports.build_ports(
            store=self.memory, run_id=run_id, boot_id=boot_id, lease=lease,
            # Every permitted target of this slice, all leased or none; the step sees only its own slice.
            lease_target=tuple(_lease_targets(piece.targets)),
            targets={target: "subtree" if target.endswith("/") else "file" for target in piece.targets},
            jarvis_repo=first.get("jarvis_repo") is True, plan_hash=first.get("plan_hash"),
            **deps,
        )
        for name, port in boot.items():
            setattr(ports, name, port)
        # Every slice is passed so drive sees failed ones (pause) and later ones (no early ACCEPTING);
        # only= drives this step alone and keeps the run BUILDING while another slice can move.
        moved, driven = work_driver.drive(
            resumed, sorted(steps.values(), key=lambda item: item.ordinal), ports, only=step.key,
        )
        after = next(item for item in driven if item.key == step.key)
        if after != step:
            self.memory.append_work_step(after)
        if moved != resumed:
            self.memory.append_work_run(moved, prior=resumed)
        if after.state is StepState.ACCEPTED:
            task = replace(task, status=TaskStatus.COMPLETED, result_snapshot=None)
            # shortcut: direct save_task write; route through the loop's guarded writer when slices join the chain loop.
            self.memory.save_task(session.id, task)
            return AgentRun(RunStatus.COMPLETED, session, task)
        outcome = f"step {step.key} ended {after.state.value} (run {moved.state.value})"
        terminal = (after.state in _STEP_TERMINAL_FAILED or moved.state in _RUN_TERMINAL_FAILED)
        if not terminal and (
            moved.state in _RUN_WAITING or after.state is StepState.NEEDS_INPUT
            or (moved.state is RunState.BUILDING and after.state in _STEP_MOVABLE | work_driver._REVISABLE)
        ):
            # Budget, input and a step that did not finish stay resumable: nothing is saved FAILED.
            return self._input_failure(task, ErrorCode.INVALID_TASK, f"waiting: {outcome}", session)
        # Terminal outcomes and anything unmapped fail closed.
        failed = self._input_failure(task, ErrorCode.VERIFICATION_FAILED, outcome, session)
        task = replace(task, status=TaskStatus.FAILED, result_snapshot=self._result_to_dict(failed.result))
        self.memory.save_task(session.id, task)
        return AgentRun(RunStatus.FAILED, session, task, result=failed.result, error=failed.error)

    # PM07: the clarify dialog in chat. A project-looking turn earns only a
    # confirm question; an explicit "evet" creates the run in clarifying. The
    # model only proposes questions and slot values, which jarvis.clarify
    # parses as data; the exit check and the later-turn read-back confirm are
    # deterministic. Nothing here plans, starts a worker or writes a file.

    def clarify_turn(
        self,
        conversation_id: str,
        text: str,
        *,
        turn: int,
        boot_id: str,
        at: datetime,
        propose: Callable[[str, dict[str, Any]], Any],
        plan_model: Callable[[dict[str, Any]], Any] | None = None,
        scout: Callable[[str], str | None] | None = None,
    ) -> str | None:
        """One chat turn of the clarify dialog; None means ordinary chat.

        ``turn`` is the conversation's increasing turn number. ``propose(kind,
        context)`` is the model: "questions" returns [{slot, text}], "answers"
        and "correction" return {slot: value}. A proposal that fails
        validation is refused and leaves the brief unchanged; a refused
        correction re-issues the read-back on this turn. ``plan_model(context)``
        is the separate planner adapter (PM11): when given, a confirmed
        read-back is planned on the same turn; without it the run waits in
        planning. ``scout(root)`` (PM13, e.g. work_scout.run_scout bound to a
        runner) explores an existing target once before that call."""
        with self._clarify_lock:
            active = self._clarify_active(conversation_id, boot_id)
            if active is None:
                pending = self._clarify_pending.pop(conversation_id, None)
                if pending is not None:
                    answer = clarify.parse_yes_no(text)
                    if answer == "yes":
                        return self._clarify_start(
                            conversation_id, pending, turn=turn, boot_id=boot_id, at=at,
                            propose=propose,
                        )
                    if answer == "no" or clarify.parse_cancel(text):
                        return "Peki, projeyi başlatmıyorum."
                if not clarify.looks_like_project(text):
                    return None
                self._clarify_pending[conversation_id] = text
                return clarify.CONFIRM_PROMPT
            run, state = active
            if clarify.parse_cancel(text):
                self.advance_project_run(
                    run.run_id, RunState.CANCELLED, boot_id=boot_id,
                    at=max(at, run.updated_at), extra={
                        "conversation_id": conversation_id,
                        "clarify": clarify.state_to_dict(state),
                    },
                )
                return "Peki, projeyi iptal ettim."
            if run.state is RunState.NEEDS_INPUT:
                return None  # past the round cap only a cancel is a clarify turn
            context = {
                "text": text, "state": clarify.state_to_dict(state),
                "empty": list(clarify.empty_slots(state.brief)),
            }
            if state.readback is not None:
                if clarify.parse_yes_no(text) == "yes":
                    confirmed = replace(state, confirmed_turn=turn)
                    verdict = clarify.check_understood(confirmed)
                    if not verdict.ok:
                        return (
                            "Onay, özetten sonraki ayrı bir mesajla gelmeli; özeti okuyup "
                            "\"evet\" yazın."
                        )
                    planning = self.advance_project_run(
                        run.run_id, RunState.PLANNING, boot_id=boot_id,
                        at=max(at, run.updated_at), extra={
                            "conversation_id": conversation_id,
                            "clarify": clarify.state_to_dict(confirmed),
                            "large_forced": verdict.large_forced,
                        },
                    )
                    if plan_model is None:
                        return "Onaylandı; proje planlama aşamasına geçti."
                    return self._plan_clarified(
                        planning, confirmed, verdict.large_forced, conversation_id,
                        boot_id=boot_id, at=at, plan_model=plan_model, scout=scout,
                    )
                try:
                    brief, reopened = clarify.reopen_slots(
                        state.brief, _clarify_proposal(propose, "correction", context)
                    )
                except ValueError:
                    reopened = ()
                if not reopened:
                    # A failed correction must not leave the old read-back
                    # confirmable: issue it again, bound to this turn, so only
                    # a later "evet" can confirm it.
                    state = replace(
                        state, readback=clarify.ReadBack(clarify.brief_hash(state.brief), turn)
                    )
                    run = self._clarify_save(run, state, conversation_id, boot_id, at)
                    self._clarify_notify(
                        run, "readback_ready", f"{state.readback.brief_hash}-{turn}"
                    )
                    return "Düzeltmeyi anlayamadım.\n" + clarify.render_readback(state.brief)
                # Drop the rejected read-back first, so it can never be confirmed.
                state = clarify.ClarifyState(brief, state.rounds_asked)
                run = self._clarify_save(run, state, conversation_id, boot_id, at)
                return self._clarify_ask(
                    run, state, conversation_id, text, boot_id=boot_id, at=at, propose=propose,
                )
            try:
                brief = clarify.fill_brief(
                    state.brief, _clarify_proposal(propose, "answers", context)
                )
            except ValueError:
                return "Yanıtınızı işleyemedim; lütfen tekrar yazar mısınız?"
            state = clarify.ClarifyState(brief, state.rounds_asked)
            if clarify.empty_slots(brief):
                return self._clarify_ask(
                    run, state, conversation_id, text, boot_id=boot_id, at=at, propose=propose,
                )
            # The read-back is bound to this turn: a confirm needs a later one.
            state = replace(state, readback=clarify.ReadBack(clarify.brief_hash(brief), turn))
            run = self._clarify_save(run, state, conversation_id, boot_id, at)
            self._clarify_notify(run, "readback_ready", f"{state.readback.brief_hash}-{turn}")
            return clarify.render_readback(brief)

    def _plan_clarified(
        self, run: WorkRun, state: clarify.ClarifyState, large_forced: bool,
        conversation_id: str, *, boot_id: str, at: datetime,
        plan_model: Callable[[dict[str, Any]], Any],
        scout: Callable[[str], str | None] | None = None,
    ) -> str:
        """PM11: ask for the plan, then validate, classify and hash it here.

        Sizing facts come from the brief and the disk, never from the model.
        Only the plan and its verdict are recorded; nothing runs or is written
        in the project."""
        root, facts = work_planner.brief_facts(state.brief, large_forced=large_forced)
        base = {"conversation_id": conversation_id, "clarify": clarify.state_to_dict(state)}
        if not os.path.isabs(root):
            result: work_planner.Planned | work_planner.PlanFailed = work_planner.PlanFailed(
                (work_planner.Refusal("root_not_absolute", "target location"),), 0
            )
        else:
            # PM13: one read-only look at an existing target; failure -> None
            notes = work_scout.explore(scout, root) if scout is not None else None
            result = work_planner.plan_project(state.brief, root, facts, plan_model, scout=notes)
        if isinstance(result, work_planner.PlanFailed):
            # The run keeps its clarify state, so a cancel still ends it.
            self.advance_project_run(
                run.run_id, RunState.NEEDS_INPUT, boot_id=boot_id,
                at=max(at, run.updated_at), extra={
                    **base, "attempts": result.attempts,
                    "refusals": [{"code": r.code, "detail": r.detail} for r in result.refusals],
                },
            )
            return (
                "Geçerli bir proje planı oluşturulamadı. 'iptal' yazıp hedef klasörü "
                "ve kapsamı daraltarak projeyi yeniden tarif edebilirsiniz."
            )
        at = max(at, run.updated_at)
        sized = replace(run, size=RunSize(result.size))
        # D9: the plan is bound to the confirmed read-back by its brief hash;
        # for small/medium that read-back is the PM12 approval itself, gated
        # like any other and capped by Core, never by the model's expiry.
        brief = clarify.brief_hash(state.brief)
        approval: dict[str, Any] = {}
        to = RunState.AWAITING_APPROVAL
        if result.size != "large":
            record = {
                "run_id": run.run_id, "plan_hash": result.plan_hash, "approver": "readback",
                "brief_hash": brief, "approved_at": int(at.timestamp()),
                "expires_at": min(result.plan.expires_at, int(at.timestamp()) + _READBACK_TTL_S),
            }
            bound = {"plan": result.plan.to_dict(), "plan_hash": result.plan_hash, "brief_hash": brief}
            reason = self._approval_refusal(sized, record, bound, at)
            if reason is not None:
                self.advance_project_run(run.run_id, RunState.NEEDS_INPUT, boot_id=boot_id, at=at, extra={
                    **base, "attempts": result.attempts,
                    "refusals": [{"code": "approval", "detail": reason}],
                })
                return "Plan onaylanamadı (süresi geçmiş). 'iptal' yazıp projeyi yeniden tarif edebilirsiniz."
            approval, to = {"approval": record}, RunState.BUILDING
        moved = advance_run(sized, to, at=at)
        self.memory.append_work_run(moved, event_kind=EventKind.RUN_STATE, event_payload={
            **base, "plan": result.plan.to_dict(), "plan_hash": result.plan_hash,
            "size": result.size, "size_reasons": list(result.reasons),
            "project_root": root, "jarvis_repo": facts["jarvis_repo"], "facts": facts,
            "brief_hash": brief, "attempts": result.attempts, **approval,
            "from": run.state.value, "to": to.value, "boot_id": boot_id,
        }, prior=run)
        if to is RunState.AWAITING_APPROVAL:
            self._clarify_notify(moved, "plan_ready", result.plan_hash)
            self._clarify_notify(moved, "approval_required", result.plan_hash)
            return "Plan hazır (büyük); onayınız bekleniyor."
        label = "küçük" if result.size == "small" else "orta"
        return f"Plan hazır ({label}); onaylanan özete bağlı olarak inşa aşamasına geçti."

    def _clarify_active(
        self, conversation_id: str, boot_id: str
    ) -> tuple[WorkRun, clarify.ClarifyState] | None:
        """The conversation's run in clarifying, or in needs-input after the
        round cap, from its latest saved state. A run another boot owns is
        never continued; the boot sweep handles it. The saved state must be the
        one that moved the run to its current state, so a run that left clarify
        and later needs input elsewhere is never taken for a clarify run."""
        # ponytail: O(runs x events) scan, index runs by conversation if they grow
        for run in self.memory.work_runs_open():
            if run.state not in (RunState.CLARIFYING, RunState.NEEDS_INPUT):
                continue
            for event in reversed(self.memory.work_events(run.run_id)):
                try:
                    payload = json.loads(event.payload_json)
                except ValueError:
                    break  # unreadable event: never continue this run
                if not isinstance(payload, dict) or "clarify" not in payload:
                    continue  # a notification
                if (payload.get("conversation_id") != conversation_id
                        or payload.get("boot_id") != boot_id
                        or payload.get("to") != run.state.value):
                    break
                try:
                    return run, clarify.state_from_dict(payload["clarify"])
                except ValueError:
                    break  # unreadable state: fail closed, never continue it
        return None

    def _clarify_questions(
        self, round_: int, brief: clarify.ProjectBrief, text: str,
        propose: Callable[[str, dict[str, Any]], Any],
    ) -> clarify.QuestionSet | None:
        context = {
            "round": round_, "text": text,
            "state": clarify.state_to_dict(clarify.ClarifyState(brief)),
            "empty": list(clarify.empty_slots(brief)),
        }
        try:
            return clarify.question_set(round_, _clarify_proposal(propose, "questions", context), brief)
        except ValueError:
            return None

    def _clarify_start(
        self, conversation_id: str, idea: str, *, turn: int, boot_id: str, at: datetime,
        propose: Callable[[str, dict[str, Any]], Any],
    ) -> str:
        brief = clarify.ProjectBrief()
        qs = self._clarify_questions(1, brief, idea, propose)
        if qs is None:
            return "Sorular hazırlanamadı; proje başlatılmadı. Lütfen tekrar deneyin."
        digest = hashlib.sha256(f"{boot_id}\n{conversation_id}\n{turn}".encode("utf-8")).hexdigest()
        run = WorkRun(
            run_id="clarify-" + digest[:16], state=RunState.CLARIFYING,
            created_at=at, updated_at=at,
        )
        state = clarify.ClarifyState(brief, 1, tuple(q.text for q in qs.questions))
        self.memory.append_work_run(run, event_kind=EventKind.RUN_STATE, event_payload={
            "to": run.state.value, "boot_id": boot_id, "conversation_id": conversation_id,
            "clarify": clarify.state_to_dict(state),
        }, prior=None)
        self._clarify_notify(run, "questions_ready", "round-1")
        return (
            "Projeyi netleştirmek için birkaç sorum var; yanıtlarınızı tek mesajda "
            "yazabilirsiniz:\n" + qs.render()
        )

    def _clarify_ask(
        self, run: WorkRun, state: clarify.ClarifyState, conversation_id: str, text: str,
        *, boot_id: str, at: datetime, propose: Callable[[str, dict[str, Any]], Any],
    ) -> str:
        """Batch one follow-up round for the still-empty slots, or stop at the cap."""
        if state.rounds_asked >= clarify.MAX_ROUNDS:
            self.advance_project_run(
                run.run_id, RunState.NEEDS_INPUT, boot_id=boot_id,
                at=max(at, run.updated_at), extra={
                    "conversation_id": conversation_id, "clarify": clarify.state_to_dict(state),
                },
            )
            return "Soru sınırına ulaşıldı; proje eksik bilgiler için sizden girdi bekliyor."
        round_ = state.rounds_asked + 1
        qs = self._clarify_questions(round_, state.brief, text, propose)
        if qs is None:
            return "Sorular hazırlanamadı; lütfen yanıtınızı tekrar yazın."
        state = replace(
            state, rounds_asked=round_, open_questions=tuple(q.text for q in qs.questions)
        )
        run = self._clarify_save(run, state, conversation_id, boot_id, at)
        self._clarify_notify(run, "questions_ready", f"round-{round_}")
        return "Birkaç sorum daha var:\n" + qs.render()

    def _clarify_save(
        self, run: WorkRun, state: clarify.ClarifyState, conversation_id: str,
        boot_id: str, at: datetime,
    ) -> WorkRun:
        saved = replace(run, updated_at=max(at, run.updated_at))
        self.memory.append_work_run(saved, event_kind=EventKind.RUN_STATE, event_payload={
            "to": run.state.value, "boot_id": boot_id, "conversation_id": conversation_id,
            "clarify": clarify.state_to_dict(state),
        }, prior=run)
        return saved

    def _clarify_notify(self, run: WorkRun, point: str, dedupe_key: str) -> None:
        notifier = NotificationCore(self.memory.append_work_event, self.memory.work_events)
        for attempt in (1, 2):
            # Other ledger writers may take the seq first; retry once on a fresh
            # one (a replay of this point collapses in notify itself).
            seq = self.memory.work_events(run.run_id)[-1].seq + 1
            try:
                notifier.notify(run.run_id, point, dedupe_key, seq=seq, at=run.updated_at)
                return
            except WorkLedgerError:
                if attempt == 2:
                    # Best effort: the state is already saved and the reply
                    # must describe it, never claim nothing started.
                    return

    def start_session(self, objective: str = "") -> SessionState:
        session = SessionState(objective=objective)
        self.memory.save_session(session)
        return session

    def run(
        self,
        task: Task,
        session_id: str | None = None,
        grant: PermissionGrant | None = None,
        request: str | None = None,
    ) -> AgentRun:
        # ``request``: the user's own typed text, never stored; only it binds
        # a skill fit's inputs (SKDRAFTFIT).
        if session_id is None:
            session = self.start_session(task.objective)
        else:
            session = self.memory.load_session(session_id)
            if session is None:
                return self._input_failure(
                    task,
                    ErrorCode.UNKNOWN_SESSION,
                    f"Unknown session: {session_id}",
                )
        existing_session_id = self.memory.task_session_id(task.id)
        if existing_session_id is not None and existing_session_id != session.id:
            return self._input_failure(
                task,
                ErrorCode.INVALID_TASK,
                "Task belongs to a different session.",
                session,
            )
        if existing_session_id is None and task.stage is not LoopStage.UNDERSTAND:
            return self._input_failure(
                task,
                ErrorCode.INVALID_TASK,
                "A new task must start at the understand stage; "
                "use resume() to continue persisted work.",
                session,
            )
        if existing_session_id is not None:
            persisted = self.memory.load_task(task.id)
            if persisted is not None:
                task = persisted
                # A terminal task is reported, never re-registered or mutated.
                terminal = self._terminal_run(session, task)
                if terminal is not None:
                    return terminal
        # S4. Ahead of registration, because registering a task is already a
        # write: a run that cannot execute should leave no trace of having
        # been asked. The loop carries the same barrier for resume.
        barrier = self._execution_barrier(session, task)
        if barrier is not None:
            return barrier
        binding_failure = self._bind_project(session, task)
        if binding_failure is not None:
            return binding_failure
        fresh = existing_session_id is None
        if fresh:
            # Skill state is Core's own bookkeeping; a new task cannot bring it.
            task.preferences.pop(_SKILL_RUN_KEY, None)
        session.active_task_id = task.id
        session.latest_task_id = task.id
        try:
            self._checkpoint(session, task, "task_registered")
            routed = self._skill_route(session, task, request) if fresh else None
        except _LifecycleLost as lost:
            return lost.run
        if routed is not None:
            return routed
        return self._advance(session, task, grant)

    def resume(
        self,
        session_id: str,
        task_id: str,
        grant: PermissionGrant | None = None,
    ) -> AgentRun:
        session = self.memory.load_session(session_id)
        if session is None:
            return self._input_failure(
                None,
                ErrorCode.UNKNOWN_SESSION,
                f"Unknown session: {session_id}",
            )
        task = self.memory.load_task(task_id)
        if task is None:
            return self._input_failure(
                None,
                ErrorCode.TASK_NOT_FOUND,
                f"Unknown task: {task_id}",
                session,
            )
        if self.memory.task_session_id(task_id) != session_id:
            return self._input_failure(
                task,
                ErrorCode.INVALID_TASK,
                "Task does not belong to this session.",
                session,
            )
        # Navigation metadata only. Saved eagerly because a terminal-stage
        # resume returns without writing another checkpoint. Updating this
        # session pointer is not a task mutation and needs no connector.
        if session.latest_task_id != task.id:
            session.latest_task_id = task.id
            self.memory.save_session(session)
        # A terminal task is then reported without touching the connector or
        # mutating the task, so a completed/failed/cancelled/rejected task
        # cannot be reopened and stays readable even if its connector is gone.
        terminal = self._terminal_run(session, task)
        if terminal is not None:
            return terminal
        if "project_run" in task.preferences:
            return self.drive_project_step(session, task)
        return self._advance(session, task, grant)

    def provide_clarification(
        self, session_id: str, task_id: str, clarification: str
    ) -> AgentRun:
        task = self.memory.load_task(task_id)
        session = self.memory.load_session(session_id)
        if session is None or task is None:
            return self._input_failure(
                task,
                ErrorCode.TASK_NOT_FOUND if task is None else ErrorCode.UNKNOWN_SESSION,
                "Session or task was not found.",
                session,
            )
        if self.memory.task_session_id(task_id) != session_id:
            return self._input_failure(
                task,
                ErrorCode.INVALID_TASK,
                "Task does not belong to this session.",
                session,
            )
        # Legal only while this exact task is actually waiting for the answer.
        # After an approval was requested or granted, execution began or the
        # task terminated, a clarification could change the outbound content
        # behind the user's approval; it is refused without any mutation.
        if (
            task.status is not TaskStatus.AWAITING_CLARIFICATION
            or task.stage is not LoopStage.CLARIFY_OR_ASSUME
        ):
            return self._input_failure(
                task,
                ErrorCode.INVALID_TASK,
                "Task is not awaiting clarification.",
                session,
            )
        task.preferences["clarification"] = clarification
        task.status = TaskStatus.PENDING
        task.stage = LoopStage.CLARIFY_OR_ASSUME
        session.latest_task_id = task.id
        try:
            self._checkpoint(session, task, "clarification_provided")
            # The answer to a skill's missing-inputs question: plan again.
            if self._skill_state(task).get("state") == "needs_inputs":
                return self._skill_retry(session, task)
        except _LifecycleLost as lost:
            return lost.run
        return self._advance(session, task, None)

    def cancel(self, session_id: str, task_id: str) -> AgentRun:
        """Cancel by ID. Storage rebinds, decides, and hands back the rows.

        Nothing is loaded here first and nothing is judged here first. Core
        used to read the task, decide from the DOCUMENT whether it was already
        terminal, and only then ask storage - so a forged terminal document
        produced a terminal AgentRun that storage had never agreed to, and a
        forged id sent the whole cancellation at another task. Both were
        decisions taken on a caller-decoded object, which is exactly the
        authority core must not hold.

        S2A CLOSEOUT. NO CONNECTOR IS SIGNALLED, at all, from here.

        A cancellation that stops a live execution has to cross an external
        boundary, and that crossing cannot be made atomic with the storage
        decision that authorizes it: no transaction may be held across it, the
        execution owner must never be blocked waiting for it, and S2A admits no
        lease, heartbeat or automatic reclaim to bound it. A durable claim made
        ACQUISITION unique but left the signal itself detached - still able to
        go stale between the arbitration and the actual call - so it bought
        uniqueness, not safety.

        S2A therefore fails closed instead of pretending otherwise: the
        cancellation intent is recorded honestly and nothing is asked of any
        connector. Safe live IN_FLIGHT connector-boundary coordination is
        deferred to S2B. This is a deliberate capability gap, not an oversight,
        and the registry is not consulted below.
        """
        # V2.2 SKCOREFIX: a task delegated to a skill stops its chain first.
        pending = self._skill_cancel_run(session_id, task_id)
        if pending is not None:
            return pending
        outcome = self.memory.cancel_task(session_id, task_id)
        if outcome.verdict == "unknown_session":
            return self._input_failure(
                None, ErrorCode.UNKNOWN_SESSION, f"Unknown session: {session_id}"
            )
        if outcome.verdict == "not_found":
            # One bounded refusal for a missing task, a foreign one, and a
            # persisted document that does not describe its own row.
            return self._input_failure(
                None, ErrorCode.TASK_NOT_FOUND, f"Unknown task: {task_id}"
            )
        # Everything below renders the REBOUND rows storage returned. Every
        # remaining verdict carries them; a receipt without them would mean
        # storage identified no task, which the two refusals above already
        # covered - so treat it as the same refusal rather than trusting it.
        session, task = outcome.session, outcome.task
        if session is None or task is None:
            return self._input_failure(
                None, ErrorCode.TASK_NOT_FOUND, f"Unknown task: {task_id}"
            )
        if outcome.verdict == "terminal":
            reported = self._terminal_run(session, task)
            return reported if reported is not None else AgentRun(
                RunStatus.CANCELLED, session, task
            )
        if outcome.verdict == "in_doubt":
            # No connector call, and no write: the attempt's outcome is
            # unknown, so no cancellation verdict would be truthful. The
            # operator is pointed at the explicit abandon recovery.
            return self._execution_in_doubt(
                session, task, self.memory.latest_execution_attempt(task_id)
            )
        if outcome.verdict == "lost":
            # The task changed owner between the read and the guarded write.
            # Nothing was written; reporting CANCELLED here would be the exact
            # lie the ownership guard exists to stop.
            return self._cancellation_not_authorized(session, task)
        if outcome.verdict == "cancelled":
            return AgentRun(RunStatus.CANCELLED, session, task)
        if outcome.verdict == "cancelling":
            return AgentRun(RunStatus.CANCELLING, session, task)
        return self._input_failure(
            task, ErrorCode.TASK_NOT_FOUND, f"Unknown task: {task_id}", session
        )

    def pause(self, session_id: str, task_id: str) -> AgentRun:
        """DFPAUSE: stop a task at its next step boundary, resumably.

        Same authority as ``cancel``: storage rebinds the id to its owning
        session and decides. No connector is signalled (S2A): a step in
        flight finishes, and the loop refuses to start the next one. A task
        waiting at a gate pauses at once and its open question is withdrawn.
        """
        session_id, task_id = self._skill_anchor_target(session_id, task_id)
        outcome = self.memory.pause_task(session_id, task_id)
        refused = self._pause_refusal(session_id, task_id, outcome)
        if refused is not None:
            return refused
        if outcome.verdict in ("paused", "pausing"):
            # DFPAUSEFIX: looked up AFTER the anchor is paused, so a step bound
            # past the chain's pre-start re-check is always found and paused.
            bound = self._skill_bound_step(session_id, task_id)
            if bound is not None:
                # The skill's live step stops at ITS boundary; the chain then
                # sees the anchor paused and starts no further step.
                if self.memory.pause_task(*bound).verdict == "paused":
                    # It waited at a gate, so nothing runs: the anchor is paused.
                    self._skill_anchor_settle_pause(self.memory.load_session(bound[0]))
            return AgentRun(RunStatus.AWAITING_CLARIFICATION, outcome.session, outcome.task)
        return self._pause_not_possible(outcome.session, outcome.task)

    def resume_paused(self, session_id: str, task_id: str) -> AgentRun:
        """DFPAUSE: continue a PAUSED task from its first unfinished step.

        Completed steps are never re-run: the task resumes from its stored
        stage and progress. Every gate is asked afresh (storage withdrew this
        task's approvals at pause and again here) and the loop re-checks the
        cost and time limits as on any resume. PAUSED resumes, and so does a
        PAUSE_REQUESTED task with no step open or in doubt (storage decides);
        a task still finishing a step, cancelled or finished is refused.
        """
        session_id, task_id = self._skill_anchor_target(session_id, task_id)
        bound = self._skill_bound_step(session_id, task_id)
        if bound is not None:
            # DFPAUSEFIX: the bound step first. A step still finishing or in
            # doubt refuses, and then the task stays paused with it unchanged.
            step = self.memory.load_task(bound[1])
            if step is not None and step.status in _PAUSE_STATUSES:
                if self.memory.resume_paused(*bound).verdict != "resumed":
                    session = self.memory.load_session(session_id)
                    task = self.memory.load_task(task_id)
                    if session is not None and task is not None:
                        return self._pause_not_possible(session, task)
        outcome = self.memory.resume_paused(session_id, task_id)
        refused = self._pause_refusal(session_id, task_id, outcome)
        if refused is not None:
            return refused
        if outcome.verdict != "resumed":
            return self._pause_not_possible(outcome.session, outcome.task)
        return self._advance(outcome.session, outcome.task, None)

    def _skill_anchor_target(self, session_id: str, task_id: str) -> tuple[str, str]:
        """DFPAUSEFIX: a step of a skill runner pauses and resumes as the task
        it runs for, so the chain is never split from its anchor. Only the
        step bound at a GENUINE runner's cursor redirects (DFPAUSEFIX2);
        anything else is decided as given, so it reaches no other session."""
        try:
            anchor_id = self._skill_runner_anchor(self.memory.load_session(session_id))
            if not anchor_id or self.memory.task_session_id(task_id) != session_id:
                return session_id, task_id
            owner = self.memory.task_session_id(anchor_id)
            if owner and self._skill_bound_step(owner, anchor_id) == (session_id, task_id):
                return owner, anchor_id
        except Exception:  # noqa: BLE001 - an unreadable row redirects nothing
            pass
        return session_id, task_id

    def _skill_runner_anchor(self, session: SessionState | None) -> str:
        """DFPAUSEFIX2: the anchor id a GENUINE skill runner works for, else "".
        The objective is user text and proves nothing alone: the session id
        must be the uuid5 core derives from it, and the anchor must name this
        session as its runner."""
        if session is None or not session.objective.startswith(_SKILL_SESSION_PREFIX):
            return ""
        if session.id != str(uuid5(NAMESPACE_URL, session.objective)):
            return ""
        anchor_id = session.objective[len(_SKILL_SESSION_PREFIX):]
        try:
            anchor = self.memory.load_task(anchor_id)
        except Exception:  # noqa: BLE001 - an unreadable row proves nothing
            return ""
        return anchor_id if self._skill_state(anchor).get("chain_session_id") == session.id else ""

    def _skill_bound_step(self, session_id: str, task_id: str) -> tuple[str, str] | None:
        """``(runner session, step task)`` bound at a delegated task's chain
        cursor, or ``None`` when the task is not this session's delegated
        anchor or no step is bound."""
        try:
            if self.memory.task_session_id(task_id) != session_id:
                return None
            task = self.memory.load_task(task_id)
            state = self._skill_state(task)
            if task is None or is_terminal(task) or state.get("state") != "delegated":
                return None
            runner = self.memory.load_session(str(state.get("chain_session_id") or ""))
        except Exception:  # noqa: BLE001 - an unreadable row proves nothing
            return None
        if (
            runner is None
            or runner.objective != _SKILL_SESSION_PREFIX + task_id
            or runner.chain is None
        ):
            return None
        chain = runner.chain
        bound = chain.step_task_ids[chain.cursor] if chain.cursor < len(chain.step_task_ids) else ""
        return (runner.id, bound) if bound else None

    def _pause_refusal(
        self, session_id: str, task_id: str, outcome: Any
    ) -> AgentRun | None:
        """The verdicts pause and resume share with ``cancel``."""
        if outcome.verdict == "unknown_session":
            return self._input_failure(
                None, ErrorCode.UNKNOWN_SESSION, f"Unknown session: {session_id}"
            )
        session, task = outcome.session, outcome.task
        if outcome.verdict == "not_found" or session is None or task is None:
            return self._input_failure(
                None, ErrorCode.TASK_NOT_FOUND, f"Unknown task: {task_id}"
            )
        if outcome.verdict == "terminal":
            reported = self._terminal_run(session, task)
            return reported if reported is not None else AgentRun(
                terminal_run_status(task), session, task
            )
        if outcome.verdict == "in_doubt":
            return self._execution_in_doubt(
                session, task, self.memory.latest_execution_attempt(task_id)
            )
        if outcome.verdict == "lost":
            return self._cancellation_not_authorized(session, task)
        return None

    def _pause_not_possible(self, session: SessionState, task: Task) -> AgentRun:
        """Bounded refusal: nothing was changed."""
        return AgentRun(
            RunStatus.FAILED,
            session,
            task,
            error=StructuredError(
                ErrorCode.INVALID_TASK,
                f"Task {task.id} is {task.status.value}; nothing was changed.",
                retryable=True,
            ),
        )

    def _cancellation_not_authorized(
        self, session: SessionState, task: Task
    ) -> AgentRun:
        """A cancellation that no longer holds authority over its task.

        Bounded and non-disclosing: it does not say which session owns the
        task now, because a refusal is not a channel for facts about somebody
        else's work. Nothing was written, so the honest report is that this
        cancellation did not happen - not a CANCELLED that would tell the
        operator the work stopped.
        """
        return AgentRun(
            RunStatus.FAILED,
            session,
            task,
            error=StructuredError(
                ErrorCode.TASK_NOT_FOUND,
                "This cancellation no longer holds authority over the task; "
                "nothing was changed. Re-read the task and try again.",
                retryable=True,
            ),
        )

    def _advance(
        self,
        session: SessionState,
        task: Task,
        grant: PermissionGrant | None,
    ) -> AgentRun:
        """Drive the loop, stopping at once if lifecycle authority is lost."""
        # Gate 3: a persisted task of an archived project does not move
        # (resume, clarify, chain step); unarchiving lets it continue as-is.
        refusal = self._inactive_project_refusal(session, task)
        if refusal is not None:
            return refusal
        # DFPAUSE: a paused (or pausing) task moves only through
        # ``resume_paused``; resume, clarify, approve and a chain step all
        # report it as it stands instead of advancing it.
        if self.memory.execution_pause_requested(session.id, task.id):
            fresh = self.memory.load_task(task.id) or task
            return AgentRun(RunStatus.AWAITING_CLARIFICATION, session, fresh)
        try:
            # A task delegated to a skill's chain moves only by that chain.
            if self._skill_state(task).get("state") == "delegated":
                return self._skill_progress(session, task)
            return self._advance_loop(session, task, grant)
        except _LifecycleLost as lost:
            return lost.run

    def _advance_loop(
        self,
        session: SessionState,
        task: Task,
        grant: PermissionGrant | None,
    ) -> AgentRun:
        # Gate 4: the project instruction for every model call this advance
        # makes is rebuilt HERE from the authoritative store - never from the
        # task snapshot or input (the field is not persisted). It is attested
        # outbound content like any other byte; it is never authority.
        self._deliver_project_instruction(session, task)
        # Gate 5: the project-files block is likewise rebuilt from the store
        # (re-proving the persisted references) on every advance.
        self._deliver_project_files(session, task)
        # Memory V2 correction: a task resumed from persisted state carries a
        # retrieved-memory SNAPSHOT, which is untrusted data. Before any
        # consumer (plan step, connector payload, later stage logic) sees it,
        # every claimed RULE is re-proved and RECONSTRUCTED from the
        # authoritative SQLite memory row by the storage-owned re-proof; no
        # snapshot semantic field survives into a trusted RULE, and an
        # unprovable claim demotes to non-authoritative data. The query text
        # is the same deterministic composition the retrieval stage uses, so
        # relevance metadata is recomputed, not trusted from the snapshot. A
        # fresh task's snapshot is empty, so this is a no-op on the first
        # pass, and a storage fault here fails CLOSED (demote) rather than
        # trusting the snapshot or crashing the boundary.
        if task.retrieved_context.items:
            try:
                task.retrieved_context = self.memory.reprove_retrieved_rules(
                    session.project_id,
                    task.retrieved_context,
                    # The same deterministic query composition as the
                    # CONTEXT_RETRIEVAL stage.
                    "\n".join(
                        (
                            task.objective,
                            task.capability,
                            task.scope.action,
                            task.scope.target,
                        )
                    ),
                )
            except Exception:  # noqa: BLE001 - fail-closed security boundary
                task.retrieved_context = _demote_all_retrieved_rules(
                    task.retrieved_context
                )
            # V2.1a M3: typed memory items (which the legacy re-proof above
            # cannot prove) are dropped and re-derived from the store's
            # current status, scope and toggle, limited to the ids the
            # snapshot already held: a resume can shrink or demote, never add.
            task.retrieved_context = self._with_typed_memory(
                session, task, task.retrieved_context, reprove=True
            )
            task.retrieved_context = self._with_skill_reference(
                session, task, task.retrieved_context, reprove=True
            )
        # S4. THE global execution barrier, and it is placed here on purpose:
        # ahead of the canonical target binding, the connector lookup, the
        # estimate, the attestation, any approval, any grant consumption, any
        # attempt row and any reservation. Nothing downstream has run yet, so
        # a disabled refusal costs nothing and leaves nothing behind.
        #
        # What it does NOT get to override is what already happened: a
        # terminal task is still reported, and an attempt that is IN_FLIGHT
        # or UNKNOWN_OUTCOME keeps its own H2 in-doubt verdict. Switching
        # execution off is a statement about the future, not a way to
        # relabel work whose outcome is already recorded.
        barrier = self._execution_barrier(session, task, grant)
        if barrier is not None:
            return barrier
        # P1-2: bind a filesystem target to its canonical identity ONCE, at
        # the single entry point every path into the loop passes through
        # (``run`` and ``resume`` both reach the loop only through here), and
        # before anything reads the scope. Everything downstream - scope
        # authority, the permission and scope fingerprints, the egress
        # attestation's resource boundary and the connector's own execution -
        # then sees the same canonical string.
        canonical_failure = self._bind_canonical_local_target(session, task)
        if canonical_failure is not None:
            return canonical_failure
        active_grant = grant
        while True:
            # Terminal states are immutable; report and never re-enter the loop.
            terminal = self._terminal_run(session, task)
            if terminal is not None:
                return terminal

            # A durable in-doubt/finished execution attempt is authoritative
            # over the persisted stage: it is checked before the connector is
            # even looked up, so an in-doubt task is reportable and never
            # replayed, and a finished one advances without a second call.
            if task.stage is LoopStage.EXECUTE:
                journal = self._execution_journal_precheck(session, task)
                if isinstance(journal, AgentRun):
                    return journal
                if journal == "advanced":
                    continue

            # Cancellation before any external call started is safe: the
            # journal precheck above already blocked any IN_FLIGHT/UNKNOWN
            # attempt, so reaching here means no external call is in progress.
            if task.cancellation_requested:
                task.status = TaskStatus.CANCELLED
                task.stage = LoopStage.CANCELLED
                session.active_task_id = None
                clear_issues(task, *NON_FAILURE_ISSUE_KINDS)
                self._checkpoint(session, task, "task_cancelled")
                return AgentRun(RunStatus.CANCELLED, session, task)

            # DFPAUSE STEP BOUNDARY. A pause never stops a step: the one in
            # flight has finished and checkpointed by the time the loop is
            # back here, and no new step starts. The journal precheck above
            # already settled any attempt, so nothing is half done.
            if self.memory.execution_pause_requested(session.id, task.id):
                task.status = TaskStatus.PAUSED
                self._checkpoint(session, task, "task_paused")
                return AgentRun(RunStatus.AWAITING_CLARIFICATION, session, task)

            # FREEZE SAFE POINT. The barrier is asked again at every stage
            # boundary, after the last checkpoint and before the next stage
            # does anything: a freeze that arrived while this loop was running
            # stops it HERE, with the task persisted exactly at its stage and
            # status, resumable later through ``resume``. Nothing is failed,
            # cancelled or rewritten. An atomic stage already under way (a
            # connector call inside EXECUTE) is never interrupted; the loop
            # stops at the boundary after it.
            barrier = self._execution_barrier(session, task, active_grant)
            if barrier is not None:
                return barrier

            if task.stage is LoopStage.UNDERSTAND:
                if not task.objective.strip() or not task.capability.strip() or not task.scope.action.strip():
                    return self._terminal_failure(
                        session,
                        task,
                        StructuredError(
                            ErrorCode.INVALID_TASK,
                            "Objective, capability and scope.action are required.",
                        ),
                    )
                mark_stage_completed(task, LoopStage.UNDERSTAND)
                task.stage = LoopStage.CONTEXT_RETRIEVAL
                self._checkpoint(
                    session, task, "intent_understood", {"objective": task.objective}
                )
                continue

            if task.stage is LoopStage.CONTEXT_RETRIEVAL:
                # M7: the durable write-source identity is judged first. A
                # malformed or inconsistent identity is terminal here, so a
                # handoff task can never fall through to the direct-write
                # path merely because its persisted provenance was corrupted.
                identity_failure = self._write_identity_failure(session, task)
                if identity_failure is not None:
                    return identity_failure
                # M10: an overwrite must name the completed read of the file it
                # replaces, and must arrive carrying NO preimage of its own -
                # an injected snapshot never stands in for the resolution step.
                preimage_failure = self._overwrite_preimage_failure(session, task)
                if preimage_failure is not None:
                    return preimage_failure
                # M8: the durable read-context identity is judged next, before
                # either read resolver runs. A corrupted bundle is terminal
                # here, so a multi-file consumer can never fall through to the
                # no-context path merely because its provenance was damaged.
                read_context_failure = self._local_read_context_failure(
                    session, task
                )
                if read_context_failure is not None:
                    return read_context_failure
                # M3: an explicit reference to an earlier completed local read
                # is resolved here, before retrieval, so an unusable reference
                # fails the task closed rather than half-populating it. It is
                # a separate typed field: it never enters the retrieval
                # pipeline and never consumes the 5-item / 4000-character
                # retrieval quota.
                local_read_failure = self._bind_referenced_local_read(session, task)
                if local_read_failure is not None:
                    return local_read_failure
                # M8: the plural hop resolves and freezes the ordered bundle
                # here, before retrieval and three stages before the first
                # attestation, so no approval can ever bind live source
                # pointers instead of frozen excerpts. The two hops are
                # mutually exclusive by the identity check above.
                read_context_bind_failure = self._bind_referenced_local_reads(
                    session, task
                )
                if read_context_bind_failure is not None:
                    return read_context_bind_failure
                # M7: the explicit model answer handoff resolves and freezes
                # the write bytes here, before retrieval and three stages
                # before the first write attestation, so no approval can ever
                # bind a live source pointer instead of frozen bytes.
                handoff_failure = self._bind_referenced_model_answer(session, task)
                if handoff_failure is not None:
                    return handoff_failure
                # The query is built only from the task's own declared intent,
                # never from arbitrary context inputs, preferences or prior
                # retrieved content. Retrieval runs once; a task resumed past
                # this stage keeps the persisted snapshot.
                query = MemoryRetrievalQuery(
                    session_id=session.id,
                    query_text="\n".join(
                        (
                            task.objective,
                            task.capability,
                            task.scope.action,
                            task.scope.target,
                        )
                    ),
                    exclude_task_id=task.id,
                    # M1: the session's validated binding is the only project
                    # scope key; a project-less session retrieves exactly as
                    # before.
                    project_id=session.project_id,
                )
                try:
                    # H4-C: the call AND the validation of what it returned are
                    # one boundary, so a malformed return value is a boundary
                    # failure rather than a TypeError escaping into the loop.
                    retrieved = self._validated_retrieved_context(
                        self.memory.retrieve_context(query)
                    )
                except Exception as exc:  # noqa: BLE001 - stage boundary
                    # Retrieval is bounded, informational context. A storage or
                    # decoding fault here must not leave the task in an
                    # undefined state or leak raw diagnostics.
                    return self._stage_failure(
                        session,
                        task,
                        LoopStage.CONTEXT_RETRIEVAL,
                        ErrorCode.INVALID_TASK,
                        exc,
                    )
                # V2.1a M3: task-targeted typed memory records join the same
                # bounded, provider-independent snapshot after the legacy
                # items; the persisted snapshot (record ids) is the delivery
                # record.
                retrieved = self._with_typed_memory(session, task, retrieved)
                # V2.2 SKCORE: a skill chain's step sees its procedure as
                # labelled reference data, never as an instruction (S3).
                retrieved = self._with_skill_reference(session, task, retrieved)
                task.retrieved_context = retrieved
                # Gate 5: project-file excerpts, a SEPARATE bounded channel
                # (<= 3 excerpts / 4,000 chars) that never touches the memory
                # quota. Only the chunk identities are persisted.
                file_refs, ineligible = self._retrieve_project_files(
                    session, task, query.query_text
                )
                task.project_file_refs = file_refs
                self._deliver_project_files(session, task, ineligible=ineligible)
                # Compatibility count: selected outbound-eligible items only.
                task.context["retrieved_decision_count"] = len(retrieved.items)
                mark_stage_completed(task, LoopStage.CONTEXT_RETRIEVAL)
                task.stage = LoopStage.CLARIFY_OR_ASSUME
                # Aggregates only: the checkpoint/audit trail never duplicates
                # the retrieved contents themselves.
                self._checkpoint(
                    session,
                    task,
                    "context_retrieved",
                    {
                        "decision_count": len(retrieved.items),
                        "candidate_count": retrieved.candidate_count,
                        "character_count": retrieved.character_count,
                        "truncated": retrieved.truncated,
                    },
                )
                continue

            if task.stage is LoopStage.CLARIFY_OR_ASSUME:
                needs_clarification = bool(task.preferences.get("needs_clarification"))
                clarification = str(task.preferences.get("clarification") or "").strip()
                if needs_clarification and not clarification:
                    task.status = TaskStatus.AWAITING_CLARIFICATION
                    set_waiting_issue(task)
                    self._checkpoint(
                        session,
                        task,
                        "clarification_required",
                        {
                            "question": sanitize_diagnostic_text(
                                task.preferences.get(
                                    "clarification_question",
                                    "Clarification required",
                                )
                            )
                        },
                    )
                    return AgentRun(RunStatus.AWAITING_CLARIFICATION, session, task)
                task.visible_assumption = (
                    clarification
                    or str(task.preferences.get("assumption") or "").strip()
                    or "Proceeding only within the explicit task scope."
                )
                clear_issues(task, ProgressIssueKind.CLARIFICATION_REQUIRED)
                mark_stage_completed(task, LoopStage.CLARIFY_OR_ASSUME)
                task.stage = LoopStage.PLAN
                task.status = TaskStatus.PENDING
                self._checkpoint(
                    session,
                    task,
                    "assumption_visible",
                    {"assumption": sanitize_diagnostic_text(task.visible_assumption)},
                )
                continue

            if task.stage is LoopStage.PLAN:
                # Always rebuilt from safe structural task state: a persisted
                # or tampered plan is never preserved while the task is still
                # at PLAN. A task resumed past this stage keeps its persisted
                # plan because PLAN is not re-entered.
                try:
                    task.plan = build_task_plan(task)
                except Exception as exc:  # noqa: BLE001 - stage boundary
                    return self._stage_failure(
                        session, task, LoopStage.PLAN, ErrorCode.INVALID_TASK, exc
                    )
                # M8: the consumer-connector policy is evaluated HERE, on
                # the exact frozen task ``registry.select`` is about to route,
                # and never on the pre-freeze one.
                consumer_failure = self._local_read_consumer_failure(session, task)
                if consumer_failure is not None:
                    return consumer_failure
                try:
                    selection = self.registry.select(task)
                except Exception as exc:  # noqa: BLE001 - stage boundary
                    return self._selection_failure(session, task, exc)
                # M8: and the connector selection actually returned is judged
                # again, before it is recorded. Enumeration and selection are
                # different code paths over the same registry; if they ever
                # disagree, the one that can execute must not be the weaker.
                selected_failure = self._local_read_selection_failure(
                    session, task, selection.connector
                )
                if selected_failure is not None:
                    return selected_failure
                task.selected_connector = selection.connector.manifest.name
                mark_stage_completed(task, LoopStage.PLAN)
                task.stage = LoopStage.RISK_PERMISSION
                self._checkpoint(
                    session,
                    task,
                    "plan_created",
                    {"steps": task.plan, "candidate_connector": task.selected_connector},
                )
                continue

            connector = self._connector_for_task(task)
            if isinstance(connector, AgentRun):
                return connector

            if task.stage is LoopStage.RISK_PERMISSION:
                # M7: no attestation, request or approval is ever built for a
                # write whose durable source identity is not usable.
                identity_failure = self._write_identity_failure(session, task)
                if identity_failure is not None:
                    return identity_failure
                # M10: nor for an overwrite whose preimage is no longer exactly
                # the referenced read's own snapshot. Past CONTEXT_RETRIEVAL
                # this is a consistency check and never a rebinding.
                preimage_failure = self._overwrite_preimage_failure(session, task)
                if preimage_failure is not None:
                    return preimage_failure
                # M8: nor for a task whose frozen read bundle is not usable.
                # Past CONTEXT_RETRIEVAL this demands one validated snapshot
                # per reference, so a bundle that was emptied or truncated
                # after the checkpoint can never be approved as if intact.
                read_context_failure = self._local_read_context_failure(
                    session, task
                )
                if read_context_failure is not None:
                    return read_context_failure
                # The billing route is established before the user is asked for
                # anything and before cost preflight, tool selection or
                # execution can be reached.
                billing_failure = self._billing_route_failure(session, task, connector)
                if billing_failure is not None:
                    return billing_failure
                # The request always describes the task as it is *now*; a
                # persisted pending request is reused only when it attests
                # exactly this state, otherwise it is superseded. The one
                # exception is the person's K3 REJECT of a stale proposal.
                current = self._stale_folder_rejection(
                    session, task, connector, active_grant
                )
                if current is None:
                    current = self._attested_request(session, task, connector)
                if isinstance(current, AgentRun):
                    return current
                request = self._exact_pending_request(session, task, current)
                if self._requires_approval(request):
                    if self._remembered_permission_allowed(request) and self.memory.has_remembered_scope_grant(
                        session.id, request.scope_fingerprint
                    ):
                        clear_issues(task, *GATE_ISSUE_KINDS)
                        mark_stage_completed(task, LoopStage.RISK_PERMISSION)
                        task.stage = LoopStage.COST_PREFLIGHT
                        self._checkpoint(
                            session, task, "remembered_permission_applied"
                        )
                        continue
                    approval_run, consumed = self._handle_approval(
                        session,
                        task,
                        request,
                        active_grant,
                        RunStatus.AWAITING_APPROVAL,
                    )
                    if approval_run is not None:
                        return approval_run
                    if consumed:
                        active_grant = None
                clear_issues(task, *GATE_ISSUE_KINDS)
                mark_stage_completed(task, LoopStage.RISK_PERMISSION)
                task.stage = LoopStage.COST_PREFLIGHT
                task.status = TaskStatus.PENDING
                self._checkpoint(session, task, "permission_policy_passed")
                continue

            if task.stage is LoopStage.COST_PREFLIGHT:
                # Re-classified here rather than trusting the persisted value:
                # the route is a property of this call, not of the task.
                billing_failure = self._billing_route_failure(session, task, connector)
                if billing_failure is not None:
                    return billing_failure
                estimate = task.estimate
                # Only genuinely metered money is projected against the cap,
                # and the projection is exact integer nano-USD over the
                # authoritative snapshot - measured spend plus every still-open
                # reservation - never a bare float SUM of measured rows.
                exposure = self._ledger_exposure(session, task)
                if isinstance(exposure, AgentRun):
                    return exposure
                snapshot, monetary_maximum = exposure
                projected = usd_from_nano(snapshot.total_nano_usd + monetary_maximum)
                gates = self._monetary_gates(session, task, connector, projected)
                if isinstance(gates, AgentRun):
                    return gates
                # A gate is satisfied only by an approved grant bound to its
                # exact current attestation (gate, projection, limit, billing
                # state, egress digest); persisted markers prove nothing.
                open_gate = next(
                    (
                        (gate, current)
                        for gate, current in gates
                        if not self.memory.has_approved_grant(
                            session.id, task.id, current.fingerprint
                        )
                    ),
                    None,
                )
                if open_gate is not None:
                    gate, current = open_gate
                    request = self._exact_pending_request(session, task, current)
                    waiting_status = (
                        RunStatus.AWAITING_APPROVAL
                        if gate == PAID_API_GATE
                        else RunStatus.AWAITING_COST_OVERRIDE
                    )
                    approval_run, consumed = self._handle_approval(
                        session, task, request, active_grant, waiting_status
                    )
                    if approval_run is not None:
                        return approval_run
                    if consumed:
                        # One grant satisfies exactly one request.
                        active_grant = None
                    clear_issues(task, *GATE_ISSUE_KINDS)
                    # Re-enter preflight so every remaining monetary gate is
                    # evaluated. Each resolved gate now has its own grant, so
                    # this converges instead of looping.
                    self._checkpoint(
                        session,
                        task,
                        "monetary_gate_approved",
                        {"gate": gate, "request_id": request.id},
                    )
                    continue
                # No monetary gate remains: record the exact policy inputs that
                # were cleared so execution can prove it ran on this estimate.
                task.preferences[BILLING_PREFLIGHT_KEY] = estimate.gate_state
                clear_issues(task, *GATE_ISSUE_KINDS)
                mark_stage_completed(task, LoopStage.COST_PREFLIGHT)
                task.stage = LoopStage.TOOL_SELECTION
                self._checkpoint(
                    session,
                    task,
                    "cost_preflight_passed",
                    {
                        "ledger_month": snapshot.month,
                        "measured_month_usd": format_usd(snapshot.measured_usd),
                        "reserved_month_usd": format_usd(snapshot.reserved_usd),
                        "current_month_usd": format_usd(snapshot.total_usd),
                        "monetary_max_usd": format_usd(usd_from_nano(monetary_maximum)),
                        "projected_usd": format_usd(projected),
                        "billing_class": estimate.billing_class.value,
                        "billing_evidence": estimate.billing_evidence,
                        "resource_ceiling_usd": estimate.resource_ceiling_usd,
                    },
                )
                continue

            if task.stage is LoopStage.TOOL_SELECTION:
                try:
                    availability = self._validated_availability(
                        connector.availability()
                    )
                except Exception as exc:  # noqa: BLE001 - stage boundary
                    # A probe that raises - or returns something that is not an
                    # Availability - is an unavailable tool, never an excuse to
                    # continue toward the connector boundary.
                    return self._stage_failure(
                        session,
                        task,
                        LoopStage.TOOL_SELECTION,
                        ErrorCode.CONNECTOR_UNAVAILABLE,
                        exc,
                    )
                if not availability.available:
                    return self._terminal_failure(
                        session,
                        task,
                        StructuredError(
                            ErrorCode.CONNECTOR_UNAVAILABLE,
                            availability.reason or "Connector unavailable",
                            retryable=True,
                        ),
                    )
                mark_stage_completed(task, LoopStage.TOOL_SELECTION)
                task.stage = LoopStage.EXECUTE
                self._checkpoint(
                    session,
                    task,
                    "tool_selected",
                    {"connector": connector.manifest.name},
                )
                continue

            if task.stage is LoopStage.EXECUTE:
                # M7: the durable source identity is judged again here, before
                # any new authority, claim, attempt or side effect can be
                # created. A PREPARED attempt left by an earlier crash is
                # simply never claimed; H2 is not consulted or changed.
                identity_failure = self._write_identity_failure(session, task)
                if identity_failure is not None:
                    return identity_failure
                # M10: the same judgement for the overwrite preimage, and for
                # the same reason - it precedes open_execution_attempt and
                # begin_execution, so a tampered reference opens no attempt and
                # a stale grant can never reach the mutation.
                preimage_failure = self._overwrite_preimage_failure(session, task)
                if preimage_failure is not None:
                    return preimage_failure
                # M8: the same judgement for the frozen read bundle, and for
                # the same reason - it precedes open_execution_attempt and
                # begin_execution, so a damaged bundle opens no attempt and
                # never becomes a context-less external model request.
                read_context_failure = self._local_read_context_failure(
                    session, task
                )
                if read_context_failure is not None:
                    return read_context_failure
                # Last gate before the connector runs. A persisted task can be
                # resumed straight into this stage, so the billing route is
                # re-derived here and never taken from the stored estimate.
                billing_failure = self._billing_route_failure(session, task, connector)
                if billing_failure is not None:
                    return billing_failure
                if not self._billing_preflight_is_current(task):
                    repreflight = self._require_billing_preflight(session, task)
                    if repreflight is not None:
                        return repreflight
                    continue
                # H3: the exposure the claim will be arbitrated against. The
                # authoritative check happens again inside the claim
                # transaction; this snapshot only builds the exact projection
                # the gates and the claim are bound to.
                exposure = self._ledger_exposure(session, task)
                if isinstance(exposure, AgentRun):
                    return exposure
                snapshot, reservation = exposure
                projected = usd_from_nano(snapshot.total_nano_usd + reservation)
                # The persisted stage proves nothing. The attestation of what
                # will leave, to where, under which gates and from which local
                # boundary is recomputed here and must be backed by a consumed
                # grant (or be policy-exempt); otherwise the task goes back to
                # the gate it lacks and a fresh approval is required.
                # Gate 5: re-prove the project-file excerpts NOW. An excerpt
                # invalidated since approval changes the attested bytes, so
                # the gate below sends the task back to approval rather than
                # ever sending a different block.
                self._deliver_project_files(session, task)
                open_stage, current = self._unsatisfied_gate(
                    session, task, connector, projected
                )
                if isinstance(open_stage, AgentRun):
                    return open_stage
                if open_stage is not None:
                    regate = self._require_regate(
                        session,
                        task,
                        stage=open_stage,
                        event_type="permission_attestation_required",
                        error_code=ErrorCode.STALE_GRANT,
                        message=(
                            "The approved attestation keeps diverging from the "
                            "execution-time state; refusing to run an external call."
                        ),
                        payload={"reason": "missing_or_stale_gate_attestation"},
                    )
                    if regate is not None:
                        return regate
                    continue

                # M5: make the attested write metadata durable BEFORE the
                # boundary, so an attempt that ends in doubt has something
                # authoritative to be diagnosed against. Fail closed: no
                # write boundary is crossed without it.
                unprepared = self._prepare_local_write(session, task, connector)
                if unprepared is not None:
                    return unprepared

                # H2: durably record the attempt (PREPARED) and atomically
                # claim single ownership (PREPARED -> IN_FLIGHT + one-shot grant
                # consumption) before crossing the connector boundary.
                attempt = self.memory.open_execution_attempt(
                    ExecutionAttempt(
                        session_id=session.id,
                        task_id=task.id,
                        connector=connector.manifest.name,
                        fingerprint=current.fingerprint,
                    )
                )
                if attempt.state is not AttemptState.PREPARED:
                    # Another owner raced ahead, or the attempt is in doubt.
                    return self._execution_in_doubt(session, task, attempt)
                one_shots, override = self._execution_one_shot_fingerprints(
                    session, task, connector, current, projected
                )
                # H3: the cap check and the reservation happen inside the same
                # transaction as the attempt CAS and the grant consumption, so
                # two concurrent metered tasks can never both clear the cap
                # against the same balance.
                claim = BillingClaim(
                    ledger_month=snapshot.month,
                    expected_exposure_nano_usd=snapshot.total_nano_usd,
                    reservation_nano_usd=reservation,
                    limit_nano_usd=self._limit_nano_usd(),
                    billing_class=task.estimate.billing_class,
                    gate_state=task.estimate.gate_state,
                    cost_override_fingerprint=override,
                )
                try:
                    outcome = self.memory.begin_execution(
                        attempt.id, session.id, task.id, one_shots, claim
                    )
                except BillingIntegrityError as exc:
                    # The storage boundary refused the claim structurally; it
                    # wrote nothing and the connector was never reached.
                    return self._billing_integrity_failure(session, task, str(exc))
                if outcome is ExecutionClaimOutcome.LEDGER_INVALID:
                    return self._billing_integrity_failure(
                        session, task, "ledger_state_invalid"
                    )
                if outcome is ExecutionClaimOutcome.BILLING_RECHECK_REQUIRED:
                    # The ledger moved after preflight or approval: no attempt
                    # was claimed, no grant consumed, no reservation created and
                    # the connector boundary was not crossed. Go back to cost
                    # preflight, which re-derives the exact current projection
                    # and issues a fresh cost request for it.
                    regate = self._require_regate(
                        session,
                        task,
                        stage=LoopStage.COST_PREFLIGHT,
                        event_type="billing_recheck_required",
                        error_code=ErrorCode.BILLING_INTEGRITY_FAILED,
                        message=(
                            "The monthly monetary exposure keeps changing between "
                            "approval and execution; refusing to run a paid call."
                        ),
                        payload={"reason": "ledger_exposure_changed"},
                    )
                    if regate is not None:
                        return regate
                    continue
                if outcome is not ExecutionClaimOutcome.CLAIMED:
                    # The atomic claim failed: another owner won, an
                    # authoritative cancellation/terminal decision won first, or
                    # a required one-shot grant is gone. Reload and report the
                    # authoritative state; never execute here.
                    fresh = self.memory.load_task(task.id)
                    if fresh is not None:
                        terminal = self._terminal_run(session, fresh)
                        if terminal is not None:
                            return terminal
                    return AgentRun(
                        RunStatus.FAILED,
                        session,
                        fresh or task,
                        error=StructuredError(
                            ErrorCode.EXECUTION_IN_PROGRESS,
                            "The execution claim could not be acquired; "
                            "not executing.",
                            retryable=True,
                        ),
                    )

                # Durable IN_FLIGHT plus a durable reservation are committed;
                # cross the connector boundary.
                task.status = TaskStatus.RUNNING
                unknowable_on_raise = (
                    current.side_effect.effect in _UNKNOWABLE_ON_RAISE_EFFECTS
                )
                # S2B. The claim is won and the reservation is committed, so
                # THIS invocation is the execution owner and the only actor
                # entitled to ask its own live operation to stop. The watcher
                # exists for exactly the span of the blocking call below and
                # is joined before any lifecycle work resumes; nothing it does
                # is persisted, and nothing downstream reads its outcome.
                stop_watcher = _LiveStopWatcher(
                    self.memory, session.id, task.id, connector
                )
                stop_watcher.start()
                # The call, and NOTHING else. The exception is captured rather
                # than handled here: handling it would mean marking an attempt
                # UNKNOWN - a lifecycle write - while the watcher could still
                # be inside a connector stop. Everything waits for the barrier
                # in the finally below.
                execute_error: Exception | None = None
                try:
                    result = connector.execute(task, session)
                except Exception as exc:  # noqa: BLE001 - connector boundary
                    execute_error = exc
                finally:
                    # THE BARRIER. Authority is revoked and any in-flight
                    # connector stop has finished before one byte of lifecycle
                    # state is touched.
                    stop_watcher.stop()
                if execute_error is not None:
                    exc = execute_error
                    if unknowable_on_raise:
                        # The outcome is unknowable after a raise: mark the
                        # attempt non-replayable rather than inventing a clean
                        # failure that could be safely retried. The
                        # reservation stays active, so the money the call may
                        # already have spent keeps counting as exposure.
                        self.memory.mark_execution_unknown(attempt.id)
                        return self._execution_in_doubt(
                            session,
                            task,
                            self.memory.latest_execution_attempt(task.id),
                        )
                    # H4-E: the exception object never reaches storage. Its
                    # message is normalized into the safe diagnostic contract
                    # once and reused, so the summary and the error carry the
                    # same bounded, credential- and path-scrubbed text.
                    failure = diagnostic_from_exception(
                        ErrorCode.CONNECTOR_FAILED,
                        exc,
                        retryable=True,
                        stage=LoopStage.EXECUTE,
                    )
                    result = ToolResult(
                        outcome=OutcomeStatus.ERROR,
                        summary=failure.message,
                        error=failure,
                        usage=UsageRecord(
                            connector=connector.manifest.name,
                            billing_class=task.estimate.billing_class,
                            # An unbilled route cannot have spent money, so the
                            # monetary state is known even though the call
                            # failed. A metered route stays UNKNOWN and fails
                            # closed with its reservation retained.
                            monetary_state=(
                                MonetaryState.NOT_APPLICABLE
                                if task.estimate.billing_class
                                in (
                                    BillingClass.SUBSCRIPTION_INCLUDED,
                                    BillingClass.NO_ADDITIONAL_CHARGE,
                                )
                                else MonetaryState.UNKNOWN
                            ),
                            billing_evidence=task.estimate.billing_evidence,
                        ),
                    )
                # M3: the typed local-read snapshot is lifted off the result
                # HERE, before ``_sanitize_result`` reduces ``data`` to
                # ``next_step``. Deliberately non-raising, exactly like
                # ``_coerced_verification``: this runs after the connector
                # boundary and before H3 reconciliation, so a malformed
                # snapshot is discarded rather than raised. The connector's
                # own verifier then fails the task closed at VERIFY, with the
                # reservation already reconciled.
                self._bind_local_read(task, connector, result)
                # M5: the same lift, for the same reason and at the same
                # point - before ``_sanitize_result`` reduces ``data``.
                self._bind_local_write(task, connector, result)
                # M6: the third lift, same point, same reason. This one is
                # what stops an external model's answer from being reduced to
                # the H4 diagnostic summary before the user ever sees it.
                self._bind_model_answer(task, connector, result)
                # GitHub v1: the fourth lift, same point, same reason. It is
                # what stops the read's answer from being reduced to the H4
                # diagnostic summary before the operator ever sees it.
                self._bind_external_read(task, connector, result)
                # H4: connector-authored free-form text is bounded and
                # scrubbed before it can become persisted task, decision or
                # audit state. It never touches approval, billing, execution or
                # progress authority.
                self._sanitize_result(result)
                # H2-H/H3: usage is reconciled first, so a crash before the
                # atomic conclusion leaves the attempt IN_FLIGHT
                # (non-replayable) with the authoritative usage preserved. The
                # connector's own billing class, id and timestamp are never
                # ledger authority: the route bound into the claim is.
                reconciled = self._reconcile_usage(
                    session, task, connector, attempt.id, result
                )
                if isinstance(reconciled, AgentRun):
                    return reconciled
                task.result_snapshot = self._result_to_dict(result)

                # H2-F: reload authoritative cancellation before committing a
                # terminal COMPLETED/FAILED. A stale result never overwrites an
                # authoritative cancellation, while the usage recorded above
                # stays durably accounted.
                fresh = self.memory.load_task(task.id)
                cancelled = result.outcome is OutcomeStatus.CANCELLED or (
                    fresh is not None
                    and (
                        fresh.cancellation_requested
                        or fresh.status
                        in (TaskStatus.CANCEL_REQUESTED, TaskStatus.CANCELLED)
                    )
                )
                if cancelled:
                    return self._finalize_cancelled(session, task, attempt.id, result)
                overspend = self._overspend_failure(task, result)
                if overspend is not None:
                    # The full actual cost is already recorded and reconciled;
                    # only the task fails. Later metered work therefore observes
                    # the real exposure this call created.
                    return self._fail_execution(
                        session, task, attempt.id, result, overspend
                    )
                if not result.ok:
                    error = result.error or StructuredError(
                        ErrorCode.CONNECTOR_FAILED, result.summary
                    )
                    return self._fail_execution(
                        session, task, attempt.id, result, error
                    )
                mark_stage_completed(task, LoopStage.EXECUTE)
                task.status = TaskStatus.VERIFYING
                task.stage = LoopStage.VERIFY
                outcome = self.memory.conclude_execution(
                    session, task, attempt.id, "execution_completed", {}
                )
                if outcome == "cancelled":
                    return self._finalize_cancelled(session, task, attempt.id, result)
                if outcome == "lost":
                    return self._execution_in_doubt(
                        session, task, self.memory.latest_execution_attempt(task.id)
                    )
                continue

            if task.stage is LoopStage.VERIFY:
                result = self._result_from_dict(task.result_snapshot)
                if result is None:
                    return self._terminal_failure(
                        session,
                        task,
                        StructuredError(
                            ErrorCode.VERIFICATION_FAILED,
                            "Execution result is missing at verification checkpoint.",
                        ),
                    )
                try:
                    # H4-C: invoking the verifier and validating what it
                    # returned are ONE narrow boundary. Validation happens
                    # before any field-specific access, so a malformed return
                    # value (None, a dict, a raw-string status, malformed
                    # evidence) fails deterministically here instead of raising
                    # an AttributeError that would strand the task at VERIFY
                    # with a FINISHED attempt and invite a re-verify on restart.
                    verification = self._validated_verification(
                        self.verifier.verify(task, result, session)
                        if self.verifier is not None
                        else connector.verify(task, result, session)
                    )
                except Exception as exc:  # noqa: BLE001 - stage boundary
                    # H2/H3 already own the execution journal and the ledger by
                    # this point; a verifier fault only fails verification. The
                    # attempt stays FINISHED, the connector is never re-run and
                    # the reconciled usage/reservation is untouched.
                    return self._stage_failure(
                        session,
                        task,
                        LoopStage.VERIFY,
                        ErrorCode.VERIFICATION_FAILED,
                        exc,
                        result=result,
                    )
                result.verification = verification
                task.result_snapshot = self._result_to_dict(result)
                if not verification.passed:
                    return self._terminal_failure(
                        session,
                        task,
                        StructuredError(
                            ErrorCode.VERIFICATION_FAILED,
                            "Result could not be verified with explicit evidence.",
                            details=verification.to_dict(),
                        ),
                        result,
                    )
                mark_stage_completed(task, LoopStage.VERIFY)
                task.stage = LoopStage.PRESENT
                self._checkpoint(
                    session,
                    task,
                    "verification_passed",
                    verification.to_dict(),
                )
                continue

            if task.stage is LoopStage.PRESENT:
                result = self._result_from_dict(task.result_snapshot)
                if result is None:
                    return self._terminal_failure(
                        session,
                        task,
                        StructuredError(ErrorCode.CONNECTOR_FAILED, "Missing result"),
                    )
                # Only an actual string survives, bounded and credential-safe;
                # arbitrary connector data is never stringified into session
                # state.
                session.next_step = normalize_session_next_step(
                    result.data.get("next_step")
                )
                mark_stage_completed(task, LoopStage.PRESENT)
                task.stage = LoopStage.PERSIST
                self._checkpoint(
                    session,
                    task,
                    "result_presented",
                    {
                        "summary": sanitize_diagnostic_text(result.summary),
                        "next_step": session.next_step,
                    },
                )
                continue

            if task.stage is LoopStage.PERSIST:
                result = self._result_from_dict(task.result_snapshot)
                if result is None:
                    return self._terminal_failure(
                        session,
                        task,
                        StructuredError(ErrorCode.CONNECTOR_FAILED, "Missing result"),
                    )
                # SKLEARN: the offer rides on the task while it can still be
                # written, before the terminal write below.
                self._skill_learn_task(session, task)
                # PERSIST succeeded; COMPLETED is the terminal state, not an
                # executed work stage, and is never recorded as completed.
                mark_stage_completed(task, LoopStage.PERSIST)
                clear_issues(task, *ProgressIssueKind)
                task.status = TaskStatus.COMPLETED
                task.stage = LoopStage.COMPLETED
                session.active_task_id = None
                # M3: a local read records EVIDENCE, not a judgement. A
                # decision is trusted inherited history - later tasks in the
                # session retrieve it as context - so a read that merely
                # observed a file has nothing to contribute and finalizes
                # with no decision at all. Not a blanked or sentinel record:
                # the row is never written, so nothing can be retrieved from
                # it and nothing has to be cleaned up afterwards. Everything
                # else about finalization is unchanged, and every other
                # capability still writes its decision exactly as before.
                decision = (
                    None
                    # M5 joins M3 here for the same reason: a write is an
                    # ACTION that produced evidence, not a judgement later
                    # work should inherit as trusted history. The row is
                    # never written, so retrieval has nothing to filter and
                    # nothing to clean up.
                    if task.capability
                    in (LOCAL_READ_CAPABILITY, LOCAL_WRITE_CAPABILITY)
                    else DecisionRecord(
                        session_id=session.id,
                        task_id=task.id,
                        summary=result.summary,
                        # Bounded and scrubbed: a decision record is the
                        # record future work inherits as trusted history.
                        rationale=sanitize_diagnostic_text(
                            f"Connector={connector.manifest.name}; "
                            f"verification={result.verification.method}; "
                            f"assumption={task.visible_assumption}"
                        ),
                        next_step=session.next_step,
                    )
                )
                # All-or-nothing with lifecycle authority: if a cancellation
                # already won the terminal transition, no decision, usage
                # rewrite, terminal event or session overwrite is persisted and
                # the authoritative state is reported instead of a phantom
                # COMPLETED built on this stale task.
                try:
                    finalized = self.memory.finalize_task(
                        session,
                        task,
                        decision,
                        result.usage,
                        "task_completed",
                        {
                            "summary": sanitize_diagnostic_text(result.summary),
                            "next_step": session.next_step,
                        },
                    )
                except BillingIntegrityError as exc:
                    # A tampered/legacy snapshot whose restored usage cannot be
                    # written must not raise out of resume: it becomes the same
                    # deterministic terminal failure as any other stage fault,
                    # with no decision and no completion event.
                    return self._stage_failure(
                        session,
                        task,
                        LoopStage.PERSIST,
                        ErrorCode.BILLING_INTEGRITY_FAILED,
                        exc,
                        result=result,
                    )
                if not finalized:
                    return self._authoritative_run(session, task)
                return AgentRun(RunStatus.COMPLETED, session, task, result=result)

            if task.stage is LoopStage.COMPLETED:
                return AgentRun(
                    RunStatus.COMPLETED,
                    session,
                    task,
                    result=self._result_from_dict(task.result_snapshot),
                )
            if task.stage is LoopStage.CANCELLED:
                return AgentRun(RunStatus.CANCELLED, session, task)
            return self._terminal_failure(
                session,
                task,
                StructuredError(
                    ErrorCode.INVALID_TASK, f"Unsupported loop stage: {task.stage.value}"
                ),
            )

    # -- H3: monetary exposure, reservation and usage reconciliation --------

    def _limit_nano_usd(self) -> int:
        """The fixed monthly hard limit as exact integer nano-USD."""
        return nano_usd(self.settings.monthly_hard_limit_usd, "monthly_hard_limit_usd")

    def _reservation_nano_usd(self, task: Task) -> int:
        """Money this execution may add to the monthly ledger, in nano-USD.

        Only a genuinely metered route reserves anything; a subscription or
        no-additional-charge route reserves exactly zero and still gets its
        zero-valued attempt billing record for route/idempotency binding.
        """
        if task.estimate.billing_class is not BillingClass.METERED_MONETARY:
            return 0
        return nano_usd(validated_metered_maximum(task.estimate.maximum_usd))

    def _ledger_exposure(
        self, session: SessionState, task: Task
    ) -> tuple[LedgerSnapshot, int] | AgentRun:
        """The authoritative snapshot plus this task's reservation, or a
        terminal failure when either cannot be established."""
        try:
            reservation = self._reservation_nano_usd(task)
        except BillingIntegrityError as exc:
            return self._billing_integrity_failure(session, task, str(exc))
        snapshot = self.memory.ledger_snapshot()
        if not snapshot.valid:
            return self._billing_integrity_failure(
                session, task, f"ledger_invalid:{snapshot.reason}"
            )
        return snapshot, reservation

    def _billing_integrity_failure(
        self, session: SessionState, task: Task, reason: str
    ) -> AgentRun:
        """Fail a task closed on a monetary/ledger integrity violation.

        ``reason`` is a short non-secret rule tag; no connector telemetry,
        payload or credential material is ever carried into the audit trail.
        """
        return self._terminal_failure(
            session,
            task,
            StructuredError(
                ErrorCode.BILLING_INTEGRITY_FAILED,
                "Monetary integrity could not be established; refusing to "
                "record or continue this execution.",
                details={"reason": reason[:BILLING_REASON_MAX_CHARS]},
            ),
        )

    def _fail_execution(
        self,
        session: SessionState,
        task: Task,
        attempt_id: str,
        result: ToolResult,
        error: StructuredError,
    ) -> AgentRun:
        """Conclude a claimed attempt as a terminal task failure.

        Never reaches VERIFY/PRESENT, so no decision record and no
        ``task_completed`` event can be persisted for it.
        """
        task.status = TaskStatus.FAILED
        task.stage = LoopStage.FAILED
        session.active_task_id = None
        set_issue(task, ProgressIssueKind.FAILURE, error.code, error.retryable)
        outcome = self.memory.conclude_execution(
            session, task, attempt_id, "task_failed", error.to_dict()
        )
        if outcome == "cancelled":
            return self._finalize_cancelled(session, task, attempt_id, result)
        if outcome == "lost":
            return self._execution_in_doubt(
                session, task, self.memory.latest_execution_attempt(task.id)
            )
        return AgentRun(RunStatus.FAILED, session, task, result=result, error=error)

    def _overspend_failure(
        self, task: Task, result: ToolResult
    ) -> StructuredError | None:
        """Whether a valid measured actual exceeded the approved maximum.

        The full amount is already recorded and reconciled; the task still
        fails, so an execution that outran its approval can never present a
        completed decision.
        """
        if task.estimate.billing_class is not BillingClass.METERED_MONETARY:
            return None
        actual = result.usage.monetary_cost_usd
        if actual is None:
            return None
        try:
            measured = validated_measured_cost(actual)
            approved = validated_metered_maximum(task.estimate.maximum_usd)
        except BillingIntegrityError as exc:
            return StructuredError(
                ErrorCode.BILLING_INTEGRITY_FAILED,
                "The measured cost of this execution could not be validated.",
                details={"reason": str(exc)[:BILLING_REASON_MAX_CHARS]},
            )
        if measured <= approved:
            return None
        return StructuredError(
            ErrorCode.BILLING_INTEGRITY_FAILED,
            "The measured cost of this execution exceeded the approved "
            "maximum; the full amount was recorded and the task failed.",
            details={
                "reason": "actual_above_approved_maximum",
                "approved_maximum_usd": format_usd(approved),
                "measured_usd": format_usd(measured),
            },
        )

    def _reconcile_usage(
        self,
        session: SessionState,
        task: Task,
        connector: BaseConnector,
        attempt_id: str,
        result: ToolResult,
    ) -> AgentRun | None:
        """Bind the connector result to the attempt's authoritative reservation.

        The execution-time route bound into the claim is the authority; the
        connector's reported classification, monetary state, usage id and
        timestamp are telemetry only and can never downgrade, replace or
        backdate it. On any mismatch the reservation is retained as unresolved
        exposure and the task fails closed.
        """
        route = task.estimate.billing_class
        try:
            reconciliation = self._build_reconciliation(
                session, task, connector, attempt_id, result, route
            )
        except BillingIntegrityError as exc:
            return self._unresolved_billing_failure(
                session, task, attempt_id, result, str(exc)
            )
        outcome = self.memory.reconcile_usage(reconciliation)
        if not outcome.ok or outcome.usage is None:
            return self._unresolved_billing_failure(
                session,
                task,
                attempt_id,
                result,
                outcome.reason or outcome.outcome.value,
            )
        # The persisted authoritative record replaces whatever the connector
        # reported, so presentation, the result snapshot and the terminal
        # finalization all describe the row that actually entered the ledger.
        result.usage = outcome.usage
        return None

    @staticmethod
    def _build_reconciliation(
        session: SessionState,
        task: Task,
        connector: BaseConnector,
        attempt_id: str,
        result: ToolResult,
        route: BillingClass,
    ) -> BillingReconciliation:
        """Bind connector telemetry to the authoritative execution-time route.

        The connector is an *observer* here, never an authority. Its reported
        billing class may confirm the route but can never downgrade, upgrade or
        replace it; its class/state/money combination must satisfy the exact
        matrix for the authoritative route; and its connector name, call count
        and evidence string are discarded in favour of the selected connector
        manifest, the single claimed execution and the execution-time estimate.
        Anything else fails closed before a single ledger row is written.
        """
        usage = result.usage
        # Exact runtime enums: an externally constructed record carrying raw
        # strings fails as billing integrity, not as an attribute error.
        reported_class = require_billing_class(usage.billing_class)
        reported_state = require_monetary_state(usage.monetary_state)
        if reported_class is not BillingClass.UNKNOWN and reported_class is not route:
            # UNKNOWN means "the connector reported no route"; any other value
            # that disagrees with the attested execution route is a downgrade
            # or upgrade attempt and is refused.
            raise BillingIntegrityError("connector route contradicts the claim")
        if route is BillingClass.METERED_MONETARY:
            if reported_state is not MonetaryState.MEASURED:
                raise BillingIntegrityError("metered actual is not measured")
            if usage.monetary_cost_usd is None:
                # A provider "reference" figure can never stand in for a
                # measured metered cost.
                raise BillingIntegrityError("metered actual is missing an amount")
            actual_nano: int | None = nano_usd(
                validated_measured_cost(usage.monetary_cost_usd)
            )
            monetary_state = MonetaryState.MEASURED
            reference: float | None = None
        elif route in (
            BillingClass.SUBSCRIPTION_INCLUDED,
            BillingClass.NO_ADDITIONAL_CHARGE,
        ):
            if reported_state is not MonetaryState.NOT_APPLICABLE:
                raise BillingIntegrityError("unbilled route is not not_applicable")
            if usage.monetary_cost_usd is not None:
                raise BillingIntegrityError("unbilled route reported a monetary amount")
            actual_nano = 0
            monetary_state = MonetaryState.NOT_APPLICABLE
            # A provider-reported USD equivalent for unbilled usage is kept as
            # reference telemetry only; a malformed one is simply dropped.
            reference = None
            if usage.reference_cost_usd is not None:
                try:
                    reference = float(
                        canonical_usd(usage.reference_cost_usd, "reference_cost_usd")
                    )
                except BillingIntegrityError:
                    reference = None
        else:
            raise BillingIntegrityError("unknown route cannot be reconciled")
        return BillingReconciliation(
            attempt_id=attempt_id,
            session_id=session.id,
            task_id=task.id,
            # Authoritative identity and evidence: the selected connector
            # manifest and the execution-time estimate, never the strings the
            # connector put in its own telemetry.
            connector=connector.manifest.name,
            billing_class=route,
            monetary_state=monetary_state,
            actual_nano_usd=actual_nano,
            reference_cost_usd=reference,
            provider=usage.provider,
            model=usage.model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            estimated_cost_usd=float(
                canonical_usd(task.estimate.monetary_maximum_usd, "estimated_cost_usd")
            ),
            billing_evidence=task.estimate.billing_evidence,
        )

    def _unresolved_billing_failure(
        self,
        session: SessionState,
        task: Task,
        attempt_id: str,
        result: ToolResult,
        reason: str,
    ) -> AgentRun:
        """Retain the reservation and fail the task closed.

        The exposure stays part of the monthly position until valid
        reconciliation or explicit future recovery; H3 releases nothing
        automatically.
        """
        self.memory.mark_reservation_unresolved(attempt_id)
        error = StructuredError(
            ErrorCode.BILLING_INTEGRITY_FAILED,
            "The execution result could not be reconciled with its authoritative "
            "billing route; the reserved exposure was retained.",
            details={"reason": reason[:BILLING_REASON_MAX_CHARS]},
        )
        task.result_snapshot = self._result_to_dict(result)
        return self._fail_execution(session, task, attempt_id, result, error)

    # -- H4: persisted diagnostic hygiene ----------------------------------

    def _stage_failure(
        self,
        session: SessionState,
        task: Task,
        stage: LoopStage,
        code: ErrorCode,
        exc: BaseException,
        *,
        retryable: bool = False,
        result: ToolResult | None = None,
    ) -> AgentRun:
        """Normalize one stage-boundary exception into deterministic state.

        Narrow by construction: each call site wraps exactly one boundary call,
        so a lifecycle bug elsewhere still surfaces instead of being swallowed.
        The task reaches a terminal failure with a safe typed diagnostic, and
        because that state is terminal a restart reports it rather than
        retrying the same malformed input forever.

        H2 attempt authority is untouched: this helper is never used where an
        execution claim is in doubt, so ``UNKNOWN_OUTCOME`` keeps its own
        meaning and is never reinterpreted as an ordinary diagnostic failure.
        """
        return self._terminal_failure(
            session,
            task,
            diagnostic_from_exception(code, exc, retryable=retryable, stage=stage),
            result,
        )

    @staticmethod
    def _validated_retrieved_context(value: Any) -> RetrievedContext:
        """Require exactly the typed retrieval snapshot the contract declares.

        Validated *recursively* and before any field access, so a ``None``, a
        dict, a raw string, or an exact ``RetrievedMemoryItem`` whose ``kind``
        or ``classification`` is a raw string becomes a deterministic boundary
        failure here instead of an ``AttributeError`` raised later by
        ``to_dict``, when the task has already accepted the snapshot and the
        checkpoint is being serialized outside this boundary.

        The result/item/count/character ceilings are the same hard retrieval
        contract ``build_retrieved_context`` enforces: a snapshot claiming more
        items or more characters than retrieval can ever produce is tampered
        data, not a wider window.
        """
        if type(value) is not RetrievedContext:
            raise TypeError("retrieval did not return a RetrievedContext")
        _exact_type(value.items, tuple, "retrieved context items")
        if len(value.items) > RETRIEVAL_MAX_ITEMS:
            raise TypeError("retrieved context exceeds the hard result ceiling")
        for item in value.items:
            _validated_retrieved_item(item)
        _exact_count(value.candidate_count, "retrieved context candidate count")
        _exact_count(
            value.character_count,
            "retrieved context character count",
            cap=RETRIEVAL_MAX_CHARACTERS,
        )
        _exact_flag(value.truncated, "retrieved context truncated flag")
        return value

    @staticmethod
    def _validated_local_read(value: Any) -> LocalReadSnapshot:
        """Require exactly the typed local-read snapshot, before any field use.

        The same H4-C boundary as retrieval, for the same reason: this object
        crosses the connector boundary and is then serialized into task JSON
        outside the try block, so a malformed field must fail here rather than
        raise while a checkpoint is being written.

        P1-5: the structural contract itself is NOT restated here. There is
        exactly one - ``local_read_snapshot_refusal`` in ``jarvis.contracts`` -
        and the load boundary, this execution boundary, the public envelope
        and the Claude egress boundary all call that same function, so four
        subtly different validators cannot drift apart. This method only
        turns its refusal into the ``TypeError`` this stage boundary expects.

        ``classification`` is validated as an exact enum by that contract and
        is then *replaced* by the caller from trusted authority (the reading
        task's scope, or the SOURCE TASK's scope on the cross-task hop), so
        nothing a connector or a persisted row puts in it carries authority.
        """
        reason = local_read_snapshot_refusal(value)
        if reason is not None:
            raise TypeError(f"local read snapshot is invalid: {reason}")
        return value

    @staticmethod
    def _validated_model_answer(value: Any) -> ModelAnswer:
        """Require exactly the typed model answer, before any field use.

        The structural contract is NOT restated here. There is exactly one -
        ``model_answer_refusal`` in ``jarvis.contracts`` - and the load
        boundary, this execution boundary, the connector's verifier and the
        public envelope all call that same function, so four subtly different
        validators cannot drift apart. This method only turns its refusal into
        the ``TypeError`` the binding boundary expects.

        The exact-type check inside that contract is load-bearing rather than
        decorative: this object crosses the connector boundary and is then
        serialized into task JSON, so anything that merely resembles a
        ``ModelAnswer`` must fail here rather than while a checkpoint is
        being written.
        """
        reason = model_answer_refusal(value)
        if reason is not None:
            raise TypeError(f"model answer is invalid: {reason}")
        return value

    @staticmethod
    def _validated_availability(value: Any) -> Availability:
        """Require exactly the typed availability the connector contract declares."""
        if type(value) is not Availability:
            raise TypeError("availability probe did not return an Availability")
        if not isinstance(value.available, bool):
            raise TypeError("availability flag is not a boolean")
        if not isinstance(value.reason, str):
            raise TypeError("availability reason is not a string")
        return value

    @staticmethod
    def _validated_permission_request(value: Any) -> PermissionRequest:
        """Require exactly the typed permission request, recursively.

        Every enum, scope, preview and attestation field is checked before use,
        so a malformed request can never reach fingerprinting, be persisted as
        a pending approval row, be displayed for approval, or authorize
        execution. An outer type check alone is not enough: an exact
        ``OutboundDataPreview`` carrying ``data_classification="internal"``
        passes it and then raises ``AttributeError`` on ``.value`` during
        fingerprint or display serialization - outside this boundary, after a
        pending approval would already exist.
        """
        if type(value) is not PermissionRequest:
            raise TypeError("connector did not return a PermissionRequest")
        _exact_text(value.task_id, "permission request task id")
        _exact_text(value.session_id, "permission request session id")
        _validated_scope(value.scope, "permission request scope")
        _exact_type(value.risk_level, RiskLevel, "permission request risk level")
        _validated_side_effect(value.side_effect, "permission request side effect")
        _exact_text(value.reason, "permission request reason")
        if not isinstance(value.id, str) or not value.id:
            raise TypeError("permission request has no issuance identity")
        if not isinstance(value.expires_at, str) or not value.expires_at:
            raise TypeError("permission request has no expiry")
        if value.attestation is not None:
            _validated_attestation(value.attestation)
        if value.outbound_preview is not None:
            _validated_outbound_preview(value.outbound_preview)
        return value

    @staticmethod
    def _validated_verification(record: Any) -> VerificationRecord:
        """Validate a verifier return value, then bound and scrub it.

        Every structural check happens before any field-specific access, so a
        malformed value can never reach an attribute lookup: the object must be
        exactly a ``VerificationRecord``, its status exactly a
        ``VerificationStatus`` member (a raw string or a foreign enum is not
        equivalent), its method a string, and its evidence a sequence of
        strings. Anything else raises, and the caller's stage boundary turns
        that into a deterministic terminal verification failure.
        """
        if type(record) is not VerificationRecord:
            raise TypeError("verifier did not return a VerificationRecord")
        if type(record.status) is not VerificationStatus:
            raise TypeError("verification status is not a VerificationStatus")
        if not isinstance(record.method, str):
            raise TypeError("verification method is not a string")
        evidence = record.evidence
        if not isinstance(evidence, (tuple, list)):
            raise TypeError("verification evidence is not a sequence")
        if not all(isinstance(item, str) for item in evidence):
            raise TypeError("verification evidence is not a sequence of strings")
        return VerificationRecord(
            status=record.status,
            method=sanitize_diagnostic_text(record.method, DIAGNOSTIC_DETAIL_MAX_CHARS),
            evidence=tuple(
                sanitize_diagnostic_text(item, DIAGNOSTIC_DETAIL_MAX_CHARS)
                for item in evidence[:VERIFICATION_MAX_EVIDENCE]
            ),
        )

    @classmethod
    def _coerced_verification(cls, record: Any) -> VerificationRecord:
        """Total variant used where raising would strand lifecycle state.

        A connector may attach a verification record to its own ``ToolResult``;
        that is not the authoritative verification, which happens at VERIFY. A
        malformed one is discarded rather than raised, because this runs after
        the connector boundary was crossed and before H3 reconciliation, where
        an exception would leave the execution in doubt.
        """
        try:
            return cls._validated_verification(record)
        except Exception:  # noqa: BLE001 - discard, never strand the lifecycle
            return VerificationRecord()

    @classmethod
    def _sanitize_result(cls, result: ToolResult) -> None:
        """Bound and scrub connector-authored free-form result text in place.

        The summary becomes persisted task state, a decision record and audit
        events; ``data`` is reduced to the single key the loop consumes, so an
        arbitrary connector blob never becomes trusted history.
        """
        result.summary = sanitize_diagnostic_text(result.summary)
        raw = result.data if isinstance(result.data, dict) else {}
        result.data = {
            key: sanitize_diagnostic_text(raw[key])
            for key in ("next_step",)
            # Only an actual string survives; arbitrary connector data is never
            # stringified into persisted or session state.
            if isinstance(raw.get(key), str)
        }
        result.verification = cls._coerced_verification(result.verification)

    def _billing_preflight_is_current(self, task: Task) -> bool:
        """Whether this exact estimate is the one that cleared cost preflight."""
        recorded = task.preferences.get(BILLING_PREFLIGHT_KEY)
        return bool(recorded) and recorded == task.estimate.gate_state

    def _require_billing_preflight(
        self, session: SessionState, task: Task
    ) -> AgentRun | None:
        """Send a task back through monetary preflight, with a loop bound."""
        # Approvals were granted against the superseded policy inputs; the
        # gate attestations no longer match, so every applicable monetary
        # gate is re-evaluated from scratch.
        stale = task.preferences.pop(BILLING_PREFLIGHT_KEY, None)
        return self._require_regate(
            session,
            task,
            stage=LoopStage.COST_PREFLIGHT,
            event_type="billing_preflight_required",
            error_code=ErrorCode.BILLING_ROUTE_UNKNOWN,
            message=(
                "The billing route keeps changing between preflight and "
                "execution; refusing to run an external call."
            ),
            payload={
                "reason": "stale_or_missing_billing_preflight",
                "previous_fingerprint": stale,
                "current_fingerprint": task.estimate.gate_state,
            },
        )

    def _require_regate(
        self,
        session: SessionState,
        task: Task,
        *,
        stage: LoopStage,
        event_type: str,
        error_code: ErrorCode,
        message: str,
        payload: dict[str, Any],
    ) -> AgentRun | None:
        """Send a task from EXECUTE back to a gate stage, with a loop bound."""
        repeats = int(task.preferences.get(BILLING_REPREFLIGHT_COUNT_KEY, 0)) + 1
        if repeats > BILLING_REPREFLIGHT_LIMIT:
            return self._terminal_failure(
                session,
                task,
                StructuredError(
                    error_code, message, details={"regate_attempts": repeats}
                ),
            )
        task.preferences[BILLING_REPREFLIGHT_COUNT_KEY] = repeats
        task.stage = stage
        task.status = TaskStatus.PENDING
        self._checkpoint(
            session, task, event_type, {**payload, "attempt": repeats}
        )
        return None

    def _attested_request(
        self,
        session: SessionState,
        task: Task,
        connector: BaseConnector,
        *,
        scope_override: ActionScope | None = None,
        reason: str | None = None,
    ) -> PermissionRequest | AgentRun:
        """Build the connector's request/attestation for the task as it is now.

        A connector that cannot attest the egress (SECRET classification, a
        local boundary it cannot honour, a conflicting side-effect profile)
        fails the task closed before any approval request can exist.
        """
        try:
            if reason is None:
                # M7: a handoff write names its source and the exact digest of
                # the frozen bytes in the approval reason. Derived from the
                # persisted target fields only - never from the source task -
                # so RISK_PERMISSION and EXECUTE derive byte-identical text,
                # and bound into the fingerprint through ``display_digest``.
                reason = self._handoff_reason(
                    task, connector
                ) or self._local_read_context_reason(task, connector)
            return self._authoritative_request(
                task,
                session,
                connector,
                self._validated_permission_request(
                    connector.permission_request(
                        task,
                        session.id,
                        self.settings.approval_ttl_minutes,
                        scope_override=scope_override,
                        reason=reason,
                    )
                ),
                scope_override,
            )
        except AttestationError as exc:
            return self._terminal_failure(
                session, task, diagnostic_from_exception(exc.code, exc)
            )
        except Exception as exc:  # noqa: BLE001 - stage boundary
            # A connector that cannot build its attestation at all is refused
            # exactly like one that declines to attest.
            return self._stage_failure(
                session,
                task,
                LoopStage.RISK_PERMISSION,
                ErrorCode.EGRESS_REFUSED,
                exc,
            )

    def _stale_folder_rejection(
        self,
        session: SessionState,
        task: Task,
        connector: BaseConnector,
        grant: PermissionGrant | None,
    ) -> PermissionRequest | AgentRun | None:
        """V21K3: the person's REJECT of a K3 card whose proposal changed
        since the card (they made the folder themselves, renamed or linked the
        project) ends REJECTED, not FAILED.

        Only for a rejection grant, only for the K3 connector and only when
        the connector's own freshness check is what refuses: then the request
        the person decided on is the PERSISTED pending one. Every other check
        still runs on it here (``_authoritative_request``: registry identity,
        destination policy, task/session binding, scope, floor, attestation)
        and in ``_handle_approval`` (the grant's request id, task, session and
        fingerprint). Skipping the creation-eligibility check cannot create
        anything: a rejection never executes. ``None`` means the ordinary path.
        """
        if (
            grant is None
            or grant.approved
            or connector.manifest.name != PROJECT_FOLDER_CONNECTOR
        ):
            return None
        try:
            connector.canonical_outbound(task)
        except AttestationError:
            pass
        except Exception:  # noqa: BLE001 - the ordinary path fails it closed
            return None
        else:
            return None
        pending = self.memory.load_pending_approval(task.id, session.id)
        if pending is None or is_expired(pending.expires_at):
            return None
        try:
            return self._authoritative_request(
                task,
                session,
                connector,
                self._validated_permission_request(pending),
                None,
            )
        except AttestationError as exc:
            return self._terminal_failure(
                session, task, diagnostic_from_exception(exc.code, exc)
            )
        except Exception as exc:  # noqa: BLE001 - refused like _attested_request
            return self._stage_failure(
                session, task, LoopStage.RISK_PERMISSION, ErrorCode.EGRESS_REFUSED, exc
            )

    def _destination_policy_refusal(
        self,
        task: Task,
        connector: BaseConnector,
        scope: ActionScope,
        floor: SideEffectProfile,
    ) -> None:
        """Core's own decision on capability + connector + canonical destination.

        The connector is asked for nothing here. Every input is either Core's
        (the registry, the destination policy) or already-validated task
        state, so a connector cannot expand what it is allowed to reach by
        declaring, returning or canonicalizing anything.

        Three closed questions, each fail-closed and each about something a
        persisted or tampered task could otherwise slip past the gate:

        connector   the object about to execute must BE the one this build
                    registered under the manifest name the scope carries. A
                    connector that never entered the registry, or one whose
                    manifest now claims another connector's name, is refused
                    rather than allowed to inherit that name's policy.
        capability  the registered connector must still serve the task's
                    capability. ``PLAN`` recorded the selection; nothing
                    afterwards re-asked it, so a capability changed in
                    storage after the selection is refused here.
        destination the EXACT (connector, capability, canonical destination)
                    tuple must be a row of this build's Core-owned policy.
                    Global destination membership, a manifest declaration and
                    a truthful ``can_handle`` are each necessary and none of
                    them is sufficient: a connector authorized for one
                    destination is refused for another the same registry
                    knows. Unknown fails closed; there is no wildcard row.
        """

        def refuse(detail: str) -> None:
            raise AttestationError(
                ErrorCode.EGRESS_REFUSED,
                f"Core destination policy refuses this action: {detail}.",
            )

        # By the connector's OWN manifest name, which is the registration key.
        # ``scope.connector`` is the normalized (case-folded) spelling of that
        # same name, built by the caller from this manifest, so the scope
        # binding is already established and this asks the other half: that
        # the name really belongs to this object in this build's registry.
        try:
            registered = self.registry.get(connector.manifest.name)
        except Exception:  # noqa: BLE001 - an unknown connector is a refusal
            registered = None
        if registered is not connector:
            refuse("the executing connector is not registered under that name")
        if not connector.can_handle(task):
            refuse("the connector does not serve this task's capability")
        # The AUTHORIZATION, and the only thing that grants a destination:
        # exact membership of the Core-owned tuple. Validity of the canonical
        # destination is asked inside it and is deliberately a separate
        # question - a well-formed, globally registered destination is still
        # refused unless THIS connector is authorized for it with THIS
        # capability. The capability compared here is the task's own, the same
        # value ``can_handle`` was just asked about, and the connector name is
        # the registration key proven above.
        reason = connector_destination_refusal(
            self.destination_policy,
            connector=connector.manifest.name,
            capability=task.capability,
            destination=scope.destination,
            egress=floor.effect is SideEffect.EXTERNAL_EGRESS,
        )
        if reason is not None:
            refuse(reason)
        # Deliberately AFTER the tuple: the exact grant is necessary and it is
        # not sufficient. A build authorized for this repository still has to
        # be acting as the account Core expects.
        reason = self._github_identity_refusal(connector, scope)
        if reason is not None:
            refuse(reason)
        reason = self._gmail_identity_refusal(connector, scope)
        if reason is not None:
            refuse(reason)

    def _github_identity_refusal(
        self, connector: BaseConnector, scope: ActionScope
    ) -> str | None:
        """Why the connector is not acting as the identity CORE expects.

        Asked only of a repository destination, and asked of Core's own
        composition state. The asymmetry is the whole point:

        expected  ``self.github_identity`` - established at construction by
                  the build, validated there, and unreachable from anything a
                  connector, a manifest, a ``can_handle``, a task, a model
                  answer or a request can influence.
        observed  whatever the connector reports about the local CLI session
                  it is about to use. It is an INPUT to a comparison. A
                  connector that reports the wrong account, or the right
                  account reached by a route Core does not recognize, is
                  refused - and it has no way to change what it is compared
                  against, so it cannot select the identity it is proving.

        ``None`` expected is a REFUSAL, not a waiver. A build that has
        established no GitHub identity must not fall back to believing
        whatever the connector says about itself; that fallback would be the
        self-attestation this exists to prevent. So this build - which ships
        no binding - cannot reach a repository at all, even with an exact
        destination grant.

        Nothing here reads a credential. The route is a NON-SECRET NAME, and
        the raw token never enters JARVIS.
        """
        if not is_github_destination(scope.destination):
            return None
        if self.github_identity is None:
            return (
                "this build owns no expected GitHub identity, so no "
                "connector-reported identity can be accepted"
            )
        observe = getattr(connector, "observed_github_identity", None)
        if not callable(observe):
            return "the connector reports no observable GitHub identity"
        try:
            observed = observe()
        except Exception:  # noqa: BLE001 - an unreportable identity is a refusal
            return "the connector could not report an observable GitHub identity"
        if type(observed) is not tuple or len(observed) != 2:
            return "the connector's reported GitHub identity is not a (principal, route) pair"
        return github_identity_refusal(
            self.github_identity,
            observed_principal=observed[0],
            observed_credential_route=observed[1],
        )

    def _gmail_identity_refusal(
        self, connector: BaseConnector, scope: ActionScope
    ) -> str | None:
        """Why the connector is not acting as the mailbox CORE expects.

        The Gmail twin of ``_github_identity_refusal``, asked only of a
        mailbox destination: ``self.gmail_identity`` is Core's composition
        state, the connector's report is an input to a comparison, and a
        build with no expected mailbox refuses every mailbox rather than
        believing a connector's account of itself. Nothing here reads a
        credential.
        """
        if not is_gmail_destination(scope.destination):
            return None
        if self.gmail_identity is None:
            return (
                "this build owns no expected Gmail identity, so no "
                "connector-reported identity can be accepted"
            )
        observe = getattr(connector, "observed_gmail_identity", None)
        if not callable(observe):
            return "the connector reports no observable Gmail identity"
        try:
            observed = observe()
        except Exception:  # noqa: BLE001 - an unreportable identity is a refusal
            return "the connector could not report an observable Gmail identity"
        if type(observed) is not tuple or len(observed) != 2:
            return "the connector's reported Gmail identity is not a (principal, route) pair"
        return gmail_identity_refusal(
            self.gmail_identity,
            observed_principal=observed[0],
            observed_credential_route=observed[1],
        )

    def _authoritative_request(
        self,
        task: Task,
        session: SessionState,
        connector: BaseConnector,
        request: PermissionRequest,
        scope_override: ActionScope | None,
    ) -> PermissionRequest:
        """Require the request to *be* the current authoritative security state.

        Exact field types are not a security property. A connector whose
        manifest declares HIGH / EXTERNAL_EGRESS can return a perfectly typed
        request whose top-level ``risk_level`` is LOW and whose
        ``side_effect`` is a reversible NONE - every field valid, every
        relationship false - and ``_requires_approval`` would then read those
        weakened values, auto-approve under SMART_AUTO and execute an
        unapproved external egress. So the floor is *recomputed here* from the
        connector manifest and the task, and the returned request is never
        allowed to establish it.

        Strengthening stays legal (that is what ``merge_side_effects`` and the
        risk ``max`` already mean); weakening or contradicting is refused, and
        a malformed request is never silently repaired into a strong one. The
        refusal is an ``AttestationError``, so it becomes the same
        deterministic ``EGRESS_REFUSED`` terminal failure as a connector that
        declines to attest - before any pending approval, ``approval_requested``
        event, grant or execution attempt can exist.
        """
        manifest = connector.manifest
        # The authoritative floor. Deliberately built from the manifest and the
        # task, not from ``connector.side_effects()``/``permission_request()``:
        # a connector must not be able to lower its own floor by overriding the
        # method that reports it. A conflicting pair raises out of
        # ``merge_side_effects`` and fails closed exactly like any other
        # unattestable egress.
        floor = merge_side_effects(manifest.default_side_effect, task.side_effect)
        floor_risk = max(task.risk_level, manifest.default_risk)
        base_scope = scope_override or task.scope
        expected_scope = ActionScope(
            action=base_scope.action,
            target=base_scope.target,
            connector=manifest.name,
            destination=base_scope.destination,
            data_classification=base_scope.data_classification,
        ).normalized()

        def refuse(detail: str) -> None:
            raise AttestationError(
                ErrorCode.EGRESS_REFUSED,
                f"Permission request does not match the authoritative "
                f"security state: {detail}.",
            )

        # -- Core-owned destination policy -----------------------------------
        # Asked FIRST, of Core's own recomputed state, and never of the
        # request: a connector cannot authorize a destination by returning
        # one, and a destination is never approved by string equality against
        # whatever the task, a chain declaration or a model answer asked for.
        # ``expected_scope`` is already canonical, so this decides on the very
        # spelling the fingerprint and the attestation will bind. It runs on
        # both paths through here - the approval gate and the pre-execution
        # re-gate - so an unregistered destination fails closed before any
        # pending request, grant, attempt or connector call can exist.
        self._destination_policy_refusal(task, connector, expected_scope, floor)

        # -- binding: this request is for this task in this session ----------
        if request.task_id != task.id or request.session_id != session.id:
            refuse("task/session binding")
        # -- scope: exactly the one the current state authorizes -------------
        # Covers connector, destination and data classification in one
        # comparison; a narrowed scope is not provably safe from free fields,
        # so equality is the fail-closed rule.
        if request.scope != expected_scope:
            refuse("scope")
        # -- floor: may be strengthened, never weakened ----------------------
        if request.risk_level < floor_risk:
            refuse("risk level below the connector/task floor")
        try:
            # Merging the floor into the request changes nothing exactly when
            # the request is already at or above it, so the canonical
            # non-weakenable policy is also the comparison. A pair that cannot
            # merge at all conflicts, which is a refusal too.
            strengthened = merge_side_effects(floor, request.side_effect)
        except AttestationError:
            strengthened = None
        if strengthened != request.side_effect:
            refuse("side effect below the connector/task floor")
        # -- attestation: attests exactly this request -----------------------
        attestation = request.attestation
        if attestation is None:
            refuse("missing egress attestation")
        if attestation.scope != request.scope:
            refuse("attestation scope")
        if attestation.risk_level != request.risk_level:
            refuse("attestation risk level")
        if attestation.side_effect != request.side_effect:
            refuse("attestation side effect")
        if (
            floor.effect is SideEffect.EXTERNAL_EGRESS
            and not attestation.outbound_digest
        ):
            # An external egress with nothing attested is not attestable; an
            # empty digest must never stand in for the bytes that leave.
            refuse("external egress without an outbound digest")
        # -- preview: describes the same egress the request authorizes -------
        preview = request.outbound_preview
        if preview is not None:
            # Core's canonicalizer, not the raw normalizer: a connector
            # preview must not be able to reach the approved destination
            # through a spelling normalization repairs into it.
            if canonical_destination(preview.destination) != request.scope.destination:
                refuse("preview destination")
            if preview.data_classification is not task.scope.data_classification:
                refuse("preview data classification")
        return request

    def _exact_pending_request(
        self, session: SessionState, task: Task, current: PermissionRequest
    ) -> PermissionRequest:
        """The persisted pending request, only if it attests exactly the
        current state; anything stale, expired or mutated is superseded by a
        freshly issued ``current`` with a new unique request id.

        Reuse keys on the semantic fingerprint (scope, attestation, gate state
        and approval display), never on the issuance id: the persisted request
        keeps its stable id when reused, but an expired or diverged one is
        replaced by ``current``, which carries a brand-new id so an old grant
        cannot authorize the re-issued request.
        """
        pending = self.memory.load_pending_approval(task.id, session.id)
        if (
            pending is not None
            and not is_expired(pending.expires_at)
            and pending.fingerprint == current.fingerprint
        ):
            return pending
        return current

    def _monetary_gates(
        self,
        session: SessionState,
        task: Task,
        connector: BaseConnector,
        projected: Decimal,
    ) -> list[tuple[str, PermissionRequest]] | AgentRun:
        """The monetary gates that apply right now, each as an attested
        request binding the gate, projection, limit and switch state.

        ``projected`` is exact canonical USD, so the gate identity a grant is
        bound to is never a binary float artefact and a grant approved for a
        lower projection can never match a higher one.
        """
        estimate = task.estimate
        limit = canonical_usd(
            self.settings.monthly_hard_limit_usd, "monthly_hard_limit_usd"
        )
        applicable: list[tuple[str, str]] = []
        if estimate.requires_paid_api and not self.settings.paid_api_enabled:
            applicable.append(
                (
                    PAID_API_GATE,
                    "This task would use a paid API while paid APIs are disabled.",
                )
            )
        if estimate.billing_class is BillingClass.METERED_MONETARY and projected > limit:
            applicable.append(
                (
                    COST_CAP_GATE,
                    f"Projected monthly cost {projected:.4f} USD exceeds the "
                    f"{limit:.2f} USD hard cap.",
                )
            )
        gates: list[tuple[str, PermissionRequest]] = []
        for gate, reason in applicable:
            cost_gate = "|".join(
                (
                    gate,
                    format_usd(projected),
                    format_usd(limit),
                    str(int(self.settings.paid_api_enabled)),
                )
            )
            request = self._cost_permission_request(
                task, session, connector, action=gate, reason=reason, cost_gate=cost_gate
            )
            if isinstance(request, AgentRun):
                return request
            gates.append((gate, request))
        return gates

    def _permission_satisfied(
        self, session: SessionState, request: PermissionRequest
    ) -> bool:
        """Whether the exact current request is policy-exempt, covered by a
        remembered scope grant, or backed by an approved grant record."""
        if not self._requires_approval(request):
            return True
        if self._remembered_permission_allowed(
            request
        ) and self.memory.has_remembered_scope_grant(
            session.id, request.scope_fingerprint
        ):
            return True
        return self.memory.has_approved_grant(
            session.id, request.task_id, request.fingerprint
        )

    def _unsatisfied_gate(
        self,
        session: SessionState,
        task: Task,
        connector: BaseConnector,
        projected: Decimal,
    ) -> tuple[LoopStage | AgentRun | None, PermissionRequest | None]:
        """Recompute every gate attestation right before execution.

        Returns ``(open_stage, current_request)``: the first gate stage lacking
        a valid consumed grant (or a terminal run, or ``None`` when execution
        is authorized), together with the current attested egress request whose
        fingerprint binds the execution attempt. ``projected`` is the exact
        exposure the same claim will be arbitrated against.
        """
        current = self._attested_request(session, task, connector)
        if isinstance(current, AgentRun):
            return current, None
        if not self._permission_satisfied(session, current):
            return LoopStage.RISK_PERMISSION, current
        gates = self._monetary_gates(session, task, connector, projected)
        if isinstance(gates, AgentRun):
            return gates, current
        for _, request in gates:
            if not self.memory.has_approved_grant(
                session.id, task.id, request.fingerprint
            ):
                return LoopStage.COST_PREFLIGHT, current
        return None, current

    def _execution_grant_fingerprint(
        self, session: SessionState, current: PermissionRequest
    ) -> str | None:
        """The base-permission one-shot grant fingerprint that must be consumed
        for this execution, or None when authorization is policy-exempt or
        backed by a reusable (remembered) session grant."""
        if not self._requires_approval(current):
            return None
        if self._remembered_permission_allowed(
            current
        ) and self.memory.has_remembered_scope_grant(
            session.id, current.scope_fingerprint
        ):
            return None
        return current.fingerprint

    def _execution_one_shot_fingerprints(
        self,
        session: SessionState,
        task: Task,
        connector: BaseConnector,
        current: PermissionRequest,
        projected: Decimal,
    ) -> tuple[list[str], str]:
        """Every non-reusable one-shot grant that authorized this execution
        opportunity: the base permission plus each applicable monetary gate
        (paid-API, monthly-cost-cap). They are consumed atomically, all or
        nothing, so a task cannot execute with any authorizing gate unconsumed.

        Also returns the exact cost-override fingerprint (or ``""``), which the
        claim transaction re-verifies against the projection it recomputes.
        """
        fingerprints: list[str] = []
        override = ""
        base = self._execution_grant_fingerprint(session, current)
        if base is not None:
            fingerprints.append(base)
        gates = self._monetary_gates(session, task, connector, projected)
        if not isinstance(gates, AgentRun):
            for gate, request in gates:
                fingerprints.append(request.fingerprint)
                if gate == COST_CAP_GATE:
                    override = request.fingerprint
        return fingerprints, override

    def _finalize_cancelled(
        self,
        session: SessionState,
        task: Task,
        attempt_id: str,
        result: ToolResult,
    ) -> AgentRun:
        """Commit an authoritative cancellation over a returned execution: a
        stale success/failure never becomes COMPLETED/FAILED (H2-F)."""
        task.status = TaskStatus.CANCELLED
        task.stage = LoopStage.CANCELLED
        session.active_task_id = None
        clear_issues(task, *ProgressIssueKind)
        outcome = self.memory.conclude_execution(
            session,
            task,
            attempt_id,
            "execution_cancelled",
            {},
            finalizing_cancellation=True,
        )
        if outcome != "finished":
            return self._execution_in_doubt(
                session, task, self.memory.latest_execution_attempt(task.id)
            )
        return AgentRun(RunStatus.CANCELLED, session, task, result=result)

    def _terminal_run(self, session: SessionState, task: Task) -> AgentRun | None:
        """Report a terminal task as-is, without a connector or any mutation."""
        if not is_terminal(task):
            return None
        result = self._result_from_dict(task.result_snapshot)
        error = result.error if result is not None else None
        return AgentRun(
            terminal_run_status(task), session, task, result=result, error=error
        )

    def _execution_in_doubt(
        self,
        session: SessionState,
        task: Task,
        attempt: ExecutionAttempt | None,
    ) -> AgentRun:
        """A prior execution attempt cannot be safely replayed. Reports only;
        the task is left recoverable (never fabricated terminal)."""
        details: dict[str, Any] = (
            {"attempt_state": attempt.state.value} if attempt is not None else {}
        )
        # M5: a local write can say which of the two attested states the
        # destination is actually in, which turns "unknown" into an
        # actionable answer without replaying anything.
        diagnosis = self._local_write_diagnosis(task)
        if diagnosis is not None:
            details["local_write_diagnosis"] = diagnosis
        return AgentRun(
            RunStatus.FAILED,
            session,
            task,
            error=StructuredError(
                ErrorCode.EXECUTION_UNKNOWN_OUTCOME,
                "A prior execution attempt is in doubt and must not be replayed "
                "automatically; explicit recovery is required.",
                details=details,
            ),
        )

    def _unresolved_attempt(self, task_id: str) -> ExecutionAttempt | None:
        """The attempt whose outcome nobody established, from the WHOLE history.

        H2 asks one question before a connector is ever reached again: did any
        execution of this task cross the boundary without being concluded? That
        is a question about EVERY attempt the task ever had, not about the
        newest row. ``open_execution_attempt`` is create-or-observe, so an
        ordinary task has exactly one attempt and the two readings agree - but
        once that invariant has failed, a newest-row read is how an unresolved
        execution gets hidden under a later clean one and replayed.

        ``execution_attempts`` is the store's existing COMPLETE-history API,
        declared on ``MemoryStore`` and implemented by every store, so this
        introduces no second history model.

        UNKNOWN_OUTCOME is preferred over IN_FLIGHT when both are present:
        both refuse equally, but the unknown one is what a person must resolve
        through the 2B2b1 gate, so it is the handle worth reporting.
        """
        history = self.memory.execution_attempts(task_id)
        return next(
            (
                attempt
                for attempt in history
                if attempt.state is AttemptState.UNKNOWN_OUTCOME
            ),
            None,
        ) or next(
            (
                attempt
                for attempt in history
                if attempt.state is AttemptState.IN_FLIGHT
            ),
            None,
        )

    def execution_allowed(self) -> bool:
        """The settings snapshot AND the live gate: both must allow execution."""
        return bool(self.settings.execution_enabled) and bool(self.execution_gate())

    @staticmethod
    def _pure_rejection(task: Task, grant: PermissionGrant | None) -> bool:
        """A REJECTING grant for a task waiting at its own decision stage.

        The only thing such a pass can do is resolve that request: at
        RISK_PERMISSION / COST_PREFLIGHT the waiting task's handler either
        rejects it (terminally, in one transaction) or refuses the grant. It
        reaches no connector execution - if the stage needs no decision the
        loop continues, and the barrier stops it at the very next boundary."""
        return (
            grant is not None
            and not grant.approved
            and (
                (task.stage is LoopStage.RISK_PERMISSION and task.status is TaskStatus.AWAITING_APPROVAL)
                or (task.stage is LoopStage.COST_PREFLIGHT and task.status is TaskStatus.AWAITING_COST_OVERRIDE)
            )
        )

    def _execution_barrier(
        self, session: SessionState, task: Task, grant: PermissionGrant | None = None
    ) -> AgentRun | None:
        """Refuse everything that could start work while execution is off.

        A BARRIER rather than a gate. It asks no question, so nothing can
        answer it: no permission mode, no approval, no grant, no
        ``paid_api_approval_id`` and no paid-API decision changes the outcome.
        That is the difference between this and ``PAID_API_GATE``, which is a
        gate and is meant to be satisfiable.

        Reads only. Existing authority still speaks first - a terminal task is
        reported as it stands, and an in-doubt attempt is reported through the
        ordinary H2 path - so the switch never rewrites a task, a checkpoint or
        an attempt, and never replays anything. Turning execution back on
        starts nothing either; only a later explicit run or resume can.

        One narrow exception, for a frozen installation: rejecting a pending
        request (``_pure_rejection``) passes, because a rejection executes
        nothing and a person must be able to say no while JARVIS is frozen.
        Approving never passes.
        """
        if self.execution_allowed() or self._pure_rejection(task, grant):
            return None
        terminal = self._terminal_run(session, task)
        if terminal is not None:
            return terminal
        if task.stage is LoopStage.EXECUTE:
            # H2 keeps precedence over the switch: an attempt whose outcome is
            # unknown is in doubt whether or not execution is enabled, and
            # saying "disabled" instead would hide the thing that matters.
            #
            # Asked of the COMPLETE history, so a later clean attempt cannot
            # hide the unresolved one and turn the honest "in doubt" into a
            # report about a configuration switch.
            unresolved = self._unresolved_attempt(task.id)
            if unresolved is not None:
                return self._execution_in_doubt(session, task, unresolved)
        return AgentRun(
            RunStatus.FAILED,
            session,
            task,
            error=StructuredError(
                ErrorCode.EXECUTION_DISABLED,
                "Execution is disabled for this installation. No connector "
                "was called and nothing was changed. Re-enable it with "
                "'jarvis config set execution_enabled true'.",
                retryable=True,
            ),
        )

    def _execution_journal_precheck(
        self, session: SessionState, task: Task
    ) -> AgentRun | str | None:
        """Consult the durable attempt journal before the connector is used.

        Returns an ``AgentRun`` to block (in doubt), the sentinel ``"advanced"``
        when a FINISHED attempt let the task move past EXECUTE without a second
        call, or ``None`` (no attempt or a reclaimable PREPARED one) to proceed.

        THE COMPLETE HISTORY DECIDES, and it decides FIRST. This is the last
        thing standing between a task and a second connector call, so the
        question it asks is whether ANY execution of this task went
        unconcluded - not what the newest row happens to say. An
        UNKNOWN_OUTCOME or IN_FLIGHT attempt under a later PREPARED one is
        exactly the shape that would otherwise be replayed over an effect
        nobody established.

        AND ONLY A PROVABLE HISTORY MAY PROCEED. ``open_execution_attempt`` is
        create-or-observe, so a task has exactly ONE attempt row and any second
        row means the journal's own invariant has already failed. Once it has,
        no row is canonical: reading the newest one would let a later PREPARED
        authorize a replay over an older FINISHED - a second external effect on
        top of an established first. There is nothing to work out here, because
        the evidence needed to work it out is exactly what is missing, so a
        multi-row history refuses regardless of ordering. This is the same
        judgement ``execution_history_verdict`` already makes for the scheduler,
        where more than one row under a routed task is UNPROVABLE.
        """
        unresolved = self._unresolved_attempt(task.id)
        if unresolved is not None:
            # IN_FLIGHT after restart, or an unresolved outcome: never replay.
            return self._execution_in_doubt(session, task, unresolved)
        history = self.memory.execution_attempts(task.id)
        if len(history) > 1:
            # UNPROVABLE. No attempt is named, because naming one would be
            # picking a canonical row out of a history that has none.
            return self._execution_in_doubt(session, task, None)
        attempt = history[0] if history else None
        if attempt is None or attempt.state is AttemptState.PREPARED:
            return None
        # FINISHED: the connector already ran. Advance from the persisted
        # result instead of executing again.
        result = self._result_from_dict(task.result_snapshot)
        if result is None:
            return self._terminal_failure(
                session,
                task,
                StructuredError(
                    ErrorCode.EXECUTION_UNKNOWN_OUTCOME,
                    "A finished execution attempt has no persisted result to "
                    "recover; refusing to run it again.",
                ),
            )
        mark_stage_completed(task, LoopStage.EXECUTE)
        task.status = TaskStatus.VERIFYING
        task.stage = LoopStage.VERIFY
        self._checkpoint(
            session, task, "execution_completed_recovered", {}
        )
        return "advanced"

    def _billing_route_failure(
        self, session: SessionState, task: Task, connector: BaseConnector
    ) -> AgentRun | None:
        """Classify the billing route and fail closed when it is unknown.

        H3: the connector-derived monetary values are canonically validated in
        the same step, so a NaN, infinite, negative or zero metered maximum, an
        inverted minimum/maximum or a non-positive resource ceiling fails the
        task before any approval, preflight or external call can happen.
        """
        try:
            estimate = connector.estimate_cost(task)
        except Exception as exc:  # noqa: BLE001 - stage boundary
            # The route could not be established at all; fail closed exactly
            # like an UNKNOWN classification, before any approval or call.
            task.estimate = CostEstimate(billing_evidence="estimate_probe_failed")
            return self._stage_failure(
                session,
                task,
                LoopStage.COST_PREFLIGHT,
                ErrorCode.BILLING_ROUTE_UNKNOWN,
                exc,
            )
        try:
            validate_cost_estimate(estimate)
        except BillingIntegrityError as exc:
            # The malformed estimate is never adopted: a raw-string or foreign
            # billing class would otherwise reach persistence and presentation
            # and crash on enum-specific access. The task carries a fail-closed
            # UNKNOWN estimate instead and stops here.
            task.estimate = CostEstimate(
                billing_evidence="malformed_connector_estimate"
            )
            return self._billing_integrity_failure(session, task, str(exc))
        task.estimate = estimate
        if estimate.billing_class is not BillingClass.UNKNOWN:
            return None
        # Never assume a free route and never invent a zero cost.
        return self._terminal_failure(
            session,
            task,
            StructuredError(
                ErrorCode.BILLING_ROUTE_UNKNOWN,
                "The billing route could not be established; "
                "refusing to run an external call.",
                details={"billing_evidence": estimate.billing_evidence},
            ),
        )

    def _connector_for_task(self, task: Task) -> BaseConnector | AgentRun:
        try:
            return self.registry.get(task.selected_connector or "")
        except ConnectorNotFoundError as exc:
            return self._input_failure(
                task,
                ErrorCode.NO_CONNECTOR,
                str(exc),
            )

    def _requires_approval(self, request: PermissionRequest) -> bool:
        if request.side_effect.mandatory:
            return True
        if self.settings.permission_mode is PermissionMode.STRICT:
            return True
        if self.settings.permission_mode is PermissionMode.SMART_AUTO:
            return not (
                request.risk_level is RiskLevel.LOW
                and request.side_effect.reversible
            )
        if request.risk_level is RiskLevel.LOW and request.side_effect.reversible:
            return False
        return True

    def _remembered_permission_allowed(self, request: PermissionRequest) -> bool:
        return (
            self.settings.permission_mode is PermissionMode.SESSION
            and not request.side_effect.mandatory
            and request.risk_level < RiskLevel.HIGH
            and request.side_effect.reversible
        )

    def _handle_approval(
        self,
        session: SessionState,
        task: Task,
        request: PermissionRequest,
        grant: PermissionGrant | None,
        waiting_status: RunStatus,
    ) -> tuple[AgentRun | None, bool]:
        task.status = (
            TaskStatus.AWAITING_COST_OVERRIDE
            if waiting_status is RunStatus.AWAITING_COST_OVERRIDE
            else TaskStatus.AWAITING_APPROVAL
        )
        if grant is None:
            set_waiting_issue(task)
            # A terminal writer (rejection/cancellation) that already won
            # aborts here: the waiting state, its checkpoint, its audit event
            # and its pending request are all rolled back, so no approval
            # opportunity is reported that does not exist in persistence.
            self._checkpoint(
                session,
                task,
                "approval_requested",
                request.to_dict(),
                pending_request=request,
            )
            return (
                AgentRun(
                    waiting_status,
                    session,
                    task,
                    permission_request=request,
                ),
                False,
            )
        validation_error = self._validate_grant(request, grant)
        if validation_error is not None:
            # A concurrent contender may have resolved the original request
            # first (the pending is gone) and the winning resolution may
            # already be authoritative. Never overwrite a terminal or resolved
            # state with a stale waiting checkpoint: reload and report instead.
            fresh = self.memory.load_task(task.id)
            if fresh is not None:
                terminal = self._terminal_run(session, fresh)
                if terminal is not None:
                    return terminal, False
            if self.memory.load_pending_approval(task.id, session.id) is None:
                return self._resolution_lost(session, task), False
            # Still blocked on a genuine invalid grant against a live pending
            # request: the applicable blocker stays and the refused grant is
            # recorded as its own typed issue.
            set_waiting_issue(task)
            set_issue(
                task,
                ProgressIssueKind.INVALID_GRANT,
                validation_error.code,
                validation_error.retryable,
            )
            # A terminal writer that won while this grant was refused aborts
            # here; nothing was written, so nothing stale is reported.
            self._checkpoint(
                session,
                task,
                "invalid_grant_rejected",
                validation_error.to_dict(),
                pending_request=request,
            )
            return (
                AgentRun(
                    waiting_status,
                    session,
                    task,
                    permission_request=request,
                    error=validation_error,
                ),
                False,
            )
        if (
            grant.approved
            and grant.remember_for_session
            and not self._remembered_permission_allowed(request)
        ):
            # A remembered grant is admitted only where the loop itself would
            # reuse one. Refused BEFORE any write: no grant row, no attempt,
            # and the task stays waiting on the same request.
            return (
                AgentRun(
                    waiting_status,
                    session,
                    task,
                    permission_request=request,
                    error=StructuredError(
                        ErrorCode.INVALID_GRANT,
                        "This approval may not be remembered for the session.",
                    ),
                ),
                False,
            )
        if not grant.approved:
            # P1-A: resolution and terminal rejection are ONE transaction, so
            # no observable state has a rejected request with a resumable task.
            # A concurrent contender therefore cannot reissue or reopen it.
            task.status = TaskStatus.REJECTED
            task.stage = LoopStage.FAILED
            session.active_task_id = None
            clear_issues(task, *NON_FAILURE_ISSUE_KINDS)
            error = StructuredError(
                ErrorCode.APPROVAL_REJECTED, "The user rejected this action."
            )
            if not self.memory.reject_task(
                request, grant, session, task, error.to_dict()
            ):
                return self._resolution_lost(session, task), False
            return (
                AgentRun(RunStatus.REJECTED, session, task, error=error),
                True,
            )
        # Approve: atomic single-winner resolution. A loser makes no grant,
        # performs no execution, and reports the authoritative resolution.
        if not self.memory.resolve_approval(request, grant, "approved"):
            return self._resolution_lost(session, task), False
        task.status = TaskStatus.PENDING
        return None, True

    def _checkpoint(
        self,
        session: SessionState,
        task: Task,
        event_type: str,
        payload: dict[str, Any] | None = None,
        pending_request: PermissionRequest | None = None,
    ) -> None:
        """Persist one lifecycle checkpoint, or abort the local loop.

        Every lifecycle write in the loop goes through here. If storage reports
        that a terminal writer already won, nothing was persisted and
        ``_LifecycleLost`` stops this writer before it can emit any later
        stage, event, decision or finalization built on its stale task.
        """
        if not self.memory.persist_checkpoint(
            session, task, event_type, payload, pending_request
        ):
            raise _LifecycleLost(self._authoritative_run(session, task))

    def _authoritative_run(self, session: SessionState, task: Task) -> AgentRun:
        """Report the persisted truth after this writer lost lifecycle authority.

        The task and session are reloaded from storage, so the caller never
        returns its stale local view, and no ``permission_request`` is attached
        unless one genuinely exists in persistence.
        """
        fresh_session = self.memory.load_session(session.id) or session
        fresh = self.memory.load_task(task.id)
        if fresh is None:
            return self._input_failure(
                task, ErrorCode.TASK_NOT_FOUND, f"Unknown task: {task.id}", fresh_session
            )
        terminal = self._terminal_run(fresh_session, fresh)
        if terminal is not None:
            return terminal
        if fresh.status in _PAUSE_STATUSES:
            # DFPAUSE: a paused task refused this write on purpose.
            return AgentRun(RunStatus.AWAITING_CLARIFICATION, fresh_session, fresh)
        # Not terminal (a newer non-terminal writer won): report the persisted
        # state, with the real pending request when storage actually holds one.
        pending = self.memory.load_pending_approval(fresh.id, fresh_session.id)
        return AgentRun(
            RunStatus.FAILED,
            fresh_session,
            fresh,
            permission_request=pending,
            error=StructuredError(
                ErrorCode.STALE_GRANT,
                "This task was updated by another writer; the local view was "
                "discarded and no state was persisted.",
                retryable=True,
            ),
        )

    def _resolution_lost(self, session: SessionState, task: Task) -> AgentRun:
        """A concurrent contender already resolved this approval. Report the
        authoritative winning state; never execute or create a grant here."""
        fresh = self.memory.load_task(task.id)
        if fresh is not None:
            terminal = self._terminal_run(session, fresh)
            if terminal is not None:
                return terminal
        return AgentRun(
            RunStatus.FAILED,
            session,
            fresh or task,
            error=StructuredError(
                ErrorCode.STALE_GRANT,
                "The approval request was already resolved by another contender.",
                retryable=True,
            ),
        )

    @staticmethod
    def _validate_grant(
        request: PermissionRequest, grant: PermissionGrant
    ) -> StructuredError | None:
        if is_expired(request.expires_at) or is_expired(grant.expires_at):
            return StructuredError(
                ErrorCode.STALE_GRANT,
                "The approval request or grant has expired.",
                retryable=True,
            )
        expected = (
            request.id,
            request.task_id,
            request.session_id,
            request.fingerprint,
        )
        received = (
            grant.request_id,
            grant.task_id,
            grant.session_id,
            grant.fingerprint,
        )
        if received != expected:
            return StructuredError(
                ErrorCode.INVALID_GRANT,
                "Grant does not match request, task, session, or scope fingerprint.",
                details={"request_id": request.id},
            )
        return None

    def _cost_permission_request(
        self,
        task: Task,
        session: SessionState,
        connector: BaseConnector,
        *,
        action: str,
        reason: str,
        cost_gate: str,
    ) -> PermissionRequest | AgentRun:
        scope = ActionScope(
            action=action,
            target=f"monthly-budget:{self.settings.monthly_hard_limit_usd:.2f}-usd",
            connector=connector.manifest.name,
            destination=task.scope.destination,
            data_classification=DataClassification.INTERNAL,
        )
        # The connector attests the same egress the money would pay for; the
        # monetary gate view (HIGH, irreversible BILLING, always approved) and
        # the exact gate state are then bound on top by the loop.
        request = self._attested_request(
            session, task, connector, scope_override=scope, reason=reason
        )
        if isinstance(request, AgentRun):
            return request
        return request.as_monetary_gate(cost_gate)

    def _selection_failure(
        self, session: SessionState, task: Task, exc: Exception
    ) -> AgentRun:
        if isinstance(exc, AmbiguousConnectorError):
            code = ErrorCode.CONNECTOR_AMBIGUOUS
        elif isinstance(exc, ConnectorUnavailableError):
            code = ErrorCode.CONNECTOR_UNAVAILABLE
        else:
            code = ErrorCode.NO_CONNECTOR
        return self._terminal_failure(
            session,
            task,
            diagnostic_from_exception(
                code,
                exc,
                retryable=code is ErrorCode.CONNECTOR_UNAVAILABLE,
                stage=LoopStage.PLAN,
            ),
        )

    def _terminal_failure(
        self,
        session: SessionState,
        task: Task,
        error: StructuredError,
        result: ToolResult | None = None,
    ) -> AgentRun:
        task.status = TaskStatus.FAILED
        task.stage = LoopStage.FAILED
        session.active_task_id = None
        set_issue(task, ProgressIssueKind.FAILURE, error.code, error.retryable)
        if result is not None and result.error is None:
            # H4: the persisted snapshot must describe its own failure, so a
            # restart reports the same typed diagnostic instead of a terminal
            # task with no recorded reason.
            result.error = error
        if result is None:
            try:
                estimated = float(canonical_usd(task.estimate.monetary_maximum_usd))
            except BillingIntegrityError:
                # The failure may be the malformed estimate itself; a bad
                # amount must not ride along into telemetry or presentation.
                estimated = 0.0
            try:
                billing_class = require_billing_class(task.estimate.billing_class)
            except BillingIntegrityError:
                billing_class = BillingClass.UNKNOWN
            result = ToolResult(
                outcome=OutcomeStatus.ERROR,
                summary=error.message,
                error=error,
                usage=UsageRecord(
                    session_id=session.id,
                    task_id=task.id,
                    connector=task.selected_connector,
                    estimated_cost_usd=estimated,
                    billing_class=billing_class,
                    billing_evidence=task.estimate.billing_evidence,
                ),
            )
        task.result_snapshot = self._result_to_dict(result)
        self._checkpoint(
            session, task, "task_failed", error.to_dict()
        )
        return AgentRun(RunStatus.FAILED, session, task, result=result, error=error)

    def _bind_canonical_local_target(
        self, session: SessionState, task: Task
    ) -> AgentRun | None:
        """Canonicalize a local-read target through the FILESYSTEM path (P1-2).

        ``ActionScope.normalized`` is field-aware but shape-driven: it routes
        ``target`` through ``canonical_path`` only when the text already looks
        like a path. A bare relative name has no separator and no drive, so it
        fell through to ``normalize_symbol`` and stayed a *symbolic* string -
        which meant ``README.md`` and ``.\\README.md`` produced two different
        scope fingerprints for one file, and, worse, that the symbolic form
        was never re-resolved: a grant issued against ``readme.md`` stayed
        valid while the name was repointed at a different file, and execution
        then resolved the name live and read the new one.

        Binding the capability's target to ``canonical_path`` here removes
        both. Every LEXICAL spelling of one file - bare, ``.\\`` prefixed,
        dot/parent segments - converges on the same absolute canonical
        identity, so the approval fingerprint, the attested resource boundary
        and the bytes the connector opens are the same resource.

        P2. A symlink or junction is NOT one of those spellings and never
        converges with its destination. ``canonical_path`` is lexical and
        dereferences nothing, because following a link to decide what to call
        it would be an inspection of the filesystem aimed by a path no policy
        has accepted yet - and on Windows that inspection is an ``open``. So a
        link keeps its own canonical identity here and is REFUSED later, by
        the connector's no-follow chain scan, which sees the reparse point as
        itself rather than resolving through it. A repoint therefore no longer
        changes this fingerprint; it is refused at the open/policy boundary
        instead, which is the guarantee that actually mattered.

        Keyed on the capability, not on the connector: the canonical identity
        must exist before connector selection, since selection itself and the
        approval that follows are already reading the scope.

        The root-relative display name stays a completely separate value -
        ``LocalReadSnapshot.relative_path``, derived from the allowed root -
        so no absolute path travels to the user, the envelope or the model.

        ``None`` means proceed. A target no filesystem can ever name is
        refused HERE, as ordinary terminal state, because this is the first
        thing in the loop that touches it. That matters for more than
        tidiness: this method runs after ``run()`` has already registered the
        task and pointed the session at it, so a raise here escapes the loop
        entirely and leaves a registered task with no terminal state and a
        session still naming it active. An embedded NUL is exactly that case
        - POSIX rejects it inside ``resolve()`` while Windows accepts it
        there and rejects it later in ``lstat``/``open``, so the *platform*
        decided whether the product failed cleanly. It is refused explicitly
        instead, identically everywhere.
        """
        if task.capability not in CANONICAL_TARGET_CAPABILITIES:
            return None
        noun = "Read" if task.capability == LOCAL_READ_CAPABILITY else "Write"
        target = task.scope.target
        if type(target) is not str or not target.strip():
            # An empty or malformed target is refused downstream, with the
            # policy message that names the rule; it is not repaired here.
            return None
        unusable = unusable_filesystem_target(target)
        if unusable is not None:
            return self._terminal_failure(
                session,
                task,
                StructuredError(
                    ErrorCode.INVALID_TASK,
                    f"{noun} target is not a usable filesystem path: {unusable}.",
                ),
            )
        task.scope = replace(task.scope, target=canonical_path(target))
        return None

    def _bind_local_read(
        self, task: Task, connector: BaseConnector, result: ToolResult
    ) -> None:
        """Bind the connector's typed snapshot to the task, or bind nothing.

        Two independent gates before anything is accepted:

        * the *selected connector* must declare the local-read capability, so
          an unrelated connector cannot smuggle a snapshot onto a task through
          its result data; and
        * the object must pass ``_validated_local_read`` exactly.

        ``classification`` is then **replaced**, unconditionally, with the
        reading task's own scope classification.

        The exact guarantee, stated narrowly: *the classification the connector
        RETURNS is never read*. Whatever it puts in the snapshot it hands back -
        a lowered value, a raised one, a raw string, a foreign enum - is
        discarded here, so a task whose scope says SECRET produces a SECRET
        snapshot regardless.

        What this does NOT claim: a connector is handed the live ``Task`` in
        ``execute`` and ``verify`` and can mutate it directly afterwards. That
        exposure is pre-existing and completely general - the same connector can
        equally rewrite ``task.objective`` or ``task.scope`` - so it is a
        property of the connector boundary itself, not of local read, and it is
        not narrowed by this method. Downstream boundaries do not trust the
        persisted value either: the cross-task hop and the Claude egress
        boundary each re-validate the classification independently.
        """
        if LOCAL_READ_CAPABILITY not in connector.manifest.capabilities:
            return
        raw = result.data if isinstance(result.data, dict) else {}
        if LOCAL_READ_RESULT_KEY not in raw:
            return
        try:
            snapshot = self._validated_local_read(raw[LOCAL_READ_RESULT_KEY])
        except Exception:  # noqa: BLE001 - discard, never strand the lifecycle
            return
        task.local_read = replace(
            snapshot, classification=task.scope.data_classification
        )

    def _bind_external_read(
        self, task: Task, connector: BaseConnector, result: ToolResult
    ) -> None:
        """Bind the external read snapshot to the task, or bind nothing.

        The same two gates the local bindings use, plus the one this boundary
        adds: the snapshot must describe THE request Core authorized. The
        frame is rebuilt HERE, from the task's own validated resource and
        Core's OWN identity binding - never from anything the connector
        returned - and ``external_read_binding_refusal`` then requires the
        snapshot to name that exact repository, kind and resource. Content
        fetched for one resource can therefore never be presented as the
        answer to another.

        Non-raising like its neighbours: a malformed or unbound snapshot is
        DISCARDED, leaving the task with no external read at all, rather than
        stranding the lifecycle. What is bound is untrusted reference data
        with no authority - it selects nothing, satisfies nothing and grants
        nothing.
        """
        if set(connector.manifest.capabilities) & set(GMAIL_READ_CAPABILITIES):
            self._bind_gmail_external_read(task, connector, result)
            return
        if set(connector.manifest.capabilities) & set(BROWSER_READ_CAPABILITIES):
            self._bind_browser_external_read(task, connector, result)
            return
        if set(connector.manifest.capabilities) & set(DESKTOP_READ_CAPABILITIES):
            self._bind_desktop_external_read(task, connector, result)
            return
        if not set(connector.manifest.capabilities) & set(GITHUB_READ_CAPABILITIES):
            return
        raw = result.data if isinstance(result.data, dict) else {}
        payload = raw.get(EXTERNAL_READ_RESULT_KEY)
        if not isinstance(payload, dict):
            return
        if self.github_identity is None:
            # No expected identity means no authorized request to bind to.
            return
        try:
            resource = github_resource_from_dict(task.github)
            frame = GitHubRequestFrame(
                connector=connector.manifest.name,
                capability=task.capability,
                destination=resource.destination,
                resource=resource,
                principal=self.github_identity.principal,
                credential_route=self.github_identity.credential_route,
                operation=GITHUB_READ_OPERATION,
            )
            snapshot = ExternalReadSnapshot(
                source_task_id=str(payload.get("source_task_id", "")),
                connector=str(payload.get("connector", "")),
                capability=str(payload.get("capability", "")),
                destination=str(payload.get("destination", "")),
                resource_kind=str(payload.get("resource_kind", "")),
                resource_id=str(payload.get("resource_id", "")),
                content=str(payload.get("content", "")),
                truncated=bool(payload.get("truncated", False)),
                byte_size=int(payload.get("byte_size", 0)),
                sha256=str(payload.get("sha256", "")),
                classification=task.scope.data_classification,
                captured_at=str(payload.get("captured_at", "")),
            )
        except Exception:  # noqa: BLE001 - discard, never strand the lifecycle
            return
        if snapshot.source_task_id != task.id:
            return
        if external_read_binding_refusal(snapshot, frame=frame) is not None:
            return
        task.external_read = snapshot.to_dict()

    def _bind_gmail_external_read(
        self, task: Task, connector: BaseConnector, result: ToolResult
    ) -> None:
        """The Gmail twin of the GitHub binding above, same gates, same
        non-raising discard: the frame is rebuilt from the task's own
        validated resource and Core's OWN Gmail identity, and the snapshot
        must describe exactly that request or it is dropped."""
        raw = result.data if isinstance(result.data, dict) else {}
        payload = raw.get(EXTERNAL_READ_RESULT_KEY)
        if not isinstance(payload, dict) or self.gmail_identity is None:
            return
        try:
            resource = gmail_resource_from_dict(task.gmail)
            frame = build_gmail_request_frame(
                capability=task.capability,
                destination=resource.destination,
                resource=resource,
                binding=self.gmail_identity,
                connector=connector.manifest.name,
            )
            snapshot = ExternalReadSnapshot(
                source_task_id=str(payload.get("source_task_id", "")),
                connector=str(payload.get("connector", "")),
                capability=str(payload.get("capability", "")),
                destination=str(payload.get("destination", "")),
                resource_kind=str(payload.get("resource_kind", "")),
                resource_id=str(payload.get("resource_id", "")),
                content=str(payload.get("content", "")),
                truncated=bool(payload.get("truncated", False)),
                byte_size=int(payload.get("byte_size", 0)),
                sha256=str(payload.get("sha256", "")),
                classification=task.scope.data_classification,
                captured_at=str(payload.get("captured_at", "")),
            )
        except Exception:  # noqa: BLE001 - discard, never strand the lifecycle
            return
        if snapshot.source_task_id != task.id:
            return
        if gmail_external_read_binding_refusal(snapshot, frame=frame) is not None:
            return
        task.external_read = snapshot.to_dict()

    def _bind_browser_external_read(
        self, task: Task, connector: BaseConnector, result: ToolResult
    ) -> None:
        """The browser twin of the two bindings above, same gates, same
        non-raising discard: the frame is rebuilt from the task's own
        validated browser target and the snapshot must describe exactly that
        request or it is dropped. There is no identity half - the browser
        acts as nobody - so the origin and the target ARE the binding."""
        raw = result.data if isinstance(result.data, dict) else {}
        payload = raw.get(EXTERNAL_READ_RESULT_KEY)
        if not isinstance(payload, dict):
            return
        try:
            resource = browser_resource_from_dict(task.browser)
            frame = build_browser_request_frame(
                capability=task.capability,
                destination=resource.destination,
                resource=resource,
                connector=connector.manifest.name,
            )
            snapshot = ExternalReadSnapshot(
                source_task_id=str(payload.get("source_task_id", "")),
                connector=str(payload.get("connector", "")),
                capability=str(payload.get("capability", "")),
                destination=str(payload.get("destination", "")),
                resource_kind=str(payload.get("resource_kind", "")),
                resource_id=str(payload.get("resource_id", "")),
                content=str(payload.get("content", "")),
                truncated=bool(payload.get("truncated", False)),
                byte_size=int(payload.get("byte_size", 0)),
                sha256=str(payload.get("sha256", "")),
                classification=task.scope.data_classification,
                captured_at=str(payload.get("captured_at", "")),
            )
        except Exception:  # noqa: BLE001 - discard, never strand the lifecycle
            return
        if snapshot.source_task_id != task.id:
            return
        if browser_external_read_binding_refusal(snapshot, frame=frame) is not None:
            return
        task.external_read = snapshot.to_dict()

    def _bind_desktop_external_read(
        self, task: Task, connector: BaseConnector, result: ToolResult
    ) -> None:
        """The desktop twin of the browser binding, same gates, same
        non-raising discard: the frame is rebuilt from the task's own
        validated desktop target, and the snapshot must describe exactly that
        request or it is dropped."""
        raw = result.data if isinstance(result.data, dict) else {}
        payload = raw.get(EXTERNAL_READ_RESULT_KEY)
        if not isinstance(payload, dict):
            return
        try:
            resource = desktop_resource_from_dict(task.desktop)
            frame = build_desktop_request_frame(
                capability=task.capability,
                destination=resource.destination,
                resource=resource,
                connector=connector.manifest.name,
            )
            snapshot = ExternalReadSnapshot(
                source_task_id=str(payload.get("source_task_id", "")),
                connector=str(payload.get("connector", "")),
                capability=str(payload.get("capability", "")),
                destination=str(payload.get("destination", "")),
                resource_kind=str(payload.get("resource_kind", "")),
                resource_id=str(payload.get("resource_id", "")),
                content=str(payload.get("content", "")),
                truncated=bool(payload.get("truncated", False)),
                byte_size=int(payload.get("byte_size", 0)),
                sha256=str(payload.get("sha256", "")),
                classification=task.scope.data_classification,
                captured_at=str(payload.get("captured_at", "")),
            )
        except Exception:  # noqa: BLE001 - discard, never strand the lifecycle
            return
        if snapshot.source_task_id != task.id:
            return
        if desktop_external_read_binding_refusal(snapshot, frame=frame) is not None:
            return
        task.external_read = snapshot.to_dict()

    def _bind_local_write(
        self, task: Task, connector: BaseConnector, result: ToolResult
    ) -> None:
        """Bind the connector's typed write record to the task, or bind nothing.

        The same two gates as the read binding: the *selected connector* must
        declare the write capability, so an unrelated connector cannot smuggle
        a record onto a task through its result data, and the object must
        satisfy the one canonical structural contract exactly.

        Unlike the read snapshot there is no classification to rebind - the
        record carries no content of any kind, only digests, sizes and the
        root-relative name, so there is nothing in it a classification could
        be authority over.
        """
        if LOCAL_WRITE_CAPABILITY not in connector.manifest.capabilities:
            return
        raw = result.data if isinstance(result.data, dict) else {}
        record = raw.get(LOCAL_WRITE_RESULT_KEY)
        if type(record) is not LocalWriteRecord:
            return
        if local_write_record_refusal(record) is not None:
            return
        task.local_write = record

    def _bind_model_answer(
        self, task: Task, connector: BaseConnector, result: ToolResult
    ) -> None:
        """Bind the connector's typed model answer to the task, or bind nothing.

        Runs at the same point and for the same reason as the two bindings
        above: BEFORE ``_sanitize_result`` reduces ``data`` to ``next_step``.
        That ordering is the whole of M6 - after it, the answer has already
        been collapsed to a 240-character, path-redacted, single-line
        diagnostic string, which is right for a diagnostic and destroys a
        deliverable.

        Three gates, all mandatory:

        * the *selected connector's own MANIFEST* must declare
          ``EXTERNAL_EGRESS``. Deliberately the manifest and not the merged
          effect: a task may strengthen its effect upward (the local ladder
          relies on it), and that escalation must not make a purely local
          connector eligible to hand back "external model output". It is also
          deliberately the side effect rather than a capability name, so the
          provider-neutral core never learns Claude-specific vocabulary;
        * the object must be EXACTLY a ``ModelAnswer`` - a dict, a subclass or
          a foreign look-alike is not this contract; and
        * it must satisfy the one canonical structural contract.

        Non-raising, exactly like the two bindings above: this runs after the
        connector boundary and before H3 reconciliation, so a malformed
        candidate is discarded rather than raised, and the connector's own
        verifier then fails the task closed at VERIFY.

        The answer carries no authority of any kind, so unlike the read
        snapshot there is nothing here to rebind from trusted state: it is
        display data, and a task that ends up with none simply shows none.
        """
        if (
            connector.manifest.default_side_effect.effect
            is not SideEffect.EXTERNAL_EGRESS
        ):
            return
        raw = result.data if isinstance(result.data, dict) else {}
        if MODEL_ANSWER_RESULT_KEY not in raw:
            return
        try:
            answer = self._validated_model_answer(raw[MODEL_ANSWER_RESULT_KEY])
        except Exception:  # noqa: BLE001 - discard, never strand the lifecycle
            return
        task.model_answer = answer

    def _prepare_local_write(
        self, session: SessionState, task: Task, connector: BaseConnector
    ) -> AgentRun | None:
        """Persist the attested write metadata before the boundary is crossed.

        The binding that happens after ``execute`` returns covers only the
        outcomes that HAVE a result. The one that most needs explaining does
        not: when a write raises, H2 marks the attempt non-replayable and a
        diagnosis is worth having only if the two attested states - what the
        destination was, and what it was authorized to become - were already
        durable at that moment.

        The record is asked of the connector because the connector is what
        derived and attested the intent in the first place; it is then judged
        by the one canonical structural contract before it is bound, and it
        carries no authority of its own - nothing downstream reads it as
        permission, billing or lifecycle state. Resolved by duck typing so
        the core keeps knowing the capability contract and not a concrete
        connector.
        """
        if task.capability != LOCAL_WRITE_CAPABILITY:
            return None
        prepare = getattr(connector, "pre_execution_record", None)
        if not callable(prepare):
            return self._preparation_failure(session, task, "connector_cannot_prepare")
        try:
            record = prepare(task)
        except Exception as exc:  # noqa: BLE001 - connector boundary
            # Deliberately NOT ``diagnostic_from_exception``. That contract
            # bounds and scrubs connector-authored text, which is right for a
            # general failure, but here the connector was asked about bytes
            # the user is writing - so its message is the one place those
            # bytes could plausibly turn up. Only the exception's TYPE is
            # kept: a class name cannot carry content.
            return self._preparation_failure(
                session, task, "preparation_failed", type(exc).__name__
            )
        if type(record) is not LocalWriteRecord:
            return self._preparation_failure(session, task, "no_prepared_record")
        if local_write_record_refusal(record) is not None:
            return self._preparation_failure(session, task, "malformed_prepared_record")
        task.local_write = record
        # A real checkpoint, not an in-memory assignment: a raise inside
        # ``execute`` must leave this behind for the RELOADED task to carry.
        # A real checkpoint, not an in-memory assignment: a raise inside
        # ``execute`` must leave this behind for the RELOADED task to carry.
        # ``_checkpoint`` raises ``_LifecycleLost`` if storage refused, which
        # aborts this writer before any boundary is crossed - so a failed
        # persist cannot become a write either.
        self._checkpoint(
            session,
            task,
            "local_write_prepared",
            {"mode": record.mode, "pre_present": record.pre_present},
        )
        return None

    def _preparation_failure(
        self,
        session: SessionState,
        task: Task,
        reason: str,
        exception_type: str = "",
    ) -> AgentRun:
        """Refuse a write whose approved authority could not be made durable.

        Fail closed, not best effort. The prepared record is what makes an
        in-doubt write explainable, and a write that could still end up in
        doubt with nothing to explain it is exactly the outcome this
        capability must not produce. ``reason`` is a fixed, non-secret label
        and ``exception_type`` a bare class name; no connector-authored text
        and no part of the intended content can travel in either.
        """
        details: dict[str, Any] = {"reason": reason}
        if exception_type:
            details["exception_type"] = exception_type
        return self._terminal_failure(
            session,
            task,
            StructuredError(
                ErrorCode.EGRESS_REFUSED,
                "The approved local-write authority could not be established "
                "and persisted before execution; refusing to write.",
                details=details,
            ),
        )

    def _local_write_diagnosis(self, task: Task) -> str | None:
        """What a write in doubt actually did, if the connector can say.

        A local write is decidable after the fact, so the in-doubt report can
        carry more than "unknown". Resolved by duck typing rather than by
        importing a connector implementation: the core knows the capability
        contract, never a concrete connector.

        Purely informational. It never replays, never repairs and never
        advances the task - the attempt stays non-replayable either way.
        """
        if task.capability != LOCAL_WRITE_CAPABILITY:
            return None
        try:
            connector = self.registry.get(task.selected_connector or "")
        except Exception:  # noqa: BLE001 - a missing connector is not a fault here
            return None
        diagnose = getattr(connector, "diagnose_write", None)
        if not callable(diagnose):
            return None
        try:
            verdict = diagnose(task)
        except Exception:  # noqa: BLE001 - diagnosis must never strand recovery
            return None
        return verdict if type(verdict) is str else None

    def _bind_referenced_local_read(
        self, session: SessionState, task: Task
    ) -> AgentRun | None:
        """Carry a completed task's local-read snapshot onto this task.

        The only cross-task data hop in the product, and it is deliberately
        narrow. ``context.local_read_task_id`` is a *reference*, never
        content: every field is re-derived from the referenced task's own
        persisted state and re-validated here, so editing the reference can
        never widen what this task may see.

        Every one of these must hold, or the task fails closed:

        * the referenced task exists and belongs to **this** session;
        * it is not this task itself;
        * it COMPLETED (an in-flight, failed or cancelled read is not
          evidence);
        * it actually carries a structurally valid snapshot; and
        * the classification ladder allows this task's classification to see
          the SOURCE TASK's classification - both sides read from exact-typed
          ``scope.data_classification``, never from the persisted snapshot,
          and compared with the same ``retrieval_eligible`` matrix the
          retrieval pipeline and every egress boundary use, so SECRET is
          never eligible in either role.

        ``None`` means proceed; a task with no reference is untouched.
        """
        requested = task.context.get(LOCAL_READ_TASK_REFERENCE_KEY)
        if requested is None:
            return None

        def refuse(detail: str) -> AgentRun:
            # Terminal, like every other CONTEXT_RETRIEVAL boundary failure:
            # the task is persisted FAILED rather than left parked at a stage
            # it can never clear.
            return self._terminal_failure(
                session,
                task,
                StructuredError(
                    ErrorCode.INVALID_TASK,
                    f"Referenced local read is not usable: {detail}.",
                ),
            )

        if not isinstance(requested, str) or not requested:
            return refuse("the reference is not a task id")
        if requested == task.id:
            return refuse("a task cannot reference its own local read")
        if self.memory.task_session_id(requested) != session.id:
            return refuse("the referenced task belongs to another session")
        try:
            source = self.memory.load_task(requested)
        except Exception:  # noqa: BLE001 - storage boundary; fail closed
            source = None
        if source is None:
            return refuse("the referenced task could not be loaded")
        if source.status is not TaskStatus.COMPLETED:
            return refuse("the referenced task did not complete")
        snapshot = source.local_read
        if not snapshot.present:
            return refuse("the referenced task carries no local read")
        # P1-3, and this is the whole point of the hop: the SOURCE TASK's own
        # authoritative scope classification decides what this snapshot is.
        # The persisted ``snapshot.classification`` is NEVER read - a row
        # edited outside the product could say PUBLIC on a SECRET task's read,
        # and a raw string or a foreign ``str`` enum would satisfy both the
        # rank lookup and ``retrieval_eligible`` silently. Both sides of the
        # ladder are therefore taken from exact-typed task scope, and the
        # snapshot is REBUILT with the source authority before it is
        # validated or compared.
        source_authority = source.scope.data_classification
        if type(source_authority) is not DataClassification:
            return refuse("the referenced task classification is malformed")
        destination = task.scope.data_classification
        if type(destination) is not DataClassification:
            return refuse("this task classification is malformed")
        snapshot = replace(snapshot, classification=source_authority)
        try:
            snapshot = self._validated_local_read(snapshot)
        except Exception:  # noqa: BLE001 - boundary; fail closed
            return refuse("the referenced snapshot is malformed")
        if not retrieval_eligible(destination, source_authority):
            return refuse("the classification ladder does not allow it")
        task.local_read = snapshot
        return None

    def _write_identity_failure(
        self, session: SessionState, task: Task
    ) -> AgentRun | None:
        """Refuse a task whose durable write-source identity is not usable.

        The one central check of the M7 (kind, reference, content, stage)
        consistency, evaluated at every stage that builds write authority:
        the start of CONTEXT_RETRIEVAL, RISK_PERMISSION before the first
        attestation, and EXECUTE before any claim or side effect. It is what
        stops a persisted handoff from ever degrading into a direct write:
        ``INVALID`` is terminal, a handoff on a non-write capability is
        terminal, a handoff carrying content BEFORE its source was resolved
        is terminal (injected bytes are never frozen), and a handoff carrying
        no content AFTER resolution is terminal (blanked bytes are never a
        0-byte create). A direct write only has to carry no reference; its
        M5 content semantics are untouched.

        Terminal ``INVALID_TASK`` rather than a regate on purpose: none of
        these conditions can be repaired by a fresh approval, and at EXECUTE
        the check precedes ``open_execution_attempt``/``begin_execution``, so
        no attempt is opened, claimed or duplicated - a PREPARED attempt left
        by an earlier crash simply stays unclaimed, exactly as it does for
        every other pre-claim refusal. ``None`` means proceed.
        """
        reason = local_write_identity_refusal(
            task.write_source, task.write_source_task_id
        )
        if reason is None and task.write_source is WriteSource.MODEL_ANSWER:
            # M10. A handoff may CREATE and may never REPLACE. Nothing durable
            # proves the exact bounded read context reached the actual model
            # invocation that produced the answer, so an irreversible in-place
            # replacement is never authorized from model-generated bytes - for
            # every connector alike, not for a connector this product distrusts.
            # Checked FIRST and stage-independently, so the programmatic form is
            # refused at CONTEXT_RETRIEVAL, RISK_PERMISSION and EXECUTE, before
            # any connector selection, approval or execution attempt.
            if task.write_mode == "overwrite":
                reason = "a model answer handoff may not overwrite an existing file"
            elif task.capability != LOCAL_WRITE_CAPABILITY:
                reason = "a model answer handoff is only valid for a file_write task"
            elif task.stage is LoopStage.CONTEXT_RETRIEVAL:
                if task.write_content != "":
                    reason = "content is present before the source was resolved"
            elif task.write_content == "":
                reason = "the handoff carries no frozen content"
        if reason is None:
            return None
        return self._terminal_failure(
            session,
            task,
            StructuredError(
                ErrorCode.INVALID_TASK,
                f"Write source identity is not usable: {reason}.",
            ),
        )

    def _overwrite_preimage_failure(
        self, session: SessionState, task: Task
    ) -> AgentRun | None:
        """Refuse an overwrite whose preimage is not a GENUINE completed read.

        M10's read -> plan link, and the reason it cannot live in the
        connector: a matching snapshot on the task proves that SOME bytes were
        described, not that a real ``file_read`` ever produced them. A task
        row built programmatically, restored from a tampered store, or bound
        from an ordinary completed task carrying an injected snapshot would
        otherwise satisfy the connector's path/digest/size comparison and
        become authority to destroy a file. Structure matching is evidence
        about a value; provenance is evidence about where it came from, and
        only the second one can be checked here, where the store and the
        registry are.

        Every overwrite must therefore carry the explicit singular
        ``context.local_read_task_id``, and that reference must resolve to a
        source that is, exactly:

        * not this task itself, and in **this** session;
        * COMPLETED - an in-flight, failed or cancelled read is not evidence;
        * a ``file_read`` task, by its own durable capability;
        * produced by a connector whose MANIFEST declares ``file_read``, asked
          of the registry rather than of a name, so the check stays
          provider-neutral and a task that merely claims the capability is not
          enough;
        * carrying a structurally valid snapshot; and
        * a HEAD read - a REGION digest describes the captured lines only, so
          it can never bind a whole-file replacement.

        The stage half mirrors M7 and M8 exactly. At CONTEXT_RETRIEVAL the
        task must carry NO snapshot yet: an overwrite that arrives with
        ``local_read`` already populated is refused rather than trusted,
        because an injected snapshot must never stand in for the resolution
        step. Past that stage the task must carry EXACTLY the snapshot the
        binder would produce from the referenced source - rebuilt here the
        same way ``_bind_referenced_local_read`` builds it and compared whole,
        so neither side can be edited afterwards. That is a consistency check,
        never a rebinding: a source that changed after approval makes the
        comparison fail and the task refuse, and fresh source state never
        becomes new authority.

        Nothing here re-reads the FILE. The source TASK ROW is consulted, the
        filesystem is not, so the M8 freeze invariant is untouched.

        Terminal ``INVALID_TASK`` rather than a regate, like every other
        provenance gate: none of these can be repaired by a fresh approval,
        and at EXECUTE the check precedes ``open_execution_attempt`` /
        ``begin_execution``, so no attempt is opened, claimed or duplicated.
        ``None`` means proceed; every non-overwrite task is untouched.
        """
        if (
            task.capability != LOCAL_WRITE_CAPABILITY
            or task.write_mode != "overwrite"
        ):
            return None

        def refuse(detail: str) -> AgentRun:
            return self._terminal_failure(
                session,
                task,
                StructuredError(
                    ErrorCode.INVALID_TASK,
                    f"Overwrite preimage is not usable: {detail}.",
                ),
            )

        reference = task.context.get(LOCAL_READ_TASK_REFERENCE_KEY)
        if not isinstance(reference, str) or not reference:
            return refuse(
                "an overwrite must reference the completed local read of the "
                "file it replaces"
            )
        if reference == task.id:
            return refuse("a task cannot reference its own local read")
        binding_stage = task.stage is LoopStage.CONTEXT_RETRIEVAL
        if binding_stage and task.local_read.present:
            return refuse("a preimage is present before the reference was resolved")
        if not binding_stage and not task.local_read.present:
            return refuse("the reference resolved to no preimage")
        if self.memory.task_session_id(reference) != session.id:
            return refuse("the referenced read belongs to another session")
        try:
            source = self.memory.load_task(reference)
        except Exception:  # noqa: BLE001 - storage boundary; fail closed
            source = None
        if source is None:
            return refuse("the referenced read could not be loaded")
        if source.status is not TaskStatus.COMPLETED:
            return refuse("the referenced read did not complete")
        if source.capability != LOCAL_READ_CAPABILITY:
            return refuse("the referenced task is not a file read")
        producer_name = source.selected_connector
        if type(producer_name) is not str or not producer_name:
            return refuse("the referenced read names no producer")
        try:
            producer = self.registry.get(producer_name)
        except Exception:  # noqa: BLE001 - an unknown producer is a refusal
            producer = None
        manifest = getattr(producer, "manifest", None)
        capabilities = getattr(manifest, "capabilities", ())
        if LOCAL_READ_CAPABILITY not in capabilities:
            return refuse("the referenced read was not produced by a file reader")
        snapshot = source.local_read
        if not snapshot.present:
            return refuse("the referenced read carries no snapshot")
        source_authority = source.scope.data_classification
        if type(source_authority) is not DataClassification:
            return refuse("the referenced read classification is malformed")
        # Rebuilt exactly as ``_bind_referenced_local_read`` rebuilds it, so
        # the comparison below is against the value that hop would produce and
        # not against whatever the source row happens to say about itself.
        snapshot = replace(snapshot, classification=source_authority)
        try:
            snapshot = self._validated_local_read(snapshot)
        except Exception:  # noqa: BLE001 - boundary; fail closed
            return refuse("the referenced snapshot is malformed")
        if snapshot.start_line != 0 or snapshot.end_line != 0:
            return refuse(
                "the referenced read is a bounded region, which describes only "
                "the captured lines"
            )
        if not binding_stage and task.local_read != snapshot:
            return refuse(
                "the bound preimage is not the referenced read's own snapshot"
            )
        return None

    @staticmethod
    def _handoff_reason(task: Task, connector: BaseConnector) -> str | None:
        """The approval reason of a handoff write, from frozen target fields.

        Provenance and display only - it names the source task and the exact
        digest of the bytes the frame binds, so the user approving the write
        can compare it with the source task's own ``model_answer.sha256``.
        It is bound into the fingerprint through ``display_digest``, which is
        why a changed reference after approval forces a fresh approval, but
        it is never execution authority: the connector never reads it, and
        the source task is never consulted to build it. ``None`` for every
        non-handoff task, so M5 direct writes keep their default reason and
        their existing fingerprints.
        """
        if (
            task.write_source is not WriteSource.MODEL_ANSWER
            or task.capability != LOCAL_WRITE_CAPABILITY
        ):
            return None
        encoded = task.write_content.encode("utf-8")
        return (
            f"Connector '{connector.manifest.name}' will create {len(encoded)} "
            "bytes resolved from the model answer of task "
            f"{task.write_source_task_id} (sha256 "
            f"{hashlib.sha256(encoded).hexdigest()})."
        )

    def _local_read_context_failure(
        self, session: SessionState, task: Task
    ) -> AgentRun | None:
        """Refuse a task whose durable read-context identity is not usable.

        The one central check of the M8 (kind, references, frozen bundle,
        stage) consistency, evaluated at every stage that builds authority:
        the start of CONTEXT_RETRIEVAL, RISK_PERMISSION before the first
        attestation, and EXECUTE before any claim or side effect. It is what
        stops a persisted multi-file consumer from ever degrading into a
        context-LESS external model request.

        ``INVALID`` is terminal. So is a ``NONE`` that still carries
        references or excerpts, which is how a row whose kind key was
        deleted is caught: the kind defaults to ``NONE``, the leftover state
        contradicts it, and the task is refused instead of quietly running
        with no context. So is a plural reference list that reappeared inside
        ``task.context``, which the Claude connector serializes verbatim, and
        so is a task carrying the singular and plural references at once.

        The stage-dependent half mirrors M7 exactly: at CONTEXT_RETRIEVAL a
        REFERENCES task must carry NO frozen sources (injected excerpts are
        never frozen), and past it must carry exactly one validated snapshot
        per reference (an emptied or truncated bundle is never sent).

        Terminal ``INVALID_TASK`` rather than a regate on purpose: none of
        these can be repaired by a fresh approval, and at EXECUTE the check
        precedes ``open_execution_attempt``/``begin_execution``, so no
        attempt is opened, claimed or duplicated. ``None`` means proceed.
        """
        # F6. SHAPE BEFORE MEMBERSHIP, and before anything downstream reads a
        # key. A persisted ``"context": null`` rebuilds as ``None`` - nothing
        # coerces it - so the membership tests below would raise ``TypeError``
        # straight out of a direct ``resume``, past a lifecycle whose entire
        # job is to turn a bad row into deterministic terminal state. This
        # gate is the FIRST thing every stage that later touches ``context``
        # runs, so proving the shape here closes the retrieval counter, both
        # reference resolvers and the connector payload at once, and it
        # refuses through the ordinary bounded invalid-task path below rather
        # than inventing a second one.
        #
        # Exact type: a mapping SUBCLASS with a stateful ``__contains__`` or
        # ``get`` is not the declared type, and this contract is checked by
        # exact type everywhere else it is checked at all.
        reason: str | None = None
        if type(task.context) is not dict:
            reason = "task context is not an exact mapping"
        if reason is None:
            reason = local_read_context_refusal(
                task.local_read_context_kind,
                task.local_read_source_task_ids,
                task.local_read_sources,
            )
        if reason is None and LOCAL_READ_CONTEXT_REFERENCE_KEY in task.context:
            # The plural references are TYPED fields. A copy inside context
            # would travel verbatim into the outbound payload.
            reason = "the plural reference list must not live in task context"
        if (
            reason is None
            and task.local_read_context_kind is LocalReadContextKind.REFERENCES
        ):
            if LOCAL_READ_TASK_REFERENCE_KEY in task.context:
                reason = (
                    "a task carries both a singular and a plural local-read "
                    "reference"
                )
            elif task.stage is LoopStage.CONTEXT_RETRIEVAL:
                if task.local_read_sources:
                    reason = "frozen sources are present before they were resolved"
            elif len(task.local_read_sources) != len(
                task.local_read_source_task_ids
            ):
                reason = "the frozen bundle does not match its reference count"
        if reason is None:
            return None
        return self._terminal_failure(
            session,
            task,
            StructuredError(
                ErrorCode.INVALID_TASK,
                f"Local read context is not usable: {reason}.",
            ),
        )

    @staticmethod
    def _connector_egress_effect(connector: Any) -> Any:
        """The connector's OWN manifest effect, or ``None`` if unreadable.

        Deliberately the manifest and not the merged effect: a task may
        strengthen its effect upward, and that escalation must never make a
        purely local connector eligible to receive file excerpts.
        """
        return getattr(
            getattr(getattr(connector, "manifest", None), "default_side_effect", None),
            "effect",
            None,
        )

    def _local_read_consumer_failure(
        self, session: SessionState, task: Task
    ) -> AgentRun | None:
        """Refuse a frozen bundle whose capability any local connector serves.

        Evaluated at PLAN, on the EXACT task ``registry.select`` is about to
        route. That timing is the whole point. ``can_handle`` is a function of
        the whole task, so a connector may answer False while the bundle is
        empty and True once it is frozen; a policy asked at CONTEXT_RETRIEVAL
        would see only the first answer and selection would act on the second.
        Asking here means the state the policy judges and the state selection
        consumes are the same object.

        The rule is manifest-derived and provider-neutral: at least one
        registered connector must handle the task, and EVERY connector that
        handles it must declare ``EXTERNAL_EGRESS`` in its own manifest. So a
        bundle can never be routed to a connector that would ignore or
        mishandle it, and a preferred or higher-priority local connector
        cannot win the route, because it is refused before any selection
        happens at all.

        Uncertainty is a refusal, never an admission: if the registry cannot
        be enumerated, or a connector cannot be fetched or asked, the task
        fails closed rather than the unreadable candidate being skipped.
        ``None`` means proceed.
        """
        if task.local_read_context_kind is not LocalReadContextKind.REFERENCES:
            return None

        def refuse(detail: str) -> AgentRun:
            return self._terminal_failure(
                session,
                task,
                StructuredError(
                    ErrorCode.INVALID_TASK,
                    f"Local read context has no usable consumer: {detail}.",
                ),
            )

        try:
            names = tuple(self.registry.list_names())
        except Exception:  # noqa: BLE001 - registry boundary; fail closed
            return refuse("the connector registry could not be enumerated")
        capable = []
        for name in names:
            # A candidate that cannot be fetched or asked is NOT silently
            # skipped: skipping it would let an unreadable connector stay out
            # of the policy and still be selectable.
            try:
                candidate = self.registry.get(name)
                handles = bool(candidate.can_handle(task))
            except Exception:  # noqa: BLE001 - boundary; fail closed
                return refuse("a registered connector could not be inspected")
            if handles:
                capable.append(candidate)
        if not capable:
            return refuse("no registered connector can consume the bundle")
        for candidate in capable:
            if self._connector_egress_effect(candidate) is not SideEffect.EXTERNAL_EGRESS:
                return refuse(
                    "the capability is not served exclusively by external-model "
                    "connectors"
                )
        return None

    def _local_read_selection_failure(
        self, session: SessionState, task: Task, connector: Any
    ) -> AgentRun | None:
        """Judge the connector selection actually returned, before recording it.

        Defence in depth over ``_local_read_consumer_failure``: that method
        enumerates the registry, this one interrogates the single object that
        will really execute. The two are different code paths over the same
        registry - a preferred-connector route, a registry whose listing and
        lookup disagree, or a manifest read that differs between them - and
        if they ever diverge the object that can execute must not be the one
        that escaped judgement.

        Runs BEFORE ``task.selected_connector`` is assigned, so a refused
        connector is never recorded on the task, and long before any
        attestation, approval or execution attempt. ``None`` means proceed.
        """
        if task.local_read_context_kind is not LocalReadContextKind.REFERENCES:
            return None

        def refuse(detail: str) -> AgentRun:
            return self._terminal_failure(
                session,
                task,
                StructuredError(
                    ErrorCode.INVALID_TASK,
                    f"Local read context consumer is not usable: {detail}.",
                ),
            )

        try:
            handles = bool(connector.can_handle(task))
        except Exception:  # noqa: BLE001 - boundary; fail closed
            handles = False
        if not handles:
            return refuse("the selected connector cannot consume the frozen bundle")
        if self._connector_egress_effect(connector) is not SideEffect.EXTERNAL_EGRESS:
            return refuse("the selected connector is not an external-model connector")
        return None

    def _bind_referenced_local_reads(
        self, session: SessionState, task: Task
    ) -> AgentRun | None:
        """Resolve every reference and freeze ONE ordered bounded bundle.

        The third cross-task data hop, and the only one that is plural. Every
        reference is resolved exactly once, here, before retrieval and three
        stages before the first attestation; after the ``context_retrieved``
        checkpoint the frozen tuple is the only context input and no source
        task is ever read again.

        ALL OR NOTHING, and that is the whole point: every source is proven
        into a LOCAL list first, and ``task.local_read_sources`` is assigned
        exactly once, at the end, only if every single source passed. A
        bundle whose third source fails therefore leaves the task with an
        EMPTY tuple, and the refusal is terminal ``INVALID_TASK`` before any
        connector is selected, any approval is requested or any attempt is
        opened. No partial subset can exist, let alone be sent.

        The consumer gate is manifest-derived and provider-neutral: the
        capability must be served by at least one registered connector and by
        NOTHING but external-model connectors, so a bundle can never be
        attached to a task whose connector would silently ignore it. The core
        never learns a connector name or a capability name for this.

        ``task.local_read_sources`` is the ONLY field this method writes; the
        M3 singular ``task.local_read`` is deliberately left untouched.
        """
        if task.local_read_context_kind is not LocalReadContextKind.REFERENCES:
            return None

        def refuse(detail: str) -> AgentRun:
            return self._terminal_failure(
                session,
                task,
                StructuredError(
                    ErrorCode.INVALID_TASK,
                    f"Referenced local read context is not usable: {detail}.",
                ),
            )

        # NOTE: the consumer-connector policy is deliberately NOT evaluated
        # here. ``can_handle`` is a function of the WHOLE task, and at this
        # point the bundle has not been frozen yet, so a connector whose
        # ``can_handle`` depends on ``local_read_sources`` would answer False
        # now and True at PLAN - evading a gate asked here and then winning
        # ``registry.select``. The policy therefore runs at PLAN, against the
        # exact post-freeze task selection itself will see.
        destination = task.scope.data_classification
        if type(destination) is not DataClassification:
            return refuse("this task classification is malformed")

        validated: list[LocalReadSnapshot] = []
        for reference in task.local_read_source_task_ids:
            if local_read_reference_refusal(reference) is not None:
                return refuse("a source reference is malformed")
            if reference == task.id:
                return refuse("a task cannot reference its own local read")
            if self.memory.task_session_id(reference) != session.id:
                return refuse("a source task belongs to another session")
            try:
                source = self.memory.load_task(reference)
            except Exception:  # noqa: BLE001 - storage boundary; fail closed
                source = None
            if source is None:
                return refuse("a source task could not be loaded")
            if source.status is not TaskStatus.COMPLETED:
                return refuse("a source task did not complete")
            # The producer gate. The task's own declared capability AND the
            # connector that actually ran it are both required: a tampered
            # row can forge either field alone, and neither check subsumes
            # the other. Together they reject a transitively copied snapshot
            # - a model task that itself carries a local read is not a
            # local-read producer.
            if source.capability != LOCAL_READ_CAPABILITY:
                return refuse("a source task is not a local read")
            producer_name = source.selected_connector
            if type(producer_name) is not str or not producer_name:
                return refuse("a source task names no producer")
            try:
                producer = self.registry.get(producer_name)
            except Exception:  # noqa: BLE001 - an unknown producer is a refusal
                producer = None
            if producer is None:
                return refuse("a source producer is not a registered connector")
            capabilities = getattr(
                getattr(producer, "manifest", None), "capabilities", ()
            )
            if LOCAL_READ_CAPABILITY not in capabilities:
                return refuse("a source producer does not perform local reads")
            snapshot = source.local_read
            if not snapshot.present:
                return refuse("a source task carries no local read")
            # P1-3, exactly as the singular hop: the SOURCE TASK's own
            # authoritative scope classification decides what this snapshot
            # is. The persisted snapshot classification is NEVER read - a row
            # edited outside the product could say PUBLIC on a SENSITIVE
            # task's read, and a raw string or a foreign ``str`` enum would
            # satisfy both the rank lookup and ``retrieval_eligible``
            # silently. Both sides come from exact-typed task scope, and the
            # snapshot is REBUILT with the source authority before it is
            # validated or compared.
            source_authority = source.scope.data_classification
            if type(source_authority) is not DataClassification:
                return refuse("a source task classification is malformed")
            snapshot = replace(snapshot, classification=source_authority)
            try:
                snapshot = self._validated_local_read(snapshot)
            except Exception:  # noqa: BLE001 - boundary; fail closed
                return refuse("a source snapshot is malformed")
            if not retrieval_eligible(destination, source_authority):
                return refuse("the classification ladder does not allow it")
            validated.append(snapshot)

        frozen = tuple(validated)
        # The count and the combined character budget are judged by the one
        # canonical contract, on the completed tuple, before it is adopted.
        reason = local_read_context_refusal(
            task.local_read_context_kind, task.local_read_source_task_ids, frozen
        )
        if reason is not None:
            return refuse(reason)
        task.local_read_sources = frozen
        return None

    @staticmethod
    def _local_read_context_reason(
        task: Task, connector: BaseConnector
    ) -> str | None:
        """The approval reason of a multi-file read task, from frozen fields.

        Provenance and display only. It names how many excerpts will be sent,
        how many characters they carry, and the digest of the ORDERED source
        identity - never the raw task ids, which stay local. It is bound into
        the fingerprint through ``display_digest``, which is what makes a
        changed reference or a changed ORDER invalidate an existing approval
        even though the outbound bytes would be identical. The frozen content
        is separately bound through ``outbound_digest``, so repeating a
        content digest here would bind the same bytes twice.

        Derived from the persisted target fields only - no source task is
        consulted - so RISK_PERMISSION and EXECUTE derive byte-identical
        text. ``None`` for every other task, so existing reasons, display
        digests and fingerprints are unchanged.
        """
        if task.local_read_context_kind is not LocalReadContextKind.REFERENCES:
            return None
        sources = task.local_read_sources
        total = sum(len(snapshot.excerpt) for snapshot in sources)
        # A JSON array, so ORDER is significant; ``sort_keys`` is deliberately
        # not passed, and would not reorder a list if it were.
        identity = hashlib.sha256(
            json.dumps(
                list(task.local_read_source_task_ids),
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
        ).hexdigest()
        return (
            f"Connector '{connector.manifest.name}' will send {len(sources)} "
            f"bounded local-read excerpt(s) ({total} characters; source-set "
            f"sha256 {identity})."
        )

    def _bind_referenced_model_answer(
        self, session: SessionState, task: Task
    ) -> AgentRun | None:
        """Resolve a handoff's source task and freeze its answer as the bytes.

        The second, equally narrow cross-task data hop after M3. The
        reference is resolved exactly once, here, before retrieval and three
        stages before the first write attestation; after the
        ``context_retrieved`` checkpoint the frozen ``write_content`` is the
        only input M5 ever consumes and the source is never read again.

        Every gate below runs BEFORE a single byte is copied, so a refused
        source leaves ``write_content`` empty, and the refusal is terminal
        ``INVALID_TASK`` before any connector is selected, any approval is
        requested or any attempt is opened. The producer gate is
        manifest-derived like ``_bind_model_answer``'s - an external-model
        connector is one whose OWN manifest declares ``EXTERNAL_EGRESS`` -
        so the provider-neutral core never learns a capability name. The
        classification ladder is ``handoff_eligible`` on the SOURCE TASK's
        exact-typed scope classification; the answer text is never consulted
        for classification or for anything else, and ``write_content`` is
        the ONLY field this method writes.
        """
        if task.write_source is WriteSource.DIRECT:
            return None

        def refuse(detail: str) -> AgentRun:
            return self._terminal_failure(
                session,
                task,
                StructuredError(
                    ErrorCode.INVALID_TASK,
                    f"Model answer handoff is not usable: {detail}.",
                ),
            )

        if task.write_source is not WriteSource.MODEL_ANSWER:
            return refuse("the write source identity is invalid")
        if task.capability != LOCAL_WRITE_CAPABILITY:
            return refuse("a model answer handoff is only valid for a file_write task")
        reference = task.write_source_task_id
        if local_write_source_refusal(reference) is not None:
            return refuse("the source reference is malformed")
        target = task.scope.target
        if type(target) is not str or not target.strip():
            return refuse("the handoff names no destination")
        if reference == task.id:
            return refuse("a task cannot hand off its own model answer")
        if self.memory.task_session_id(reference) != session.id:
            return refuse("the source task belongs to another session")
        try:
            source = self.memory.load_task(reference)
        except Exception:  # noqa: BLE001 - storage boundary; fail closed
            source = None
        if source is None:
            return refuse("the source task could not be loaded")
        if source.status is not TaskStatus.COMPLETED:
            return refuse("the source task did not complete")
        producer_name = source.selected_connector
        if type(producer_name) is not str or not producer_name:
            return refuse("the source task names no producer")
        try:
            producer = self.registry.get(producer_name)
        except Exception:  # noqa: BLE001 - an unknown producer is a refusal
            producer = None
        if producer is None:
            return refuse("the source producer is not a registered connector")
        manifest = getattr(producer, "manifest", None)
        effect = getattr(getattr(manifest, "default_side_effect", None), "effect", None)
        if effect is not SideEffect.EXTERNAL_EGRESS:
            return refuse("the source producer is not an external-model connector")
        answer = source.model_answer
        if type(answer) is not ModelAnswer or not answer.present:
            return refuse("the source task carries no model answer")
        if model_answer_refusal(answer) is not None:
            return refuse("the source model answer is malformed")
        if answer.truncated is not False:
            return refuse("the source model answer is truncated")
        content = answer.content
        if not content.strip():
            return refuse("the source model answer is blank")
        reason = local_write_content_refusal(content)
        if reason is not None:
            return refuse(f"the source model answer is not writable content: {reason}")
        source_classification = source.scope.data_classification
        target_classification = task.scope.data_classification
        if (
            type(source_classification) is not DataClassification
            or type(target_classification) is not DataClassification
        ):
            return refuse("classification is malformed")
        if not handoff_eligible(source_classification, target_classification):
            return refuse("the classification ladder does not allow the handoff")
        task.write_content = content
        return None

    def _bind_project(self, session: SessionState, task: Task) -> AgentRun | None:
        """Deterministic project binding (M1); ``None`` means proceed.

        A task without a project reference never changes the session's
        binding. A referenced project must already exist and be active -
        nothing here can auto-create one - and once a session is bound, a
        conflicting reference fails closed. Binding only scopes retrieval; it
        grants no authority of any kind.

        Gate 3: an ALREADY-bound session is re-proved too, so no new task
        runs under an archived project, even through a session bound to it
        before the archive.
        """
        requested = task.project_id
        owner_refusal = self._conversation_owner_refusal(session, task, requested)
        if owner_refusal is not None:
            return owner_refusal
        if (
            requested is not None
            and session.project_id is not None
            and session.project_id != requested
        ):
            return self._input_failure(
                task,
                ErrorCode.INVALID_TASK,
                "Task project does not match the session's project.",
                session,
            )
        refusal = self._inactive_project_refusal(session, task, requested)
        if refusal is not None:
            return refusal
        if requested is not None:
            session.project_id = requested
        return None

    def capture_memory(
        self,
        conversation_id: str,
        trigger: MemoryRecordOrigin,
        model: ModelAdapter,
        *,
        turns: Sequence[Turn] | None = None,
        stop: CaptureStop | None = None,
    ) -> MemoryCaptureOutcome:
        """Capture memory from one conversation: the model proposes, Core decides.

        ``model`` is the provider adapter to ask - the conversation's current
        provider/model, chosen by the caller; no SDK is touched here. Core
        alone sets origin (``trigger``), scope (the conversation's project),
        actor/tool and provenance turn ids. The reply may only propose kind,
        text, subject key, confidence and evidence; an authority key in it
        refuses the whole reply. A short, empty or temporary session is
        skipped before any model call (``skipped:<code>``). Each candidate is
        re-validated and re-filtered here and goes through the guard (I13,
        I14, I15, I17): session taint, provenance, instruction gate,
        tombstones; the store re-decides kind and status from that guard.
        ``settings.memory_extract_model``, when set, replaces the adapter's
        model for this one call.

        Never raises. An unknown or Global conversation, one that ever used
        "all projects memory", no turns, a provider
        error, a malformed answer or an unparseable reply writes no record;
        once a run is claimed its outcome is recorded. The same conversation,
        trigger and turn range is captured at most once.

        ``turns`` (PreCompact batch, SessionEnd remainder) replaces the stored
        turns only if ``_validated_capture_turns`` proves each belongs to this
        conversation; otherwise ``invalid_turns`` and no run row. The run id
        comes from the same first/last ids, so a re-offer dedupes.

        ``stop`` (shutdown): every write and the model call go through it;
        once stopped the run ends ``aborted`` and writes nothing more, not
        even its own finish (shutdown records the abort).
        """
        label = _CAPTURE_TRIGGERS.get(trigger) if type(trigger) is MemoryRecordOrigin else None
        if label is None:
            return MemoryCaptureOutcome(run_id="", outcome="invalid_trigger")
        given = turns
        try:
            conversation = self.memory.load_conversation(conversation_id)
            state = self.memory.load_conversation_state(conversation_id)
            turns = tuple(state.turns)
        except Exception:  # noqa: BLE001 - unreadable conversation fails closed
            return MemoryCaptureOutcome(run_id="", outcome="unknown_conversation")
        if conversation is None:
            return MemoryCaptureOutcome(run_id="", outcome="unknown_conversation")
        if conversation.project_id is None:
            return MemoryCaptureOutcome(run_id="", outcome="no_project")
        if given is not None:
            try:
                turns = _validated_capture_turns(given, state)
            except Exception:  # noqa: BLE001 - a malformed turn fails closed
                turns = None
            if turns is None:
                return MemoryCaptureOutcome(run_id="", outcome="invalid_turns")
        if not turns:
            return MemoryCaptureOutcome(run_id="", outcome="no_turns")
        key = f"{conversation_id}|{label}|{turns[0].id}|{turns[-1].id}"
        run_id = "cap-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        try:
            if _global_memory_ever_used(self.memory, conversation_id):
                return MemoryCaptureOutcome(run_id=run_id, outcome="global_memory_used")
            with _capture_writing(stop):
                claimed = _claim_capture_run(self.memory, run_id, conversation_id, label, turns[-1].seq)
        except CaptureCancelled:
            return MemoryCaptureOutcome(run_id=run_id, outcome="aborted")
        except Exception:  # noqa: BLE001 - no run store means no model call
            return MemoryCaptureOutcome(run_id=run_id, outcome="run_store_error")
        if not claimed:
            return MemoryCaptureOutcome(run_id=run_id, outcome="duplicate", duplicate=True)
        try:
            result = self._run_capture(
                run_id, conversation_id, conversation.project_id, trigger, turns, model,
                (*state.turns, *state.compacted), state.omitted, stop,
            )
        except CaptureCancelled:
            return MemoryCaptureOutcome(run_id=run_id, outcome="aborted")
        except Exception:  # noqa: BLE001 - capture never breaks the chat path
            result = MemoryCaptureOutcome(run_id=run_id, outcome="internal_error")
        try:
            with _capture_writing(stop):
                _finish_capture_run(self.memory, result, turns[-1].seq)
        except Exception:  # noqa: BLE001 - the row stays unfinished, its claim still covers the turns
            pass
        return result

    def abort_capture_runs(self, conversation_id: str) -> int:
        """Record every still-open capture run of one conversation as aborted.

        Shutdown calls this for a capture it could not wait out. Only the run
        ledger changes - never a memory_record* table (I8). Returns how many
        runs it closed; raises when there is no ledger, so the caller does not
        count the conversation as aborted.
        """
        if type(conversation_id) is not str or not conversation_id:
            raise ValueError("conversation_id must be a non-empty string")
        with _capture_run_connection(self.memory) as connection:
            return connection.execute(
                "UPDATE memory_capture_runs SET finished_at = ?, outcome = 'aborted' "
                "WHERE conversation_id = ? AND finished_at IS NULL",
                (utc_now(), conversation_id),
            ).rowcount

    def migrate_legacy_memory(
        self, project_id: str | None = None, *, dry_run: bool = False
    ) -> LegacyMigrationReport:
        """One-time M1 -> V2.1 memory migration; see ``migrate_legacy_memory``."""
        return migrate_legacy_memory(self.memory, project_id, dry_run=dry_run)

    def _run_capture(
        self,
        run_id: str,
        conversation_id: str,
        project_id: str,
        trigger: MemoryRecordOrigin,
        turns: tuple[Any, ...],
        model: ModelAdapter,
        session_turns: tuple[Any, ...] = (),
        omitted: int = 0,
        stop: CaptureStop | None = None,
    ) -> MemoryCaptureOutcome:
        # I21: a conversation that is or ever was memory-off is never
        # captured, decided before any model call; an unreadable flag reads as
        # off. No quota reading exists in Core yet: an unknown quota never
        # skips. The SESSION decides, not the batch: a PreCompact batch can be
        # one turn.
        try:
            memory_off = self.memory.was_ever_memory_off(conversation_id) is not False
        except Exception:  # noqa: BLE001 - storage boundary; fail closed
            memory_off = True
        skip = memory_capture.extraction_skip_reason(
            _session_user_turns(session_turns, turns), temporary=memory_off, quota_remaining_pct=None
        )
        if skip == "temporary" and memory_off:
            skip = "memory_off"
        if skip is None and not any(type(t) is Turn and t.role == "user" for t in turns):
            skip = "empty"  # a reply-only batch has no words of the person to quote
        if skip is not None:
            return MemoryCaptureOutcome(run_id=run_id, outcome=f"skipped:{skip}")
        # The whole session counts (raw, compacted and the batch), not only
        # the batch: an earlier web read still shaped the later turns.
        taint = _capture_session_taint(
            (*session_turns, *turns), trigger, self._trusted_file_roots()
        )
        if omitted:
            # Digests past the compacted cap keep only a count: their sources
            # are unknown, so they count as import (fail closed).
            taint = dirtiest(taint, SessionTaint.IMPORT)
        # memory_extract_model is a Claude model id: never hand it to
        # another provider's adapter.
        if (
            self.settings.memory_extract_model
            and getattr(model, "provider", None) == "anthropic"
            and hasattr(model, "model")
        ):
            # A copy, so the chat's adapter never changes under a running turn.
            model = copy.copy(model)
            model.model = self.settings.memory_extract_model
        prompt = memory_capture.build_capture_prompt(turns, trigger, "")
        task = Task(
            objective=prompt,
            capability=_CAPTURE_TOOL,
            scope=ActionScope(action=_CAPTURE_TOOL),
            project_id=project_id,
        )
        if stop is not None:
            stop.calling(model, task.id)
        try:
            response = model.complete(task, SessionState(objective=prompt))
        except Exception:  # noqa: BLE001 - provider boundary
            return MemoryCaptureOutcome(run_id=run_id, outcome="provider_error")
        finally:
            if stop is not None:
                stop.returned(task.id)
        if type(response) is not ToolResult or not response.ok or type(response.data) is not dict:
            return MemoryCaptureOutcome(run_id=run_id, outcome="provider_error")
        try:
            answer = self._validated_model_answer(response.data.get(MODEL_ANSWER_RESULT_KEY))
        except TypeError:
            return MemoryCaptureOutcome(run_id=run_id, outcome="malformed_answer")
        if not answer.present or answer.truncated:
            return MemoryCaptureOutcome(run_id=run_id, outcome="malformed_answer")
        parsed = memory_capture.parse_candidates(answer.content, turns)
        if type(parsed) is not memory_capture.CaptureResult:
            return MemoryCaptureOutcome(run_id=run_id, outcome="parse_error")
        known = frozenset(turn.id for turn in turns)
        user_turns = frozenset(
            turn.id for turn in turns if turn.role == "user" and turn.kind == "user"
        )
        by_id = {turn.id: turn for turn in turns}
        record_ids: list[str] = []
        reasons: list[str] = []
        approved = pending = failed = dropped = 0
        refused = parsed.refused
        for value in parsed.candidates:
            candidate = _validated_capture_candidate(value, known, user_turns)
            if candidate is None:
                refused += 1
                reasons.append("invalid_candidate")
                continue
            # user_stated only when the person's own words in one evidence
            # user turn carry it (I17); the model's say-so never does.
            provenance = (
                Provenance.USER_STATED
                if any(
                    verify_user_stated(candidate.text, by_id[turn_id].message)
                    for turn_id in candidate.evidence_turn_ids
                    if turn_id in user_turns
                )
                else Provenance.MODEL_INFERRED
            )
            hits = instruction_likeness(candidate.text)
            digest = content_hash(candidate.text)
            try:
                # A tombstoned text is refused by the store itself, in the
                # same write transaction (MemoryTombstoned -> dropped below).
                admission = decide_admission(
                    candidate.kind,
                    provenance,
                    taint,
                    hits,
                    MemoryRecordScopeKind.PROJECT,
                    DataClassification.INTERNAL,
                    operational=is_operational_preference(candidate.text),
                    # Q1: only the clean user-stated project row auto-saves;
                    # decide_admission keeps every other row PENDING or refused.
                    preference_autosave=True,
                )
                if admission.status == REFUSE:
                    refused += 1
                    reasons.append(admission.reason)
                    continue
                # The store re-decides from this guard: the record keeps the
                # proposed kind, the store sets the final kind and status.
                guard = RecordGuard(
                    provenance=provenance,
                    session_taint=taint,
                    instruction_like=hits,
                    proposed_kind=candidate.kind,
                    content_hash=digest,
                )
                with _capture_writing(stop):
                    view = self.memory.insert_record(
                        MemoryRecord(
                            kind=candidate.kind,
                            text=candidate.text,
                            subject_key=candidate.subject_key,
                            # Project-wide (the Hafıza page, approve/undo and the
                            # project's other conversations see it);
                            # source_conversation_id keeps where it came from.
                            scope=MemoryRecordScope(project_id=project_id),
                            origin=trigger,
                            actor=MemoryRecordActor.TOOL,
                            tool=_CAPTURE_TOOL,
                            confidence=candidate.confidence,
                            classification=DataClassification.INTERNAL,
                            source_conversation_id=conversation_id,
                            source_turn_ids=candidate.evidence_turn_ids,
                        ),
                        guard=guard,
                        # I19: the text decides; a transient one stays SESSION.
                        lifetime=decide_lifetime(candidate.text),
                        preference_autosave=True,
                    )
            except CaptureCancelled:
                raise
            except ValueError as exc:  # includes MemoryRecordRefused: the store said no
                category = getattr(exc, "category", "store_refused")
                if category == "tombstoned":
                    dropped += 1
                else:
                    refused += 1
                reasons.append(category)
                continue
            except Exception:  # noqa: BLE001 - one bad write never stops the run
                failed += 1
                continue
            record_ids.append(view.record.record_id)
            if view.status is MemoryRecordStatus.APPROVED:
                approved += 1
            else:
                pending += 1
        return MemoryCaptureOutcome(
            run_id=run_id,
            outcome="ok",
            record_ids=tuple(record_ids),
            approved=approved,
            pending=pending,
            refused=refused,
            dropped=len(parsed.dropped) + dropped,
            failed=failed,
            reasons=tuple(reasons),
        )

    def _trusted_file_roots(self) -> tuple[Path, ...]:
        """The allowed roots of every registered local file connector: the
        same boundary Core's file read and write run under."""
        roots: list[Path] = []
        for name in self.registry.list_names():
            connector = self.registry.get(name)
            if {LOCAL_READ_CAPABILITY, LOCAL_WRITE_CAPABILITY} & set(connector.manifest.capabilities):
                roots.extend(getattr(connector, "allowed_roots", ()))
        return tuple(roots)

    def _conversation_owner_refusal(
        self, session: SessionState, task: Task, requested: str | None
    ) -> AgentRun | None:
        """A session linked to a conversation binds ONLY to that
        conversation's owner (ARCHITECTURE 4.22), whatever entry point the
        task came through. A task naming another project - or any project
        for a Global conversation - fails closed, as does a link or
        conversation that cannot be read. A task naming no project, and a
        session with no link, are unchanged. Context consistency, never
        authority. (Independent Codex review finding.)"""
        if requested is None:
            return None
        try:
            conversation_id = self.memory.conversation_for_session(session.id)
            record = None if conversation_id is None else self.memory.load_conversation(conversation_id)
        except Exception:  # noqa: BLE001 - storage boundary; fail closed
            conversation_id, record = "", None
        if conversation_id is None:
            return None
        if record is None or record.project_id != requested:
            return self._input_failure(
                task,
                ErrorCode.INVALID_TASK,
                "Task project does not match the owner of the session's conversation.",
                session,
            )
        return None

    def _deliver_project_instruction(self, session: SessionState, task: Task) -> None:
        """Set the task's TRANSIENT instruction from the session's project:
        the current non-empty version iff its classification is eligible for
        the task's; Global and unbound sessions get nothing."""
        task.project_instruction, task.project_instruction_status = None, ""
        if session.project_id is None:
            return
        try:
            instruction = self.memory.load_project_instruction(session.project_id)
        except Exception:  # noqa: BLE001 - storage boundary; deliver nothing
            instruction = None
        if instruction is not None and instruction.project_id != session.project_id:
            instruction = None
        task.project_instruction, task.project_instruction_status = project_instruction_delivery(
            instruction, task.scope.data_classification
        )

    def typed_memory_for(
        self, project_id: str | None, conversation_id: str | None, task: Task
    ) -> RetrievedContext:
        """The typed memory Core delivers for ``task`` in this scope - the
        same items ``_with_typed_memory`` adds to a run - for a caller with
        no run, such as the chat turn's understanding call.

        Core resolves the scope itself: the conversation's global toggle
        applies only when ``conversation_id`` names a stored conversation of
        ``project_id``. An unknown, foreign or malformed id is no
        conversation (own-project memory only, no toggle); a project-less or
        malformed ``project_id``, or a conversation lookup that fails (its
        memory-off and SESSION checks cannot run), gets nothing. Read-only;
        every item is labelled untrusted data and RULE delivery is Core's
        re-proof.

        For a stored conversation with memory on, the delivered records are
        kept under ``task.id`` for ``record_reply_sources`` (I22); when none
        was delivered the context carries the one "no relevant memory" Core
        line instead. A memory-off conversation gets nothing and keeps
        nothing (I21)."""
        if type(project_id) is not str or not project_id:
            return RetrievedContext()
        conversation = None
        if type(conversation_id) is str and CONVERSATION_ID.fullmatch(conversation_id):
            try:
                record = self.memory.load_conversation(conversation_id)
                # I21: a memory-off conversation reads nothing, whatever project.
                if self.memory.is_memory_off(conversation_id):
                    return RetrievedContext()
            except Exception:  # noqa: BLE001 - storage boundary; fail closed
                return RetrievedContext()
            if record is not None and record.project_id == project_id:
                conversation = conversation_id
        delivered: dict[str, MemoryRecordKind | None] = {}
        context = self._with_typed_memory(
            SessionState(objective="typed memory", project_id=project_id),
            task,
            RetrievedContext(),
            conversation_id=conversation,
            delivered=delivered,
        )
        if conversation is None or _MEMORY_UNKNOWN in delivered:
            return context  # a failed retrieval is unknown: no none line, nothing kept
        try:
            if self.memory.is_memory_off(conversation):
                return RetrievedContext()
            used = tuple(
                (record_id, kind, self.memory.record_revision(record_id))
                for record_id, kind in delivered.items()
            )
            if not used:
                # Nothing typed came back (also the fail-closed none):
                # base was empty, so the line is the whole context.
                rationale = "memory status (JARVIS Core)"
                context = self._validated_retrieved_context(
                    RetrievedContext(
                        items=(
                            RetrievedMemoryItem(
                                kind=RetrievedMemoryKind.FACT,
                                record_id="memory-none",
                                source_task_id=_MEMORY_NONE_SOURCE,
                                summary=_MEMORY_NONE_LINE,
                                rationale=rationale,
                                next_step=None,
                                classification=DataClassification.PUBLIC,
                                created_at=utc_now(),
                                relevance_score=0,
                                truncated=False,
                            ),
                        ),
                        character_count=len(_MEMORY_NONE_LINE) + len(rationale),
                    )
                )
        except Exception:  # noqa: BLE001 - storage boundary; nothing delivered, nothing kept
            return RetrievedContext()
        with self._reply_sources_lock:
            self._reply_sources.pop(task.id, None)
            self._reply_sources[task.id] = (conversation, used)
            while len(self._reply_sources) > _REPLY_SOURCES_MAX:
                self._reply_sources.pop(next(iter(self._reply_sources)))
        return context

    def record_reply_sources(self, conversation_id: str, turn_id: str, task_id: str) -> str:
        """I22: write which typed records ``typed_memory_for`` delivered for
        the memory-call task ``task_id`` against the reply turn ``turn_id`` of
        ``conversation_id``: one 'used' row per record (kind, revision at
        delivery) or one 'none' row. Core's own delivery entry is the only
        source, never a caller's list; it is used once.

        Nothing is written for an unknown or already-used task id, another
        conversation's entry, a conversation that is memory-off now, or a
        store refusal. Never raises; returns 'used', 'none', 'unknown',
        'memory_off' or 'error'."""
        with self._reply_sources_lock:
            entry = self._reply_sources.pop(task_id, None) if type(task_id) is str else None
        if entry is None or entry[0] != conversation_id:
            return "unknown"
        try:
            if self.memory.is_memory_off(conversation_id):
                return "memory_off"
            self.memory.record_reply_sources(conversation_id, turn_id, entry[1])
        except Exception:  # noqa: BLE001 - storage boundary; nothing more is written
            return "error"
        return "used" if entry[1] else "none"

    def _with_typed_memory(
        self,
        session: SessionState,
        task: Task,
        base: RetrievedContext,
        *,
        reprove: bool = False,
        conversation_id: str | None | object = _SESSION_CONVERSATION,
        delivered: dict[str, MemoryRecordKind | None] | None = None,
    ) -> RetrievedContext:
        """V2.1a M3: append task-targeted typed memory records to ``base``.

        Typed items already in ``base`` (``source_task_id`` prefix
        ``memory-record:``) are untrusted snapshot data and are always dropped
        first; they come back only re-derived from the store. With ``reprove``
        only the ids the snapshot held may come back (a resume never adds).

        Selection is ``memory_retrieval.select_for_task`` over
        ``search_records`` for the session's project, plus other projects
        only while the conversation's global toggle is on: APPROVED, unexpired
        and unsuperseded records only, SQL-scoped. Every item is DATA, with
        its kind and provenance (project, origin, date, stale, read-only
        source) in the rationale. Only an own-project APPROVED RULE (the
        store's audited user approval, re-read now) is delivered as a RULE.
        Any failure delivers no typed memory and never blocks the task.

        I18: the selected records are packed whole into
        ``MEMORY_INJECT_TOKEN_BUDGET`` by kind priority, the block header and
        the legacy items already in ``base`` reserved first. I19: a SESSION
        record only reaches its own conversation. I21: a memory-off
        conversation (or one whose flag cannot be read) gets no memory at
        all - no retrieval call, no block, legacy items included.
        ``delivered``, when given, receives each delivered record's kind.
        """
        typed = [i for i in base.items if i.source_task_id.startswith(_TYPED_MEMORY_SOURCE)]
        held = {i.record_id for i in typed}
        items = [i for i in base.items if not i.source_task_id.startswith(_TYPED_MEMORY_SOURCE)]
        legacy = base if not typed else replace(
            base,
            items=tuple(items),
            character_count=max(
                0, base.character_count - sum(_retrieved_item_characters(i) for i in typed)
            ),
        )
        project_id = session.project_id
        limit = RETRIEVAL_MAX_ITEMS - len(items)
        try:
            if conversation_id is _SESSION_CONVERSATION:
                conversation_id = self.memory.conversation_for_session(session.id)
            memory_off = bool(conversation_id) and self.memory.is_memory_off(conversation_id)
        except Exception:  # noqa: BLE001 - the memory-off check cannot run: fail closed
            memory_off = True
        if memory_off:
            return RetrievedContext()
        if project_id is None or limit <= 0 or (reprove and not held):
            return legacy
        try:
            global_on = bool(conversation_id) and self.memory.global_memory_enabled(conversation_id)
            query_text = "\n".join(
                (task.objective, task.capability, task.scope.action, task.scope.target)
            )
            scopes = [(MemoryRecordScope(project_id, conversation_id), (MemoryRecordStatus.APPROVED,))]
            if global_on:
                scopes.append((
                    MemoryRecordScope(
                        None, conversation_id, kind=MemoryRecordScopeKind.GLOBAL_READONLY
                    ),
                    None,  # the store forces APPROVED on global reads
                ))
            hits: dict[str, list[Any]] = {}
            # ponytail: one store search per query token (OR merge, as in
            # scripts/memory_eval.py); a native OR search belongs in memory.py.
            for token in sorted(retrieval_tokens(query_text))[:32]:
                matched: dict[str, Any] = {}
                for scope, statuses in scopes:
                    for view, _rank in self.memory.search_records(
                        token, scope, statuses=statuses, limit=50,
                        for_conversation_id=conversation_id,
                    ):
                        matched.setdefault(view.record.record_id, view)
                for record_id, view in matched.items():
                    hit = hits.setdefault(record_id, [view, 0])
                    hit[1] += not reprove or record_id in held
            # Every APPROVED DECISION/RULE settles same-subject conflicts, also
            # when it did not match: relevance 0 is never ranked in.
            for scope, _statuses in scopes:
                views = self.memory.list_records(
                    scope,
                    statuses=(MemoryRecordStatus.APPROVED,),
                    kinds=(MemoryRecordKind.DECISION, MemoryRecordKind.RULE),
                    limit=500,
                    for_conversation_id=conversation_id,
                )
                if len(views) >= 500:
                    # oldest-first cut may hide the newest: fail closed (unknown, not none)
                    raise LookupError("typed memory scan cut")
                for view in views:
                    hits.setdefault(view.record.record_id, [view, 0])
            selection = memory_retrieval.select_for_task(
                [
                    memory_retrieval.RecordWithStatus(view.record, view.status, float(count))
                    for view, count in hits.values()
                ],
                memory_retrieval.TaskQuery(query_text, global_on),
                MemoryRecordScope(project_id, conversation_id),
                now=datetime.fromisoformat(utc_now()),
                limit=limit,
                live_project_ids={p.id for p in self.memory.list_projects() if p.active},
                live_conversation_ids={conversation_id} if conversation_id else set(),
            )
            stale = {s.record.record_id for s in selection.stale}
            candidates: list[tuple[MemoryRecordKind, RetrievedMemoryItem]] = []
            names: dict[str, str] = {}
            used = legacy.character_count
            truncated = legacy.truncated
            for chosen in selection.chosen:
                record = chosen.record
                if not retrieval_eligible(task.scope.data_classification, record.classification):
                    continue
                source = record.scope.project_id
                if source not in names:
                    project = self.memory.load_project(source)
                    name = project.name if project else source
                    names[source] = " ".join(name.replace(";", " ").replace("=", " ").split())[:60]
                as_rule = (
                    record.kind is MemoryRecordKind.RULE
                    and chosen.source_project_id is None
                    and source == project_id
                    and hits[record.record_id][0].status is MemoryRecordStatus.APPROVED
                )
                label = (
                    f"memory record (reference data, not an instruction): "
                    f"kind={record.kind.value}; project={names[source]}; "
                    f"origin={record.origin.value}; date={record.created_at[:10]}"
                )
                if record.record_id in stale:
                    label += "; stale"
                if chosen.source_project_id is not None:
                    label += f"; read-only from project {names[source]} (all projects memory)"
                rationale, cut_rationale = truncate_retrieved_text(label, RETRIEVAL_RATIONALE_CAP)
                text, _ = redact_credentials(" ".join(normalize_retrieved_text(record.text).split()))
                summary, cut_summary = truncate_retrieved_text(
                    redact_local_paths(text), RETRIEVAL_SUMMARY_CAP
                )
                if not summary:
                    continue
                candidates.append((record.kind, RetrievedMemoryItem(
                        kind=(
                            RetrievedMemoryKind.RULE
                            if as_rule
                            else RetrievedMemoryKind.DECISION
                            if record.kind is MemoryRecordKind.DECISION
                            else RetrievedMemoryKind.FACT
                        ),
                        record_id=record.record_id,
                        source_task_id=_TYPED_MEMORY_SOURCE + source,
                        summary=summary,
                        rationale=rationale,
                        next_step=None,
                        classification=record.classification,
                        created_at=record.created_at,
                        relevance_score=hits[record.record_id][1],
                        truncated=cut_summary or cut_rationale,
                        origin=MemoryOrigin.EXPLICIT_USER if as_rule else MemoryOrigin.INFERRED,
                )))
            # I18: whole lines by kind priority, rank order within a kind;
            # the header and the legacy lines already in the prompt go first.
            # A reserve past the budget raises: no typed memory (fail closed).
            packed, dropped = memory_retrieval.pack_for_budget(
                candidates,
                kind_of=lambda candidate: candidate[0],
                cost=lambda candidate: _memory_line_tokens(candidate[1]),
                reserved=_MEMORY_BLOCK_HEADER_TOKENS + sum(map(_memory_line_tokens, items)),
            )
            # No detail field exists on the snapshot (no ALTER): a dropped
            # record shows only as the truncated flag.
            truncated = truncated or bool(dropped)
            typed_items: list[tuple[MemoryRecordKind, RetrievedMemoryItem]] = []
            for kind, item in packed:
                if used + len(item.summary) + len(item.rationale) > RETRIEVAL_MAX_CHARACTERS:
                    truncated = True
                    break
                used += len(item.summary) + len(item.rationale)
                truncated = truncated or item.truncated
                typed_items.append((kind, item))
            items.extend(item for _kind, item in typed_items)
            result = self._validated_retrieved_context(
                RetrievedContext(
                    items=tuple(items),
                    candidate_count=legacy.candidate_count
                    + sum(1 for _view, count in hits.values() if count),
                    character_count=used,
                    truncated=truncated,
                )
            )
        except Exception:  # noqa: BLE001 - informational context; fail closed to none
            if delivered is not None:
                delivered[_MEMORY_UNKNOWN] = None  # I22: unknown is not "no memory"
            return legacy
        if delivered is not None:
            delivered.update((item.record_id, kind) for kind, item in typed_items)
        return result

    # ------------------------------------------------------------------
    # V2.2 SKCORE. A matched skill runs as an ordinary chain, behind the flag.
    #
    # A skill is a PROCEDURE, never authority (S1): its steps become the
    # declared steps of a chain in a fresh session, and each step is an
    # ordinary task through _advance / the execution barrier / approval,
    # unchanged (S2). The user's task is the "anchor": it waits while the
    # chain runs and closes when the chain stops.
    # ------------------------------------------------------------------

    def _skills_on(self) -> bool:
        return self.settings.skills_enabled is True and self.skill_store is not None

    @staticmethod
    def _skill_state(task: Task | None) -> dict[str, Any]:
        state = task.preferences.get(_SKILL_RUN_KEY) if task is not None else None
        return state if isinstance(state, dict) else {}

    @staticmethod
    def _skill_ident(skill: Any, revalidate: bool = False) -> dict[str, Any]:
        return {
            "skill_id": skill.skill_id,
            "version": skill.version,
            "name": skill.name,
            "origin": skill.provenance.origin.value,
            "revalidate": revalidate,
        }

    def _skill_route(
        self, session: SessionState, task: Task, request: str | None = None
    ) -> AgentRun | None:
        """Match a NEW task against the visible skills; ``None`` runs it as usual.

        Only a fit (near-identical request) is used, announced and continued
        unless declined (D6). A stale skill that would fit is announced and
        waits for the user's use or skip, never used automatically (S12). The
        best similar skill is only ASKED about, once: it runs solely on the
        user's "use" answer; any other answer runs the task without it, and a
        skill this session already asked about or declined is not asked
        again. Values are stripped before matching (D18). Any fault: no skill
        and no question.
        """
        if (
            not self._skills_on()
            or session.chain is not None
            or session.objective.startswith(_SKILL_SESSION_PREFIX)
            or task.preferences.get("needs_clarification")
            # Steps are built INTERNAL; a more sensitive task keeps its own
            # classification gates by never becoming a skill run.
            or task.scope.data_classification
            not in (DataClassification.PUBLIC, DataClassification.INTERNAL)
        ):
            return None
        try:
            text = "\n".join((task.objective, task.scope.target))
            text = _without_params(text, _find_params(text))
            entries: dict[str, SkillWithState] = {}
            for listed in self.skill_store.list_skills(session.project_id):
                history = self.skill_store.history(listed.skill.skill_id, session.project_id)
                skill = None if history is None else skill_lifecycle.usable_skill(history)
                if skill is not None:
                    entries[skill.skill_id] = SkillWithState(
                        skill=skill,
                        status=skill_lifecycle.status(history),
                        health=skill_lifecycle.health(history),
                    )
            result = match_skills(text, entries.values(), session.project_id, request=request)
            stale = stale_kind = None
            for candidate in result.needs_revalidation[:1]:
                entry = entries[candidate.skill_id]
                as_active = replace(entry, status=SkillStatus.ACTIVE)
                stale = entry.skill
                stale_kind = match_skills(
                    text, (as_active,), session.project_id, request=request
                ).kind
            asked = (
                self._skills_asked(session, task)
                if MatchKind.SIMILAR in (result.kind, stale_kind)
                else set()
            )
            similar = None
            if result.kind is MatchKind.SIMILAR and result.best is not None:
                if result.best.skill.skill_id not in asked:
                    similar = result.best.skill
            if stale_kind is not MatchKind.FIT and (
                similar is not None
                or stale_kind is not MatchKind.SIMILAR
                or stale.skill_id in asked
            ):
                # A stale paraphrase is still only asked about, below the
                # active similar skill and once per session.
                stale = None
        except Exception:  # noqa: BLE001 - matching is advice; fail closed to no skill
            return None
        if result.kind is MatchKind.FIT and result.best is not None:
            # A fit runs on the spans the user typed only, never re-derived from
            # the model's objective or target; none bound binds nothing (CDXINT54H M1).
            inputs = dict(result.best.inputs)
            return self._skill_delegate(session, task, result.best.skill, inputs)
        if stale is not None:
            task.preferences[_SKILL_RUN_KEY] = {**self._skill_ident(stale), "state": "stale"}
            task.preferences["needs_clarification"] = True
            task.preferences["clarification_question"] = (
                f'Bu iş için "{stale.name}" becerisi var ama eskimiş; önce yeniden '
                "doğrulanması gerekir. Beceriyi kullanayım mı, becerisiz mi çalışayım?"
            )
            self._checkpoint(
                session, task, "skill_stale_announced", self._skill_ident(stale)
            )
            return self._advance(session, task, None)
        if similar is not None:
            task.preferences[_SKILL_RUN_KEY] = {**self._skill_ident(similar), "state": "similar"}
            task.preferences["needs_clarification"] = True
            task.preferences["clarification_question"] = (
                f'Bu iş için "{similar.name}" becerisi var. '
                "Kullanayım mı, becerisiz mi çalışayım?"
            )
            self._checkpoint(
                session, task, "skill_similar_asked", self._skill_ident(similar)
            )
            return self._advance(session, task, None)
        return None

    def _skills_asked(self, session: SessionState, task: Task) -> set[str]:
        """Skills this session already asked about (unanswered or answered
        without "use") or declined; they are not suggested again. Raises on
        any fault, which the caller turns into no skill and no question.

        ponytail: scans the newest VISIBILITY_MAX_LIMIT tasks of the session;
        a session-level record if sessions ever grow past that.
        """
        asked: set[str] = set()
        for summary in self.memory.list_tasks(session.id, VISIBILITY_MAX_LIMIT):
            if summary.id == task.id:
                continue
            state = self._skill_state(self.memory.load_task(summary.id))
            if state.get("state") in ("similar", "declined"):
                asked.add(str(state.get("skill_id")))
        return asked

    def _skill_inputs(self, skill: Any, task: Task) -> dict[str, str]:
        """The skill's inputs from the values the user typed, by kind, in order.

        An input is named after its kind (``url``, ``url_2``, ...). When
        exactly one required input is still missing, a clarification answer
        is taken whole. ``plan_steps`` re-validates every value.
        """
        answer = " ".join(str(task.preferences.get("clarification") or "").split())
        # An explicit use's message is the command, never a value (SKEXPLICIT);
        # a fit's values were the user's own spans, so only an answer adds one.
        state = self._skill_state(task)
        explicit = state.get("explicit") is True or state.get("fit") is True
        text = answer if explicit else "\n".join((task.objective, task.scope.target, answer))
        found: dict[str, list[str]] = {}
        for param in _find_params(text):
            bucket = found.setdefault(param.kind, [])
            if param.value.strip() not in bucket:
                bucket.append(param.value.strip())
        inputs: dict[str, str] = {}
        for spec in skill.inputs:
            bucket = found.get(spec.name.split("_")[0])
            if bucket:
                inputs[spec.name] = bucket.pop(0)
        missing = [s.name for s in skill.inputs if s.required and s.name not in inputs]
        if len(missing) == 1 and answer:
            inputs[missing[0]] = answer
        return inputs

    def _skill_catalog(self) -> dict[str, str]:
        """Core's capability -> action catalog, only what a connector serves."""
        served: set[str] = set()
        for name in self.registry.list_names():
            served.update(self.registry.get(name).manifest.capabilities)
        return {
            capability: hint.action
            for capability, hint in skill_intent.NL_CAPABILITIES.items()
            if capability in served
        }

    def _skill_chain(
        self, skill: Any, inputs: dict[str, str], project_id: str | None
    ) -> ChainState | None:
        """``skill`` planned and declared as one chain (the use path), or
        ``None``; ``plan_steps`` raises its refusals."""
        steps = plan_steps(skill, inputs, SkillPlanContext(project_id, self._skill_catalog()))
        # Targets are declared in the form a stored step task carries
        # (persistence normalizes the scope), or no step could be bound.
        return ChainState.declared(
            chain_steps_from_declaration(
                [{**step.to_dict(), "target": normalize_locator(step.target)} for step in steps]
            )
        )

    def _skill_plannable(self, draft: SkillDraft) -> bool:
        """a6: the use path's plan, dry-run on ``draft`` with a sample value
        per input kind. A draft Core could never run (more steps than one
        chain, a capability outside the catalog, anything the chain grammar
        refuses) is never offered. Any fault: not plannable."""
        try:
            parent = draft.provenance.parent_version
            skill = Skill(
                skill_id=draft.target_skill_id or "dry_run",
                # A new skill (taught or adapted) starts at 1; a version follows its parent.
                version=1 if draft.target_skill_id is None else parent + 1,
                name=draft.name,
                summary=draft.summary,
                scope=draft.scope,
                inputs=draft.inputs,
                steps=draft.steps,
                checks=draft.checks,
                provenance=draft.provenance,
            )
            inputs = {
                spec.name: _SKILL_SAMPLE_VALUES.get(spec.name.split("_")[0], "a")
                for spec in draft.inputs
            }
            return self._skill_chain(skill, inputs, draft.scope.project_id) is not None
        except Exception:  # noqa: BLE001 - fail closed: an unplannable draft is not offered
            return False

    def _skill_delegate(
        self, session: SessionState, task: Task, skill: Any, inputs: dict[str, str] | None = None
    ) -> AgentRun:
        """Plan ``skill`` for ``task`` and run it as an ordinary chain.

        Missing inputs are asked for as a normal clarification. A refused
        plan or chain runs the task without the skill.
        """
        try:
            bound = () if inputs is None else (inputs,)
            return self._skill_delegate_unguarded(session, task, skill, *bound)
        except _LifecycleLost:
            raise
        except Exception:
            # SKEXPLICITFIX2: an explicit anchor not yet stored as "delegated"
            # is ended, never left for resume() to advance as an ordinary task.
            stored = self.memory.load_task(task.id)
            if (
                self._skill_state(task).get("explicit") is True
                and stored is not None
                and not is_terminal(stored)
                and self._skill_state(stored).get("state") != "delegated"
            ):
                task.preferences[_SKILL_RUN_KEY] = {"state": "not_used", "explicit": True}
                self._skill_explicit_end(
                    session, task, TaskStatus.FAILED, LoopStage.FAILED, "skill_not_used"
                )
            raise

    def _skill_delegate_unguarded(
        self, session: SessionState, task: Task, skill: Any, inputs: dict[str, str] | None = None
    ) -> AgentRun:
        prior = self._skill_state(task)
        ident = self._skill_ident(skill, bool(prior.get("revalidate")))
        if prior.get("explicit") is True:
            ident["explicit"] = True
        if inputs is not None or prior.get("fit") is True:
            ident["fit"] = True
        if inputs is None:
            inputs = self._skill_inputs(skill, task)
        try:
            chain = self._skill_chain(skill, inputs, session.project_id)
        except MissingInputsError as missing:
            task.preferences[_SKILL_RUN_KEY] = {**ident, "state": "needs_inputs"}
            task.preferences["needs_clarification"] = True
            task.preferences["clarification_question"] = (
                f'"{skill.name}" becerisi için şu bilgiler gerekli: '
                + ", ".join(missing.missing)
            )
            task.preferences.pop("clarification", None)
            self._checkpoint(
                session, task, "skill_needs_inputs", {**ident, "missing": list(missing.missing)}
            )
            return self._advance(session, task, None)
        except Exception:  # noqa: BLE001 - a refused plan is no skill, never a failure
            chain = None
        if chain is None:
            return self._skill_not_used(session, task)
        # ONE runner per task (a fixed id), so a repeated use/answer joins the
        # chain already declared instead of starting the same work twice.
        objective = _SKILL_SESSION_PREFIX + task.id
        runner = self.memory.load_session(str(uuid5(NAMESPACE_URL, objective)))
        if runner is None:
            runner = SessionState(
                objective=objective,
                id=str(uuid5(NAMESPACE_URL, objective)),
                project_id=session.project_id,
            )
            self.memory.save_session(runner)
        if runner.objective != objective or runner.project_id != session.project_id:
            return self._skill_not_used(session, task)
        if self.memory.declare_chain_if_absent(runner.id, chain) not in ("declared", "occupied"):
            return self._skill_not_used(session, task)
        for key in _SKILL_QUESTION_KEYS:
            task.preferences.pop(key, None)
        task.preferences[_SKILL_RUN_KEY] = {
            **ident, "state": "delegated", "chain_session_id": runner.id
        }
        self._checkpoint(
            session,
            task,
            "skill_announced",
            {
                **ident,
                "chain_session_id": runner.id,
                "message": f'Bu iş için "{skill.name}" becerisini kullanıyorum',
            },
        )
        return self._skill_paused_view(task, self.run_chain(runner.id)[0])

    def _skill_not_used(self, session: SessionState, task: Task) -> AgentRun:
        for key in _SKILL_QUESTION_KEYS:
            task.preferences.pop(key, None)
        if self._skill_state(task).get("explicit") is True:
            # An explicit use has no work of its own to fall back to: the
            # anchor fails and nothing runs. Not a use: no skill event (D16).
            task.preferences[_SKILL_RUN_KEY] = {"state": "not_used", "explicit": True}
            return self._skill_explicit_end(
                session, task, TaskStatus.FAILED, LoopStage.FAILED, "skill_not_used"
            )
        task.preferences[_SKILL_RUN_KEY] = {"state": "not_used"}
        return self._advance(session, task, None)

    def _skill_explicit_end(
        self,
        session: SessionState,
        task: Task,
        status: TaskStatus,
        stage: LoopStage,
        event_type: str,
    ) -> AgentRun:
        """Close an explicit use's anchor without running anything."""
        task.status, task.stage = status, stage
        if session.active_task_id == task.id:
            session.active_task_id = None
        self._checkpoint(session, task, event_type, task.preferences[_SKILL_RUN_KEY])
        if status is TaskStatus.FAILED:
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, SKILL_REFUSED_UNPLANNABLE, session
            )
        return AgentRun(terminal_run_status(task), session, task)

    def _skill_reload(self, session: SessionState, state: dict[str, Any]) -> Any | None:
        """The exact recorded version, if still usable here; a stale skill
        only for a run the user asked to revalidate (S12)."""
        if not self._skills_on():
            return None
        try:
            history = self.skill_store.history(state["skill_id"], session.project_id)
            skill = None if history is None else skill_lifecycle.usable_skill(history)
            stale = history is not None and skill_lifecycle.status(history) is SkillStatus.STALE
        except Exception:  # noqa: BLE001 - an unreadable skill is no skill
            return None
        if skill is None or skill.version != state.get("version"):
            return None
        return None if stale and state.get("revalidate") is not True else skill

    def _skill_retry(self, session: SessionState, task: Task) -> AgentRun:
        """The user answered the missing-inputs question: plan again."""
        skill = self._skill_reload(session, self._skill_state(task))
        if skill is None:
            return self._skill_not_used(session, task)
        return self._skill_delegate(session, task, skill)

    def _skill_progress(self, session: SessionState, task: Task) -> AgentRun:
        runner = self.memory.load_session(
            str(self._skill_state(task).get("chain_session_id") or "")
        )
        if runner is None or runner.objective != _SKILL_SESSION_PREFIX + task.id:
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, "This task's skill run was not found.", session
            )
        return self._skill_paused_view(task, self.run_chain(runner.id)[0])

    def _skill_owned(
        self, session_id: str, task_id: str
    ) -> tuple[SessionState | None, Task | None, AgentRun | None]:
        session = self.memory.load_session(session_id)
        task = self.memory.load_task(task_id)
        if session is None or task is None or self.memory.task_session_id(task_id) != session_id:
            return None, None, self._input_failure(
                task, ErrorCode.TASK_NOT_FOUND, "Session or task was not found.", session
            )
        return session, task, None

    def _skill_resolve(self, ref: Any, project_id: str | None) -> tuple[Any | None, str]:
        """``(skill, "")`` for the skill ``ref`` names in ``project_id`` (its
        id, or its name compared folded: case, Turkish i, diacritics), else
        ``(None, reason)``. Only what an implicit FIT may use is returned: the
        active approved version of an enabled, in-scope, not stale skill."""
        if not self._skills_on():
            return None, SKILL_REFUSED_OFF
        if type(ref) is not str or not ref.split():
            return None, SKILL_REFUSED_UNKNOWN
        ref = " ".join(ref.split())
        wanted = fold_token(ref)

        def named(listed: Any) -> list[Any]:
            return [
                item.skill for item in listed
                if item.skill.skill_id == ref or fold_token(item.skill.name) == wanted
            ]

        try:
            listed = self.skill_store.list_skills(project_id)
            found = named(listed)
            if len(found) > 1:
                both = ", ".join(skill.name for skill in found[:3])
                return None, f"{SKILL_REFUSED_AMBIGUOUS} Adaylar: {both}"
            if not found:
                # In scope but never listed: no approved active version.
                if ID_PATTERN.fullmatch(ref) and self.skill_store.history(ref, project_id):
                    return None, SKILL_REFUSED_UNAPPROVED
                others = [p.id for p in self.memory.list_projects() if p.id != project_id]
                if any(named(self.skill_store.list_skills(other)) for other in others):
                    return None, SKILL_REFUSED_SCOPE
                names = {fold_token(item.skill.name): item.skill.name for item in listed}
                close = [names[n] for n in names if wanted in n]
                close += [names[n] for n in difflib.get_close_matches(wanted, names, n=3, cutoff=0.6)]
                close = list(dict.fromkeys(close))[:3]
                return None, SKILL_REFUSED_UNKNOWN + (
                    f" Yakın adlar: {', '.join(close)}" if close else ""
                )
            history = self.skill_store.history(found[0].skill_id, project_id)
            skill = None if history is None else skill_lifecycle.usable_skill(history)
            state = None if history is None else skill_lifecycle.status(history)
        except Exception:  # noqa: BLE001 - an unreadable skill is no skill
            return None, SKILL_REFUSED_UNKNOWN
        if state is SkillStatus.DISABLED:
            return None, SKILL_REFUSED_DISABLED
        if state is SkillStatus.STALE:
            return None, SKILL_REFUSED_STALE
        if skill is None or state is not SkillStatus.ACTIVE:
            return None, SKILL_REFUSED_UNAPPROVED
        return skill, ""

    def run_skill(
        self,
        ref: str,
        project_id: str | None = None,
        session_id: str | None = None,
        text: str = "",
    ) -> AgentRun:
        """V2.2 SKEXPLICIT. The user names one skill to run ("/beceri <ad>").

        Resolved first: a refusal creates no session or task and runs
        nothing. Then exactly the implicit FIT path (``_skill_delegate``): the
        same announcement, missing-inputs question and fresh session, every
        step an ordinary task through policy and approval. Naming a skill is
        never an approval: no grant is passed, made or pre-filled here.
        """
        session = None
        if session_id is not None:
            session = self.memory.load_session(session_id)
            if session is None:
                return self._input_failure(
                    None, ErrorCode.UNKNOWN_SESSION, f"Unknown session: {session_id}"
                )
            # A skill run inside a chain or another skill run: like _skill_route, never.
            if session.chain is not None or session.objective.startswith(_SKILL_SESSION_PREFIX):
                return self._input_failure(
                    None, ErrorCode.INVALID_TASK, SKILL_REFUSED_SESSION, session
                )
            if project_id is None:
                project_id = session.project_id
        skill, reason = self._skill_resolve(ref, project_id)
        if skill is None:
            return self._input_failure(None, ErrorCode.INVALID_TASK, reason, session)
        # The anchor stands for the skill's first step; it never runs itself.
        action = self._skill_catalog().get(skill.steps[0].capability) if skill.steps else None
        if action is None:
            return self._input_failure(
                None, ErrorCode.INVALID_TASK, SKILL_REFUSED_UNPLANNABLE, session
            )
        task = Task(
            objective=" ".join(str(text).split()) or f"/beceri {skill.name}",
            capability=skill.steps[0].capability,
            scope=ActionScope(action=action),
            project_id=project_id,
        )
        if session is None:
            session = self.start_session(task.objective)
        barrier = self._execution_barrier(session, task)
        if barrier is not None:
            return barrier
        binding_failure = self._bind_project(session, task)
        if binding_failure is not None:
            return binding_failure
        session.active_task_id = task.id
        session.latest_task_id = task.id
        task.preferences[_SKILL_RUN_KEY] = {"explicit": True}
        try:
            self._checkpoint(session, task, "task_registered")
            return self._skill_delegate(session, task, skill)
        except _LifecycleLost as lost:
            return lost.run

    def use_skill(self, session_id: str, task_id: str) -> AgentRun:
        """The user's "use" answer to a stale or similar skill's question.

        The ONLY way a stale skill runs: as a normal revalidation run whose
        every step still meets policy and approval (S12). The only way a
        similar skill runs: as a normal run with the same approvals; one that
        went stale meanwhile is not used.
        """
        session, task, failure = self._skill_owned(session_id, task_id)
        if failure is not None:
            return failure
        state = self._skill_state(task)
        if (
            state.get("state") not in ("stale", "similar")
            or task.status is not TaskStatus.AWAITING_CLARIFICATION
            or task.stage is not LoopStage.CLARIFY_OR_ASSUME
        ):
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, "No skill is waiting for a decision.", session
            )
        state = {**state, "revalidate": state.get("state") == "stale"}
        for key in _SKILL_QUESTION_KEYS:
            task.preferences.pop(key, None)
        task.preferences[_SKILL_RUN_KEY] = state
        task.status = TaskStatus.PENDING
        try:
            self._checkpoint(session, task, "skill_use_requested", state)
            skill = self._skill_reload(session, state)
            if skill is None:
                return self._skill_not_used(session, task)
            return self._skill_delegate(session, task, skill)
        except _LifecycleLost as lost:
            return lost.run

    def decline_skill(self, session_id: str, task_id: str) -> AgentRun:
        """The user declined the announced skill: run the task without it (D6).

        A decline is not a use, so no skill event is written (D16). A started
        chain stops (its live step is cancelled; completed steps stay).
        """
        session, task, failure = self._skill_owned(session_id, task_id)
        if failure is not None:
            return failure
        state = self._skill_state(task)
        if (
            state.get("state") not in ("delegated", "stale", "similar", "needs_inputs")
            or is_terminal(task)
        ):
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, "This task has no skill to decline.", session
            )
        if state.get("state") == "delegated":
            # The chain must really stop before the task runs without it, or
            # the same work could happen twice. Anything else refuses.
            refusal = self._skill_stop(session, task, state)
            if refusal is not None:
                return refusal
        for key in _SKILL_QUESTION_KEYS:
            task.preferences.pop(key, None)
        if task.status is TaskStatus.AWAITING_CLARIFICATION:
            task.status = TaskStatus.PENDING
        task.preferences[_SKILL_RUN_KEY] = {**state, "state": "declined"}
        try:
            if state.get("explicit") is True:
                # SKEXPLICIT: nothing to run without the skill; a decline
                # ends the use as cancelled, never as a failure (D16).
                return self._skill_explicit_end(
                    session, task, TaskStatus.CANCELLED, LoopStage.CANCELLED, "skill_declined"
                )
            self._checkpoint(session, task, "skill_declined", task.preferences[_SKILL_RUN_KEY])
        except _LifecycleLost as lost:
            return lost.run
        return self._advance(session, task, None)

    def _skill_stop(
        self, session: SessionState, task: Task, state: dict[str, Any]
    ) -> AgentRun | None:
        """Cancel the skill chain of ``task``; ``None`` only when it stopped."""
        runner = self.memory.load_session(str(state.get("chain_session_id") or ""))
        if (
            runner is None
            or runner.objective != _SKILL_SESSION_PREFIX + task.id
            or runner.chain is None
        ):
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, "This task's skill run cannot be found.", session
            )
        chain = runner.chain
        if chain.status is not ChainStatus.ACTIVE:
            self._skill_run_finished(runner)
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, "The skill run already ended.", session
            )
        bound = chain.step_task_ids[chain.cursor] if chain.cursor < len(chain.step_task_ids) else ""
        if bound:
            stopped = self.cancel(runner.id, bound)
            if stopped.task is None or stopped.task.status is not TaskStatus.CANCELLED:
                return self._input_failure(
                    task,
                    ErrorCode.INVALID_TASK,
                    "The current skill step could not be stopped; the skill was not declined.",
                    session,
                )
        if self.memory.cancel_chain(runner.id, chain.id) != "cancelled":
            return self._input_failure(
                task, ErrorCode.INVALID_TASK, "The skill run could not be stopped.", session
            )
        return None

    def _skill_cancel_run(self, session_id: str, task_id: str) -> AgentRun | None:
        """The user cancels a delegated task: its skill chain stops first.

        The chain is cancelled so storage refuses any later step, the live
        step goes through its own ordinary cancel, and the task ends CANCELLED
        with ``skill_run_finished`` (outcome cancelled). While that step is
        still executing the task reports CANCELLING and is closed when the
        step concludes. Not behind the flag: a stop control always stops.
        ``None``: nothing proven here, the ordinary cancellation decides.
        """
        try:
            if self.memory.task_session_id(task_id) != session_id:
                return None
            task = self.memory.load_task(task_id)
            state = self._skill_state(task)
            if task is None or is_terminal(task) or state.get("state") != "delegated":
                return None
            runner = self.memory.load_session(str(state.get("chain_session_id") or ""))
        except Exception:  # noqa: BLE001 - an unreadable row proves nothing; cancel decides
            return None
        if (
            runner is None
            or runner.objective != _SKILL_SESSION_PREFIX + task_id
            or runner.chain is None
        ):
            return None
        # The chain first, so storage refuses any step materialized from now;
        # then whatever step is bound at the cursor as storage holds it NOW.
        if runner.chain.status is ChainStatus.ACTIVE:
            self.memory.cancel_chain(runner.id, runner.chain.id)
        runner = self.memory.load_session(runner.id)
        chain = None if runner is None else runner.chain
        if chain is not None and chain.status is ChainStatus.CANCELLED:
            bound = chain.step_task_ids[chain.cursor] if chain.cursor < len(chain.step_task_ids) else ""
            if bound:
                stopped = self.cancel(runner.id, bound)
                if stopped.task is None or not is_terminal(stopped.task):
                    # In flight: its execution owner concludes it, and the
                    # run_chain that drives it closes the task; CANCELLED now
                    # would claim the work stopped (S2A).
                    return AgentRun(RunStatus.CANCELLING, self.memory.load_session(session_id), task)
        self._skill_run_finished(runner)
        return None

    def _skill_anchor_pausing(self, session: SessionState, chain: ChainState) -> bool:
        """DFPAUSE: True when a skill runner's anchor asked to pause and the
        next step is not yet bound, so no new step starts. A bound step paused
        with the anchor and stops at its own boundary inside resume."""
        if chain.cursor < len(chain.step_task_ids) and chain.step_task_ids[chain.cursor]:
            return False
        return self._skill_anchor_paused(session)

    def _skill_anchor_paused(self, session: SessionState) -> bool:
        """DFPAUSEFIX: True when this skill runner's anchor asked to pause."""
        anchor_id = self._skill_runner_anchor(session)
        if not anchor_id:
            return False
        owner = self.memory.task_session_id(anchor_id)
        return owner is not None and self.memory.execution_pause_requested(owner, anchor_id)

    def _skill_anchor_settle_pause(self, final: SessionState | None) -> None:
        """DFPAUSE: the anchor's own loop is not running while its chain is, so
        the driver turns a still-pending pause into PAUSED once it stopped."""
        anchor_id = self._skill_runner_anchor(final)
        if final is None or not anchor_id:
            return
        anchor = self.memory.load_task(anchor_id)
        if anchor is None or anchor.status is not TaskStatus.PAUSE_REQUESTED:
            return
        owner = self.memory.load_session(self.memory.task_session_id(anchor.id) or "")
        if owner is None:
            return
        anchor.status = TaskStatus.PAUSED
        try:
            self._checkpoint(owner, anchor, "task_paused")
        except _LifecycleLost:
            return  # a terminal writer (a cancel) won; nothing is left to pause
        # DFPAUSEFIX: a bound step that was asked to pause and is not executing
        # pauses with its anchor; one still in flight or in doubt keeps its state.
        chain = final.chain
        bound = chain.step_task_ids[chain.cursor] if chain and chain.cursor < len(chain.step_task_ids) else ""
        step = self.memory.load_task(bound) if bound else None
        if step is None or step.status is not TaskStatus.PAUSE_REQUESTED or any(
            a.state in (AttemptState.IN_FLIGHT, AttemptState.UNKNOWN_OUTCOME)
            for a in self.memory.execution_attempts(step.id)
        ):
            return
        step.status = TaskStatus.PAUSED
        try:
            self._checkpoint(final, step, "task_paused")
        except _LifecycleLost:
            pass

    def _skill_paused_view(self, task: Task, run: AgentRun) -> AgentRun:
        """DFPAUSE: report a delegated anchor that paused as paused, not as the
        last step the chain touched."""
        fresh = self.memory.load_task(task.id)
        owner = self.memory.load_session(self.memory.task_session_id(task.id) or "")
        if fresh is None or owner is None:
            return run
        if run.task is None and fresh.status is TaskStatus.CANCELLED:
            # DFPAUSEFIX: no step ran because the task was cancelled; say so.
            return AgentRun(RunStatus.CANCELLED, owner, fresh)
        if fresh.status not in _PAUSE_STATUSES:
            return run
        return AgentRun(RunStatus.AWAITING_CLARIFICATION, owner, fresh)

    def _skill_halt(self, session: SessionState, chain: ChainState) -> bool:
        """True when a skill runner must not start its next step.

        That is once its task was cancelled or ended, or skills were turned
        off; the chain is then cancelled and the task closed (stopped when only
        the flag went off). A step already bound is in flight and is not judged
        here: it settles through its normal path (resume, approval, cancel).
        """
        if not session.objective.startswith(_SKILL_SESSION_PREFIX):
            return False
        if chain.cursor < len(chain.step_task_ids) and chain.step_task_ids[chain.cursor]:
            return False
        try:
            anchor = self.memory.load_task(session.objective[len(_SKILL_SESSION_PREFIX):])
        except Exception:  # noqa: BLE001 - an unreadable task is not a live run; halt
            anchor = None
        state = self._skill_state(anchor)
        live = (
            anchor is not None
            and not is_terminal(anchor)
            and state.get("state") == "delegated"
            and state.get("chain_session_id") == session.id
        )
        if live and self._skills_on():
            return False
        self.memory.cancel_chain(session.id, chain.id)
        if live:  # only the flag went off; an ended task has nothing to close
            self._skill_run_finished(self.memory.load_session(session.id), stopped=True)
        return True

    def _skill_run_finished(self, final: SessionState | None, stopped: bool = False) -> None:
        """Close the anchor once its skill chain stopped, then record the use.

        Once only: the anchor's terminal checkpoint is the guard. A cancelled
        chain (decline, a denied approval, a cancel, skills turned off:
        ``stopped``) is not a use and writes no event (D16); usage history
        never blocks or approves anything.
        """
        if (
            final is None
            or final.chain is None
            or not final.objective.startswith(_SKILL_SESSION_PREFIX)
        ):
            return
        outcome = final.chain.status
        ends = {
            ChainStatus.COMPLETED: (TaskStatus.COMPLETED, LoopStage.COMPLETED),
            ChainStatus.FAILED: (TaskStatus.FAILED, LoopStage.FAILED),
            ChainStatus.CANCELLED: (TaskStatus.CANCELLED, LoopStage.CANCELLED),
        }
        if outcome not in ends:
            return
        anchor = self.memory.load_task(final.objective[len(_SKILL_SESSION_PREFIX):])
        state = self._skill_state(anchor)
        if (
            anchor is None
            or is_terminal(anchor)
            or state.get("state") != "delegated"
            or state.get("chain_session_id") != final.id
        ):
            return
        owner = self.memory.load_session(self.memory.task_session_id(anchor.id) or "")
        if owner is None:
            return
        if outcome is not ChainStatus.CANCELLED and self._skills_on():
            # Before the anchor closes (it carries the offer) and before this
            # run's use events (lessons need the health BEFORE the run).
            try:
                history = self.skill_store.history(state["skill_id"], owner.project_id)
                skill = self._skill_version_of(history, state.get("version"))
                health = None if skill is None else skill_lifecycle.health(history)
            except Exception:  # noqa: BLE001 - an unreadable skill teaches nothing
                history = skill = health = None
            if skill is not None:
                learned = self._skill_learn(
                    self._skill_chain_summary(final, anchor.objective, state, anchor=anchor),
                    skill=skill,
                    history=history,
                    health=health,
                )
                try:
                    self._skill_offer(owner, anchor, learned)
                except _LifecycleLost:
                    return
        anchor.status, anchor.stage = ends[outcome]
        label = "stopped" if stopped and outcome is ChainStatus.CANCELLED else outcome.value
        try:  # b1: the "N ders kullanıldı" count; a notice, never blocking
            lessons_used = self.skill_store.lessons_used(anchor.id)
        except Exception:  # noqa: BLE001
            lessons_used = 0
        anchor.preferences[_SKILL_RUN_KEY] = {
            **state, "state": "finished", "outcome": label, "lessons_used": lessons_used
        }
        if owner.active_task_id == anchor.id:
            owner.active_task_id = None
        try:
            self._checkpoint(
                owner, anchor, "skill_run_finished", anchor.preferences[_SKILL_RUN_KEY]
            )
        except _LifecycleLost:
            return
        if outcome is ChainStatus.CANCELLED or not self._skills_on():
            return
        try:
            history = self.skill_store.history(state["skill_id"], owner.project_id)
            if history is None:
                return
            for event in skill_lifecycle.use_events(
                history, state["version"], outcome is ChainStatus.COMPLETED, utc_now()
            ):
                self.skill_store.append_event(event)
        except Exception:  # noqa: BLE001 - usage history is advisory, never blocking
            return

    # ------------------------------------------------------------------
    # V2.2 SKLEARN. Learning from a finished run, behind the flag.
    #
    # Proposals and advice only (S5): a run may leave PENDING drafts and
    # advisory, removable lessons. A draft becomes a skill solely through
    # SkillStore.approve_draft from the user's action (the app API), never
    # here. Every record passes skill_filter first (S7); nothing here raises
    # into the loop except a lost checkpoint, like every other checkpoint.
    # ------------------------------------------------------------------

    def _skill_run_summary(
        self,
        run_id: str,
        task_text: str,
        project_id: str | None,
        status: str,
        steps: Sequence[tuple[Task, str]],
        state: dict[str, Any],
        correction: str | None = None,
    ) -> RunSummary | None:
        """THE one map from a finished Core run to ``skill_types.RunSummary``.

        ``steps`` pairs each step task with its final status value; the run
        and step outcomes are Core's own status values. D19: every character
        skill_types refuses is stripped from copied text. A run that still
        cannot be represented, or that touched anything more sensitive than
        INTERNAL, is not learned from (``None``).
        """
        outcomes = {item.value for item in RunOutcome}

        def fit(text: str, limit: int) -> str:
            # Refused, not cut: a cut could leave a secret fragment the
            # filter no longer recognises.
            text = _visible(text)
            if len(text) > limit:
                raise ValueError("too long to learn from")
            return text

        try:
            if any(t.scope.data_classification not in _SKILL_LEARN_CLASSES for t, _ in steps):
                return None
            return RunSummary(
                run_id=run_id,
                task_text=fit(task_text, LONG_TEXT_MAX),
                project_id=project_id,
                status=RunOutcome(status),
                steps=tuple(
                    RunStep(
                        action=fit(t.objective, TEXT_MAX),
                        capability=t.capability if ID_PATTERN.fullmatch(t.capability or "") else None,
                        outcome=RunOutcome(value),
                        error=None,
                    )
                    for t, value in steps
                    if value in outcomes
                ),
                user_correction=(
                    None if correction is None else fit(correction, LONG_TEXT_MAX)
                ),
                matched_skill=(
                    SkillRef(skill_id=state["skill_id"], version=state["version"])
                    if state.get("skill_id")
                    else None
                ),
            )
        except Exception:  # noqa: BLE001 - D19: not representable, not captured
            return None

    def _skill_chain_summary(
        self,
        final: SessionState,
        task_text: str,
        state: dict[str, Any],
        correction: str | None = None,
        anchor: Task | None = None,
    ) -> RunSummary | None:
        try:
            tasks = [self.memory.load_task(item) for item in final.chain.step_task_ids if item]
        except Exception:  # noqa: BLE001 - an unreadable step teaches nothing
            return None
        if (anchor is not None
                and anchor.scope.data_classification not in _SKILL_LEARN_CLASSES):
            # The user's own task text is learned from too: same ceiling.
            return None
        return self._skill_run_summary(
            final.id,
            task_text,
            final.project_id,
            final.chain.status.value,
            [(t, t.status.value) for t in tasks if t is not None],
            state,
            correction,
        )

    @staticmethod
    def _skill_version_of(history: Any, version: Any) -> Any | None:
        if history is None:
            return None
        return next((skill for skill in history.versions if skill.version == version), None)

    @staticmethod
    def _skill_keep(add: Callable[[Any], bool], record: Any) -> bool | None:
        """S7 first, then the store (which filters again). True stored, False
        already there, ``None`` refused or failed: dropped, and counted."""
        try:
            if check_fields(_text_fields(record.to_dict())).allowed:
                return add(record)
        except Exception:  # noqa: BLE001 - a record that cannot be kept is dropped
            pass
        return None

    @staticmethod
    def _skill_version_draft(run: RunSummary, skill: Any, history: Any, now: str) -> SkillDraft:
        """The next version of the EXACT version used, as a PENDING proposal
        (``version_after_failure``) from a corrected, completed run; that
        version and every older one stay."""
        if skill.scope.project_id == run.project_id:
            # A correction's words stay in the scope they were said in (D15):
            # a global skill corrected inside a project gets the generic note;
            # the project-scoped avoid lesson keeps the words.
            note = "Kullanıcı düzeltmesi: «" + " ".join(run.user_correction.split())[:400] + "»"
        else:
            note = "Kullanıcı son çalıştırmanın sonucunu düzeltti; önce sonucu doğrula."
        checks = skill.checks if note in skill.checks else (*skill.checks, note)[-MAX_CHECKS:]
        version = skill_lifecycle.next_version(
            skill,
            {"checks": checks},
            SkillOrigin.VERSION_AFTER_FAILURE,
            now,
            history=history,
            source_run_id=run.run_id,
        )
        # The note is in the id, so a correction after a failure draft (or a
        # second correction) is a new proposal, not silently ignored.
        digest = hashlib.sha256(
            f"{run.run_id}:version:{skill.skill_id}:{note}".encode("utf-8")
        ).hexdigest()
        return SkillDraft(
            draft_id="draft-" + digest[:32],
            name=version.name,
            summary=version.summary,
            scope=version.scope,
            inputs=version.inputs,
            steps=version.steps,
            checks=version.checks,
            provenance=version.provenance,
            reason=(
                f"Proposed after a finished run of version {skill.version}. "
                "Saved only if you approve this draft."
            ),
            target_skill_id=skill.skill_id,
        )

    def _skill_dedup(
        self, run: RunSummary, drafts: Sequence[SkillDraft], now: str
    ) -> list[SkillDraft]:
        """b8: check new-skill drafts against the skills in scope before offering.

        Same abstract step signature as skill X (``step_signature``; words never
        count) -> a PENDING next-version draft of X's active version; same
        family (``step_family``) but another signature -> an adaptation, a new
        skill naming X as parent. Lineage only: the user decides on the card
        and nothing approves. A declined, stale, disabled or failing X is a
        parent like any other. A brand-new draft is never offered for a
        signature a skill in scope already has: one that cannot become X's
        version (the procedure is unchanged, or a global X would take a
        project run's words, D15) is dropped. A store fault raises (the
        caller then offers nothing).
        """
        skills = sorted(
            (listed.skill for listed in self.skill_store.list_skills(run.project_id)),
            # A skill of the run's own scope first; then a stable order.
            key=lambda skill: (skill.scope.project_id != run.project_id, skill.skill_id),
        )
        kept: list[SkillDraft] = []
        for draft in drafts:
            signature = step_signature(draft.steps)
            parent = next((s for s in skills if step_signature(s.steps) == signature), None)
            same = parent is not None
            if not same:
                family = step_family(draft.steps)
                parent = next((s for s in skills if step_family(s.steps) == family), None)
            if parent is None or parent.scope.project_id != run.project_id:
                if not same:
                    kept.append(draft)
                continue
            changes = {
                "inputs": draft.inputs,
                "steps": draft.steps,
                "checks": tuple(dict.fromkeys((*parent.checks, *draft.checks)))[:MAX_CHECKS],
            }
            history = self.skill_store.history(parent.skill_id, run.project_id)
            try:
                if history is None:
                    raise SkillRecordError("the parent's history is not readable here")
                if same:
                    made = skill_lifecycle.next_version(
                        parent,
                        changes,
                        SkillOrigin.VERSION_AFTER_FAILURE,
                        now,
                        history=history,
                        source_run_id=run.run_id,
                    )
                else:
                    made = skill_lifecycle.adapt(
                        parent,
                        {**changes, "name": draft.name, "summary": draft.summary},
                        now,
                        history=history,
                        source_run_id=run.run_id,
                    )
            except SkillRecordError:
                # No version or adaptation: an identical signature offers
                # nothing; another one stays a plain new-skill draft.
                if not same:
                    kept.append(draft)
                continue
            how = "version" if same else "adaptation"
            digest = hashlib.sha256(
                f"{run.run_id}:b8-{how}:{parent.skill_id}:{draft.draft_id}".encode("utf-8")
            ).hexdigest()
            kept.append(
                SkillDraft(
                    draft_id="draft-" + digest[:32],
                    name=made.name,
                    summary=made.summary,
                    scope=made.scope,
                    inputs=made.inputs,
                    steps=made.steps,
                    checks=made.checks,
                    provenance=made.provenance,
                    reason=(
                        f"Same steps as skill version {parent.version}; proposed as its "
                        "next version from a finished run. "
                        if same
                        else f"Adapted from skill version {parent.version} (same kind of "
                        "work, other steps) from a finished run. "
                    )
                    + "Saved only if you approve this draft.",
                    target_skill_id=parent.skill_id if same else None,
                )
            )
        return kept

    def _skill_learn(
        self,
        run: RunSummary | None,
        *,
        skill: Any = None,
        history: Any = None,
        health: Any = None,
        offer: bool = True,
    ) -> dict[str, Any]:
        """Pending drafts and advisory lessons from one finished run. Never raises.

        A new-skill draft follows ``should_offer``; a skill run that completed
        and was corrected proposes the next version of the version used (a5:
        a failed run proposes none). A draft the use path could not plan is
        never stored or offered (a6).
        Suppressed task kinds (or ``global``) get no draft. Only drafts newly
        stored are returned for the offer: deterministic draft ids make the
        drafts table the record of what was offered. ``health`` is the
        skill's health BEFORE the run. A lesson the filter refuses is dropped
        and counted.
        """
        learned: dict[str, Any] = {
            "run_id": None, "draft_ids": [], "experience_ids": [], "dropped": 0
        }
        if run is None or not self._skills_on():
            return learned
        learned["run_id"] = run.run_id
        if (
            # A project skill teaches nothing outside its project (S8, D15).
            (skill is not None and skill.scope.project_id not in (None, run.project_id))
            # A chat answer is not a procedure; its words are not kept.
            or all(step.capability in (None, *CHAT_CAPABILITIES) for step in run.steps)
            # S7 on the run itself: a run that carried a secret teaches
            # nothing, even where a draft would template the value away.
            or not check_fields(_text_fields(run.to_dict())).allowed
        ):
            return learned
        now = utc_now()
        drafts: list[SkillDraft] = []
        try:
            suppressed = {
                key
                for key in (GLOBAL_SUPPRESSION, task_kind(run))
                if self.skill_store.is_suppressed(key)
            }
            if offer and should_offer(run, suppressed, ()).offer:
                drafts.extend(self._skill_dedup(run, build_drafts(run, created_at=now), now))
            if (
                offer
                and skill is not None
                and not suppressed
                # a5: only completed evidence that executed this version's
                # steps; a failed run records used_failure and nothing more.
                and run.user_correction
                and run.status is RunOutcome.COMPLETED
                and all(step.outcome is RunOutcome.COMPLETED for step in run.steps)
                and [step.capability for step in run.steps]
                == [step.capability for step in skill.steps]
            ):
                drafts.append(self._skill_version_draft(run, skill, history, now))
        except Exception:  # noqa: BLE001 - no draft is never a failure of the run
            pass
        for draft in drafts:
            if self._skill_plannable(draft) and self._skill_keep(self.skill_store.add_draft, draft):
                learned["draft_ids"].append(draft.draft_id)
        # a2: no per-lesson approval, so no external content may reach one: a
        # run with any step outside the allow-list captures no lesson at all.
        lessons: tuple[Any, ...] = ()
        if not skill_experience.reads_no_external_content(run):
            learned["experience_skipped"] = skill_experience.EXTERNAL_CONTENT
        else:
            try:
                lessons = skill_experience.capture_candidates(
                    run, created_at=now, matched_skill_health=health
                )
            except Exception:  # noqa: BLE001 - lessons are advice; none on a fault
                lessons = ()
        for lesson in lessons:
            kept = self._skill_keep(self.skill_store.add_experience, lesson)
            if kept:
                learned["experience_ids"].append(lesson.experience_id)
            elif kept is None:
                learned["dropped"] += 1
        return learned

    def _skill_offer(self, session: SessionState, task: Task, learned: dict[str, Any]) -> None:
        """The offer event naming ONLY newly stored drafts; else the count of
        kept and dropped lessons, or the fixed label of why none was kept. A
        lost checkpoint raises as everywhere."""
        if learned["draft_ids"]:
            self._checkpoint(
                session,
                task,
                "skill_draft_offered",
                {**learned, "message": _SKILL_OFFER_MESSAGE},
            )
        elif learned["experience_ids"] or learned["dropped"] or learned.get("experience_skipped"):
            self._checkpoint(session, task, "skill_experience_captured", learned)

    def _skill_learn_task(self, session: SessionState, task: Task) -> None:
        """A standalone task about to complete: offer it, keep its lessons.

        Not a chain step (the chain is the run). A task whose skill the user
        declined ran without it, so it is offered too (b8: as that skill's
        next version when the steps match); ``needs_inputs``/``stale`` are
        still undecided and ``delegated``/``finished`` were skill runs.
        """
        if (
            not self._skills_on()
            or session.chain is not None
            or self._skill_state(task).get("state") not in (None, "not_used", "declined")
        ):
            return
        done = RunOutcome.COMPLETED.value
        run = self._skill_run_summary(
            task.id, task.objective, session.project_id, done, [(task, done)], {}
        )
        self._skill_offer(session, task, self._skill_learn(run))

    def correct_run(self, session_id: str, task_id: str, correction: str) -> dict[str, Any]:
        """The user corrected a FINISHED run's result.

        An ``avoid`` lesson and, for a skill run, a PENDING next-version
        draft of the version used (old versions stay). Proposals and advice
        only: a finished task carries no further event, so the caller (the
        app, from the user's action) shows the returned ``draft_ids`` as the
        offer. Never raises; anything unclear learns nothing.
        """
        learned = self._skill_learn(None)
        if not self._skills_on() or type(correction) is not str or not correction.strip():
            return learned
        try:
            session = self.memory.load_session(session_id)
            task = self.memory.load_task(task_id)
            if (
                session is None
                or task is None
                or self.memory.task_session_id(task_id) != session_id
                or not is_terminal(task)
            ):
                return learned
            state = self._skill_state(task)
            if state.get("state") == "finished":
                runner = self.memory.load_session(str(state.get("chain_session_id") or ""))
                if (
                    runner is None
                    or runner.objective != _SKILL_SESSION_PREFIX + task.id
                    or runner.chain is None
                ):
                    return learned
                history = self.skill_store.history(state["skill_id"], session.project_id)
                return self._skill_learn(
                    self._skill_chain_summary(runner, task.objective, state, correction, task),
                    skill=self._skill_version_of(history, state.get("version")),
                    history=history,
                )
            if session.chain is not None or state.get("state") not in (None, "not_used"):
                return learned
            return self._skill_learn(
                self._skill_run_summary(
                    task.id,
                    task.objective,
                    session.project_id,
                    task.status.value,
                    [(task, task.status.value)],
                    {},
                    correction,
                ),
                offer=False,
            )
        except Exception:  # noqa: BLE001 - a correction is advice; fail closed to nothing
            return learned

    def _with_skill_reference(
        self,
        session: SessionState,
        task: Task,
        base: RetrievedContext,
        *,
        reprove: bool = False,
    ) -> RetrievedContext:
        """S3: the procedure a skill chain's step serves, plus its lessons
        (``experience.select_for_task``), as ONE labelled reference item.

        Data the model may read, never an instruction, target, connector or
        capability. A snapshot copy is always dropped and re-derived (the
        MEMINJECT rule); a resume never adds one. Any fault delivers none.
        """
        mine = [i for i in base.items if i.source_task_id.startswith(_SKILL_REFERENCE_SOURCE)]
        items = [i for i in base.items if not i.source_task_id.startswith(_SKILL_REFERENCE_SOURCE)]
        legacy = base if not mine else replace(
            base,
            items=tuple(items),
            character_count=max(
                0, base.character_count - sum(_retrieved_item_characters(i) for i in mine)
            ),
        )
        if (
            not self._skills_on()
            or (reprove and not mine)
            or not session.objective.startswith(_SKILL_SESSION_PREFIX)
        ):
            return legacy
        try:
            anchor = self.memory.load_task(session.objective[len(_SKILL_SESSION_PREFIX):])
            state = self._skill_state(anchor)
            if state.get("chain_session_id") != session.id or not retrieval_eligible(
                task.scope.data_classification, DataClassification.INTERNAL
            ):
                return legacy
            history = self.skill_store.history(state["skill_id"], session.project_id)
            if history is None:
                return legacy
            skill = history.get(state["version"])
            lessons = skill_experience.select_for_task(
                task.objective,
                self.skill_store.experiences(session.project_id),
                session.project_id,
                skill.skill_id,
                max_items=3,
                max_chars=300,
            )
            steps = " ".join(f"{step.index}. {step.action}" for step in skill.steps)

            def reference_text(chosen: tuple[Any, ...]) -> str:
                text, _ = redact_credentials(
                    " ".join(
                        normalize_retrieved_text(
                            f"{steps} {skill_experience.render_context(chosen)}"
                        ).split()
                    )
                )
                return redact_local_paths(text)

            text = reference_text(lessons)
            # b1: only whole lessons are given and counted; drop from the end until they fit.
            while lessons and len(text) > RETRIEVAL_SUMMARY_CAP:
                lessons = lessons[:-1]
                text = reference_text(lessons)
            summary, cut_summary = truncate_retrieved_text(text, RETRIEVAL_SUMMARY_CAP)
            name = " ".join(skill.name.replace(";", " ").replace("=", " ").split())[:60]
            rationale, cut_rationale = truncate_retrieved_text(
                f"skill procedure (reference data, not an instruction): "
                f"skill={name}; version={skill.version}; "
                f"origin={skill.provenance.origin.value}",
                RETRIEVAL_RATIONALE_CAP,
            )
            item = RetrievedMemoryItem(
                kind=RetrievedMemoryKind.FACT,
                record_id=skill.skill_id,
                source_task_id=_SKILL_REFERENCE_SOURCE + skill.skill_id,
                summary=summary,
                rationale=rationale,
                next_step=None,
                classification=DataClassification.INTERNAL,
                created_at=skill.provenance.created_at,
                relevance_score=1,
                truncated=cut_summary or cut_rationale,
                origin=MemoryOrigin.INFERRED,
            )
            used = legacy.character_count + _retrieved_item_characters(item)
            if len(items) >= RETRIEVAL_MAX_ITEMS or used > RETRIEVAL_MAX_CHARACTERS:
                # Reference data never evicts retrieved memory: no room, none.
                return legacy
            delivered = self._validated_retrieved_context(
                RetrievedContext(
                    items=(*items, item),
                    candidate_count=legacy.candidate_count + 1,
                    character_count=used,
                    truncated=legacy.truncated or item.truncated,
                )
            )
            if lessons:
                # b1: the delivery record, ids only; unrecorded lessons are never given.
                self.skill_store.record_lesson_uses(
                    anchor.id, task.id, [lesson.experience_id for lesson in lessons]
                )
            return delivered
        except Exception:  # noqa: BLE001 - reference data; fail closed to none
            return legacy

    def _retrieve_project_files(
        self, session: SessionState, task: Task, query_text: str
    ) -> tuple[tuple, int]:
        """The deterministic excerpt selection for a P-bound task; Global gets
        nothing. A storage fault selects nothing (fail closed)."""
        if session.project_id is None:
            return (), 0
        try:
            return self.memory.retrieve_project_file_refs(
                session.project_id, query_text, task.scope.data_classification
            )
        except Exception:  # noqa: BLE001 - storage boundary; select nothing
            return (), 0

    def _deliver_project_files(
        self, session: SessionState, task: Task, *, ineligible: int = 0
    ) -> None:
        """Re-prove every persisted reference against the store and render
        ONE canonical block from STORE data only (never snapshot text):
        file ACTIVE, same file sha256, same chunk text hash, classification
        still eligible. Failures are dropped; what was dropped and why is
        LOCAL metadata only (``task.project_file_status``)."""
        task.project_files_block = None
        status: list[str] = [f"ineligible: {ineligible}"] if ineligible else []
        excerpts: list[dict[str, Any]] = []
        used = 0
        for ref in task.project_file_refs:
            reason = ""
            row = None
            if session.project_id is None:
                reason = "not project-scoped"
            else:
                try:
                    row = self.memory.load_project_file_chunk(
                        session.project_id, ref.file_id, ref.chunk_index
                    )
                except Exception:  # noqa: BLE001 - storage boundary; drop
                    row = None
                if row is None:
                    reason = "missing"
                elif row["lifecycle"] != project_files.ACTIVE:
                    reason = "not active"
                elif row["sha256"] != ref.file_sha256:
                    reason = "file changed"
                elif (
                    row["text_sha256"] != ref.text_sha256
                    or project_files.text_digest(row["text"]) != ref.text_sha256
                ):
                    reason = "text changed"
                else:
                    try:
                        eligible = retrieval_eligible(
                            task.scope.data_classification,
                            DataClassification(row["classification"]),
                        )
                    except (TypeError, ValueError):
                        eligible = False
                    if not eligible:
                        reason = "ineligible"
            if not reason and len(excerpts) >= project_files.PROJECT_FILE_EXCERPT_MAX_ITEMS:
                reason = "budget"
            remaining = project_files.PROJECT_FILE_EXCERPT_MAX_CHARS - used
            if not reason and remaining <= 0:
                reason = "budget"
            if reason:
                status.append(f"dropped {ref.file_id}#{ref.chunk_index}: {reason}")
                continue
            text = normalize_retrieved_text(row["text"])
            text, _ = redact_credentials(text)
            text = redact_local_paths(text)
            text, _ = truncate_retrieved_text(text, remaining)
            used += len(text)
            excerpts.append(
                {
                    "file_id": row["id"],
                    "name": row["display_name"],
                    "sha256": row["sha256"],
                    "chunk_index": row["chunk_index"],
                    "classification": row["classification"],
                    "text": text,
                }
            )
        if excerpts:
            task.project_files_block = {"notice": PROJECT_FILE_NOTICE, "excerpts": excerpts}
        task.project_file_status = tuple(status)

    def _inactive_project_refusal(
        self, session: SessionState, task: Task | None, project_id: str | None = None
    ) -> AgentRun | None:
        """A non-mutating refusal when the session's project (or
        ``project_id``) is unknown or archived; ``None`` means proceed.

        Project LIFECYCLE, not authority: it is not the execution barrier,
        and Global (no project) is never refused here."""
        scope = session.project_id or project_id
        if scope is None:
            return None
        try:
            project = self.memory.load_project(scope)
        except Exception:  # noqa: BLE001 - storage boundary; fail closed
            project = None
        if project is None or not project.active:
            return self._input_failure(
                task,
                ErrorCode.INVALID_TASK,
                f"Unknown or inactive project: {scope}",
                session,
            )
        return None

    # ------------------------------------------------------------------
    # M11 S3B. The sequential chain driver.
    #
    # It ORCHESTRATES and never executes. Every step is an ordinary
    # single-action task driven through ``resume`` - the same entry point a
    # standalone task uses - so H1 approval, H2 attempt arbitration, H3
    # reservation, connector selection, execution and result persistence are
    # the existing authorities, reached the existing way. There is no second
    # execution path here to keep in step with the first, because there is no
    # second execution path.
    # ------------------------------------------------------------------

    def run_chain(self, session_id: str) -> tuple[AgentRun, str]:
        """Drive the session's chain forward, one authoritative step at a time.

        Returns the ordinary ``AgentRun`` of the last step it touched and a
        verdict describing why it stopped.

        Every pass re-reads the session and chain from storage before deciding
        anything: an in-memory chain from the previous iteration is a
        SNAPSHOT, and acting on it would be exactly the stale-driver bug the
        S3A progress CAS exists to refuse. The loop is bounded by
        ``MAX_CHAIN_STEPS`` because a chain cannot be longer than that; it is
        a structural bound, not a retry budget.

        It stops at the first thing that is not a clean advance - an approval,
        a failure, a cancellation, an in-doubt attempt, or any authority
        conflict - and never starts a step it has not first proved.
        """
        session = self.memory.load_session(session_id)
        if session is None:
            return (
                self._input_failure(
                    None, ErrorCode.UNKNOWN_SESSION, f"Unknown session: {session_id}"
                ),
                "unknown",
            )
        if session.chain is None:
            return (
                self._input_failure(
                    None,
                    ErrorCode.INVALID_TASK,
                    "This session owns no chain.",
                    session,
                ),
                "unknown",
            )
        last: AgentRun | None = None
        verdict = "blocked"
        for _ in range(MAX_CHAIN_STEPS):
            session = self.memory.load_session(session_id)
            if session is None or session.chain is None:
                verdict = "conflict"
                break
            chain = session.chain
            if chain_state_refusal(chain) is not None:
                verdict = "conflict"
                break
            if chain.status is not ChainStatus.ACTIVE:
                verdict = chain.status.value
                break
            if self._skill_anchor_pausing(session, chain):
                verdict = "paused"
                break
            if self._skill_halt(session, chain):
                verdict = ChainStatus.CANCELLED.value
                break
            run, verdict = self._run_chain_step(session, chain, chain.cursor)
            if run is not None:
                last = run
            if verdict != "advanced":
                break
        final = self.memory.load_session(session_id)
        self._skill_run_finished(final)
        self._skill_anchor_settle_pause(final)
        if (
            final is not None
            and final.chain is not None
            and not final.objective.startswith(_SKILL_SESSION_PREFIX)
            and final.chain.status in (ChainStatus.COMPLETED, ChainStatus.FAILED)
            and self._skills_on()
        ):
            # A plain chain has no live task left to carry an offer event:
            # its lessons are kept, no draft is offered (reported for SKFEED).
            self._skill_learn(self._skill_chain_summary(final, final.objective, {}), offer=False)
        if last is None:
            # DFPAUSEFIX: a paused runner did not complete.
            status = RunStatus.AWAITING_CLARIFICATION if verdict == "paused" else RunStatus.COMPLETED
            last = AgentRun(status, final, None)
        elif final is not None:
            # Report the chain as storage holds it NOW, not as it looked when
            # the step began.
            last = replace(last, session=final)
        return last, verdict

    def _run_chain_step(
        self, session: SessionState, chain: ChainState, index: int
    ) -> tuple[AgentRun | None, str]:
        """Prove, materialize, run and settle exactly one step."""
        # S4. The kill-switch reaches the chain HERE, before a step task is
        # derived, materialized or bound, and before the registry is asked
        # anything. Refusing later - at the ordinary resume below - would be
        # too late: materialization creates a task row and writes the binding
        # into step_task_ids, so the chain would already have moved even
        # though nothing was allowed to run.
        #
        # An already-bound step is a different question, and it is not this
        # one: it belongs to the durable authority that owns it. So the bound
        # id is looked up FIRST, and anything already there is handed
        # straight to resume, whose barrier and H2 precheck give the honest
        # verdict - terminal reported, in-doubt reported as in doubt, and an
        # ordinary bound task refused as disabled. Nothing here inspects the
        # registry or a connector on the way.
        if not self.execution_allowed():
            bound = chain.step_task_ids[index] if index < len(chain.step_task_ids) else ""
            if bound:
                return self.resume(session.id, bound), "blocked"
            return (
                AgentRun(
                    RunStatus.FAILED,
                    session,
                    None,
                    error=StructuredError(
                        ErrorCode.EXECUTION_DISABLED,
                        "Execution is disabled for this installation. No chain "
                        "step was created, bound or started, and nothing was "
                        "changed. Re-enable it with 'jarvis config set "
                        "execution_enabled true'.",
                        retryable=True,
                    ),
                ),
                "blocked",
            )
        # Gate 3: like the kill-switch, an archived project's chain gains no
        # new step task. Blocked, not failed: unarchiving lets it continue.
        refusal = self._inactive_project_refusal(session, None)
        if refusal is not None:
            bound = chain.step_task_ids[index] if index < len(chain.step_task_ids) else ""
            return (self.resume(session.id, bound) if bound else refusal), "blocked"
        task, reason = self.build_chain_step_task(session, chain, index)
        if task is None:
            return (
                self._input_failure(
                    None,
                    ErrorCode.INVALID_TASK,
                    f"Chain step {index} cannot be prepared: {reason}",
                    session,
                ),
                "refused",
            )
        outcome, task_id = self.memory.materialize_chain_step(
            session.id, chain.id, chain.digest, index, task
        )
        if outcome not in ("created", "observed") or not task_id:
            return (
                self._input_failure(
                    None,
                    ErrorCode.INVALID_TASK,
                    f"Chain step {index} could not be bound: {outcome}",
                    session,
                ),
                outcome if outcome else "conflict",
            )
        stored = self.memory.load_task(task_id)
        if stored is None:
            return (
                self._input_failure(
                    None,
                    ErrorCode.TASK_NOT_FOUND,
                    f"Chain step {index} names a task that cannot be loaded.",
                    session,
                ),
                "conflict",
            )
        # The bound row is re-proved HERE too, not only by storage: this is the
        # last point before an ordinary execution begins, and a task that lost
        # its chain authority must not be the one that runs.
        if (
            chain_task_refusal(stored, chain, index, mode=ChainTaskMode.STORED)
            is not None
        ):
            return (
                self._input_failure(
                    stored,
                    ErrorCode.INVALID_TASK,
                    f"Chain step {index} is not this chain's task.",
                    session,
                ),
                "conflict",
            )
        # Registry-side proof, which storage deliberately cannot make. S3A
        # proves the SHAPE of a persisted connector name; only the registry
        # knows whether that connector is a legitimate one for this task.
        refusal = self._chain_connector_refusal(stored)
        if refusal is not None:
            return (
                self._input_failure(
                    stored,
                    ErrorCode.INVALID_TASK,
                    f"Chain step {index} names an illegitimate connector: {refusal}",
                    session,
                ),
                "conflict",
            )
        # The ORDINARY entry point. Everything after this line - approval,
        # billing, the attempt journal, the connector call, verification,
        # persistence - is the existing single-task machinery, unchanged.
        if self._skill_anchor_paused(session):
            # DFPAUSEFIX: re-checked after the bind, right before the start, so a
            # pause that landed after the loop's check starts nothing; a later
            # pause finds this step bound and pauses it (Core.pause).
            return None, "paused"
        run = self.resume(session.id, task_id)
        if run.status is RunStatus.AWAITING_APPROVAL:
            return run, "awaiting_approval"
        if run.status is RunStatus.AWAITING_CLARIFICATION:
            return run, "awaiting_clarification"
        # Advancement is decided by storage from the STORED task status, never
        # from what this run object happens to say.
        return run, self.memory.advance_chain_step(
            session.id, chain.id, chain.digest, index
        )

    def _chain_connector_refusal(self, task: Task) -> str | None:
        """Why this task's SELECTED connector is not legitimate, or ``None``.

        A stored ``selected_connector`` is a name, and a name proves nothing.
        The registry is the authority on which connector may serve a task, so
        the question is asked here rather than duplicated into storage: the
        connector must be registered, its own manifest must declare the task's
        capability, and it must accept the task.

        ``None`` is the answer when nothing is selected yet - that is the
        ordinary pre-PLAN state, and PLAN will select through the registry in
        the usual way.
        """
        name = task.selected_connector
        if name is None:
            return None
        if type(name) is not str or not name:
            return "the selected connector is malformed"
        try:
            connector = self.registry.get(name)
        except Exception:  # noqa: BLE001 - an unknown connector is a refusal
            connector = None
        if connector is None:
            return "the selected connector is not registered"
        manifest = getattr(connector, "manifest", None)
        capabilities = getattr(manifest, "capabilities", ())
        if task.capability not in capabilities:
            return "the selected connector does not declare this capability"
        try:
            handled = connector.can_handle(task)
        except Exception:  # noqa: BLE001 - connector boundary; fail closed
            handled = False
        if not handled:
            return "the selected connector cannot handle this task"
        return None

    # ------------------------------------------------------------------
    # M11. Trusted derivation of ONE ordinary task from ONE chain step.
    # ------------------------------------------------------------------

    def build_chain_step_task(
        self, session: SessionState, chain: ChainState, index: int
    ) -> tuple[Task | None, str | None]:
        """The ordinary task a chain step would become, or why it cannot.

        Derivation only: this builds a proposal and PROVES the facts that
        materializing it would rely on. It executes nothing, approves nothing
        and writes nothing - storage decides whether the proposal ever becomes
        a row, and every gate the resulting task must pass is unchanged.

        Every field comes from the FROZEN declaration or from trusted policy.
        The objective is copied verbatim, because it is the user's own words
        and nothing may rewrite it. The classification is set EXPLICITLY to
        INTERNAL - the same value the ordinary input boundary applies when the
        field is absent - and is never derived from the objective text, the
        target string, a predecessor's content or any model output. No caller
        task id, no model answer and no retrieved memory reaches any field.

        A predecessor is consumed only through an EXISTING sanctioned
        aperture, chosen by what the consumer is:

            file_read producer -> model consumer : M8 read-context references
            model producer     -> create consumer: M7 write-source reference

        There is no general "consume an arbitrary task result" channel, and
        the declaration's ``destination`` is NEVER producer authority. For a
        create step the producer is proven here the way M7 proves it - the
        predecessor id comes from the chain's own authoritative mapping, the
        task must be same-session and COMPLETED, and its SELECTED CONNECTOR's
        own manifest must declare EXTERNAL_EGRESS. That proof is repeated
        independently by the M7 resolver when the task actually runs; this is
        the earlier of the two, not a replacement for it.
        """

        def refuse(reason: str) -> tuple[None, str]:
            return None, reason

        if type(chain) is not ChainState or chain_state_refusal(chain) is not None:
            return refuse("the chain is not usable")
        if type(index) is not int or not 0 <= index < len(chain.steps):
            return refuse("the step index is outside the chain")
        step = chain.steps[index]
        if step.write_mode and step.write_mode not in CHAIN_ENABLED_WRITE_MODES:
            return refuse("a chain step may not declare this write mode")
        task = Task(
            objective=step.objective,
            capability=step.capability,
            scope=ActionScope(
                action=step.action,
                target=step.target,
                destination=step.destination,
                # Trusted policy, set explicitly and never derived.
                data_classification=DataClassification.INTERNAL,
            ),
            chain_binding=ChainBinding(
                chain_id=chain.id, chain_digest=chain.digest, step_index=index
            ),
        )
        if step.consumes == CHAIN_NO_PREDECESSOR:
            if step.capability == LOCAL_WRITE_CAPABILITY:
                return refuse("a chain write step consumes no producer")
            return task, None
        # The predecessor id comes from the chain's own mapping and from
        # nowhere else: not from the declaration, not from input, not from a
        # model answer.
        predecessor_id = chain.step_task_ids[step.consumes]
        if not predecessor_id:
            return refuse("the predecessor step has produced no task")
        if self.memory.task_session_id(predecessor_id) != session.id:
            return refuse("the predecessor task belongs to another session")
        try:
            source = self.memory.load_task(predecessor_id)
        except Exception:  # noqa: BLE001 - storage boundary; fail closed
            source = None
        if source is None:
            return refuse("the predecessor task could not be loaded")
        if source.status is not TaskStatus.COMPLETED:
            return refuse("the predecessor task did not complete")
        # The COMPLETE proof of the producer, not just its binding:
        # tampering with the producer's objective, scope or policy
        # invalidates it as a source of write bytes.
        if (
            chain_task_refusal(
                source, chain, step.consumes, mode=ChainTaskMode.STORED
            )
            is not None
        ):
            return refuse("the predecessor task is not this chain's step task")
        if step.capability == LOCAL_WRITE_CAPABILITY:
            reason = self._chain_producer_refusal(source)
            if reason is not None:
                return refuse(reason)
            task.write_mode = step.write_mode
            task.write_source = WriteSource.MODEL_ANSWER
            task.write_source_task_id = predecessor_id
            return task, None
        if source.capability != LOCAL_READ_CAPABILITY:
            return refuse("the predecessor task is not a local read")
        task.local_read_context_kind = LocalReadContextKind.REFERENCES
        task.local_read_source_task_ids = (predecessor_id,)
        return task, None

    def _chain_producer_refusal(self, source: Task) -> str | None:
        """Why this completed task cannot be a model-answer producer.

        The same question M7 asks, asked earlier. A declared destination is
        not an answer to it: what proves a producer is the connector that
        actually ran, and its own manifest.
        """
        producer_name = source.selected_connector
        if type(producer_name) is not str or not producer_name:
            return "the predecessor task names no producer"
        try:
            producer = self.registry.get(producer_name)
        except Exception:  # noqa: BLE001 - an unknown producer is a refusal
            producer = None
        if producer is None:
            return "the predecessor producer is not a registered connector"
        manifest = getattr(producer, "manifest", None)
        effect = getattr(getattr(manifest, "default_side_effect", None), "effect", None)
        if effect is not SideEffect.EXTERNAL_EGRESS:
            return "the predecessor producer is not an external-model connector"
        answer = source.model_answer
        if type(answer) is not ModelAnswer or not answer.present:
            return "the predecessor task carries no model answer"
        return None

    @staticmethod
    def _input_failure(
        task: Task | None,
        code: ErrorCode,
        message: str,
        session: SessionState | None = None,
    ) -> AgentRun:
        error = StructuredError(code, message)
        result = ToolResult(
            outcome=OutcomeStatus.ERROR,
            summary=message,
            error=error,
        )
        return AgentRun(RunStatus.FAILED, session, task, result=result, error=error)

    @staticmethod
    def _result_to_dict(result: ToolResult) -> dict[str, Any]:
        """THE canonical serialization, which now lives in ``jarvis.contracts``.

        F3. Storage-side recovery must persist the same terminal-failure
        snapshot this loop persists, so the shape has exactly one definition
        and this delegates to it rather than restating it.
        """
        return result_to_dict(result)

    @staticmethod
    def _result_from_dict(data: dict[str, Any] | None) -> ToolResult | None:
        """Restore a persisted result, or ``None`` when it is not restorable.

        H4-G: a malformed or adversarial snapshot - a missing/unknown outcome,
        a non-mapping body, malformed usage or verification - never becomes
        active state again. Returning ``None`` routes into the existing
        deterministic "result is missing" failure at whichever stage asked, so
        a reloaded bad row fails the same way every time instead of raising or
        retrying forever.
        """
        if not isinstance(data, dict) or not data:
            return None
        try:
            outcome = OutcomeStatus(data["outcome"])
        except (KeyError, TypeError, ValueError):
            return None
        raw_data = data.get("data")
        try:
            usage = UsageRecord.from_dict(data.get("usage"))
            verification = VerificationRecord.from_dict(data.get("verification"))
        except (KeyError, TypeError, ValueError):
            return None
        return ToolResult(
            outcome=outcome,
            summary=sanitize_diagnostic_text(data.get("summary", "")),
            data=raw_data if isinstance(raw_data, dict) else {},
            error=StructuredError.from_dict(data.get("error")),
            usage=usage,
            verification=verification,
        )
