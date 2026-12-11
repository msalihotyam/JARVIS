"""AUTOUP1A: what happens after a failed brain turn (Fable §3 "Otomatik yükseltme").

Pure decision core: no I/O, no clock, no ledger write. The wiring slice executes the
answer and ledgers it; this module only decides. Never raises: every odd input falls
to a non-retrying action (fail-closed).
"""

from dataclasses import dataclass

from jarvis.brain_port import FAILURES

# shortcut: a local copy of settings.CLAUDE_EFFORT_VALUES (a test pins equality); the
# BRAINOVR1 wiring slice unifies it with the override's ladder source.
EFFORT_LADDER = ("low", "medium", "high", "xhigh", "max")

ESCALATE = "escalate"
GIVE_UP = "give_up"
OFFER_RETRY = "offer_retry"
STOP_QUOTA = "stop_quota"
NEVER_RETRY = "never_retry"
BLOCKED_BY_OVERRIDE = "blocked_by_override"
BLOCKED_BY_CEILING = "blocked_by_ceiling"

REASONS = {
    ESCALATE: "Yanıt alınamadı; çaba bir kademe artırılıp bir kez yeniden deneniyor.",
    GIVE_UP: "Otomatik yükseltme yapılmadı; tur burada bırakıldı.",
    OFFER_RETRY: "Süre doldu; otomatik yeniden deneme yok. İstersen Yeniden dene.",
    STOP_QUOTA: "Kota sınırına ulaşıldı; durduruldu.",
    NEVER_RETRY: "Sonucu bilinmeyen tur asla yeniden denenmez.",
    BLOCKED_BY_OVERRIDE: "Çaba senin seçimine sabit; otomatik yükseltme yapılmadı.",
    BLOCKED_BY_CEILING: "Sonraki kademe tavanı aşar; otomatik yükseltme yapılmadı.",
}

ESCALATE_CODES = frozenset({"empty", "exit", "runner_failed"}) & frozenset(FAILURES)


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    next_effort: str | None = None  # set only when action == ESCALATE


def _say(action, next_effort=None):
    return Decision(action, REASONS[action], next_effort)


def decide(code, effort, escalated_already, override_effort_set, ceiling_allows_next) -> Decision:
    """Flags count only as exactly True/False; anything else takes the non-escalating side."""
    if type(code) is not str:
        return _say(GIVE_UP)
    if code == "unknown_outcome":  # K95: never repeated, whatever the other inputs say
        return _say(NEVER_RETRY)
    if code == "quota":
        return _say(STOP_QUOTA)
    if code == "timeout":
        return _say(OFFER_RETRY)
    if code not in ESCALATE_CODES:
        return _say(GIVE_UP)
    if escalated_already is not False:  # once per turn
        return _say(GIVE_UP)
    if override_effort_set is not False:  # Salih's explicit override wins
        return _say(BLOCKED_BY_OVERRIDE)
    if type(effort) is not str or effort not in EFFORT_LADDER or effort == EFFORT_LADDER[-1]:
        return _say(GIVE_UP)
    if ceiling_allows_next is not True:
        return _say(BLOCKED_BY_CEILING)
    return _say(ESCALATE, EFFORT_LADDER[EFFORT_LADDER.index(effort) + 1])
