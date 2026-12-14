"""The store's errors and the frozen row dataclasses its methods return."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from foreman_inator.db.enums import (
    ChatState,
    ChatTurnStatus,
    CiStatus,
    Column,
    DraftStatus,
    EndReason,
    ExperimentMode,
    ExperimentOrigin,
    ExperimentStatus,
    FailureStep,
    KickbackBy,
    LoserOutcome,
    ModelKind,
    OpponentReason,
    Outcome,
    PairSide,
    PairStatus,
    RanApp,
    ReviewMode,
    Role,
    SignalKind,
    Source,
    SpendBucket,
    Tag,
    Trigger,
    Verdict,
    WriterMode,
)


class StoreError(Exception):
    """A store-level error that is not a constraint violation."""


class NotFoundError(StoreError, LookupError):
    """The requested row does not exist."""


# --- Row dataclasses ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Ticket:
    id: int
    title: str
    request: str
    repo: str
    base_branch: str
    issue_number: int
    pr_number: int | None
    owned_files: tuple[str, ...]
    column: Column
    source: Source
    route_reason: str | None
    trace_id: str | None
    accepted_attempt_id: int | None
    created_at: datetime
    done_at: datetime | None
    routed_tier: int | None
    flag_reason: str | None
    flagged_at: datetime | None
    # migration 016 (#34): 'a'/'b' on a paired ticket; None on an unpaired one (= side a).
    pair_side: PairSide | None = None
    # migration 017: same-repo issue numbers that must be merged before the ticket starts.
    depends_on: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class Attempt:
    id: int
    ticket_id: int
    model: str
    tier: int
    variant_id: str | None
    trigger: Trigger
    worktree: str | None
    branch: str | None
    tests_passed: bool | None
    build_passed: bool | None
    diff_files: int | None
    diff_lines: int | None
    tokens_in: int
    tokens_out: int
    cost_usd: float
    seconds: float | None
    outcome: Outcome | None
    started_at: datetime
    ended_at: datetime | None
    base_commit: str | None
    verify_output_path: str | None
    # migration 002 (#41): GitHub CI on the PR head. Defaults keep hand-built rows valid.
    ci_passed: bool | None = None
    ci_status: CiStatus | None = None
    # migration 007 (#58): "budget" when the attempt hit its per-attempt limit.
    end_reason: EndReason | None = None
    end_detail: str | None = None
    # migration 008 (#51): the repo profile the attempt ran under (None: before 008).
    writer_mode: WriterMode | None = None
    review_mode: ReviewMode | None = None
    # migration 018 (#124): the model's kind when the attempt was created. The row keeps it
    # because the model may leave the config later. 'cloud' when nothing says (before 018
    # and a caller that gives none): an attempt is never counted as local on a guess.
    kind: ModelKind = "cloud"
    # migration 019: the part of ``tokens_in`` the provider read from its prompt cache.
    # The per-attempt input-token limit counts ``tokens_in - tokens_cached``.
    tokens_cached: int = 0


@dataclass(frozen=True, slots=True)
class Kickback:
    id: int
    attempt_id: int
    by: KickbackBy
    tag: Tag | None
    note: str | None
    failure_step: FailureStep | None
    created_at: datetime
    failure_step_index: int | None


@dataclass(frozen=True, slots=True)
class Review:
    id: int
    attempt_id: int
    reviewer_model: str
    variant_id: str | None
    verdict: Verdict
    tests_passed: bool | None
    changed_line_coverage: float | None
    tests_nonvacuous: bool | None
    ran_app: RanApp | None
    tag: Tag | None
    note: str | None
    tokens_in: int
    tokens_out: int
    cost_usd: float
    created_at: datetime
    shadow: bool


@dataclass(frozen=True, slots=True)
class Experiment:
    id: int
    role: Role
    champion_variant: str
    challenger_variant: str
    mode: ExperimentMode
    traffic_share: float | None
    status: ExperimentStatus
    started_at: datetime
    ended_at: datetime | None
    result_note: str | None
    # migration 011 (#69): "llm" when the challenger is an approved prompt draft; then
    # cutoff_at is the draft's cutoff (its replay uses only tickets created after it).
    origin: ExperimentOrigin = "human"
    cutoff_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PromptDraft:
    """#69 (migration 011): a challenger prompt drafted by the proposer, waiting for the
    user. ``patterns`` is the JSON list of kickback patterns it targets."""

    id: int
    role: Role
    prompt_name: str
    prompt_hash: str
    prompt_text: str
    rationale: str
    patterns: str
    base_variant: str
    model: str
    proposer_model: str
    cutoff_at: datetime
    path: str
    est_cost_usd: float
    cost_usd: float
    status: DraftStatus
    created_at: datetime
    decided_at: datetime | None
    experiment_id: int | None


@dataclass(frozen=True, slots=True)
class Variant:
    id: str
    role: Role
    model: str
    prompt_name: str
    prompt_hash: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ChampionChange:
    id: int
    role: Role
    variant_id: str
    set_at: datetime
    note: str | None


@dataclass(frozen=True, slots=True)
class RepoSettings:
    repo: str
    verify_command: str | None
    verify_prompted_at: datetime | None
    updated_at: datetime
    install_command: str | None = None  # migration 006 (#45)
    # migration 008 (#51): the repo profile; None means "normal".
    writer_mode: WriterMode | None = None
    review_mode: ReviewMode | None = None
    # migration 010 (#49): False means "local only": the repo's code never goes to a
    # cloud model. Rows from before 010 (and repos with no row) are True.
    cloud: bool = True
    # migration 012 (#60): True lets the repo's chat sandbox reach the network (443/80).
    chat_network: bool = False


@dataclass(frozen=True, slots=True)
class SpendEntry:
    id: int
    bucket: SpendBucket
    cost_usd: float
    model: str | None
    ticket_id: int | None
    attempt_id: int | None
    experiment_id: int | None
    created_at: datetime
    chat_session_id: int | None = None  # migration 012 (#60)
    plan: bool = False  # migration 013: a flat-fee plan call, at list price; not in the caps
    credits: float | None = None  # migration 014 (#85): estimated Coding Plan credits


@dataclass(frozen=True, slots=True)
class PlanSpend:
    """The flat-fee plan part of some calls (``spend_ledger`` rows with ``plan = 1``):
    their list price (not money paid), their estimated plan credits, how many calls,
    and how many of those have no credits recorded (rows from before migration 014, or a
    plan model with no credit multipliers). Read by ``Store.attempt_plan_spend`` and
    ``Store.ticket_plan_spend`` for the cost displays (``pr.publisher.format_spend``)."""

    list_usd: float = 0.0
    credits: float = 0.0
    calls: int = 0
    calls_without_credits: int = 0

    def __add__(self, other: PlanSpend) -> PlanSpend:
        return PlanSpend(
            self.list_usd + other.list_usd,
            self.credits + other.credits,
            self.calls + other.calls,
            self.calls_without_credits + other.calls_without_credits,
        )


@dataclass(frozen=True, slots=True)
class SpendApproval:
    id: int
    ticket_id: int
    approved_at: datetime
    consumed_at: datetime | None
    # migration 015 (#82): the attempt using it, how ('attempt': the thrifty writer gate;
    # 'grant': an over-cap grant; None: neither, never carried), its room, the spend
    # under it so far (every attempt that carried it), when it closed, times carried on.
    attempt_id: int | None = None
    kind: str | None = None
    limit_usd: float | None = None
    spent_usd: float = 0.0
    settled_at: datetime | None = None
    reopened: int = 0


@dataclass(frozen=True, slots=True)
class PlanPurchase:
    """One-off money paid for a flat-fee plan on top of its monthly fee (migration
    021, #205: a limit reset). ``account`` is the plan account (``config.plan_account``)
    the models it was paid for share. Not a ledger row: never in the spend caps, only
    in the plan's cost for the month of ``purchased_at``."""

    id: int
    account: str
    usd: float
    purchased_at: datetime
    note: str | None = None


@dataclass(frozen=True, slots=True)
class FileLock:
    """One locked path. Exactly one of ``ticket_id`` / ``chat_session_id`` is set
    (migration 012, #60: a chat session can hold locks too)."""

    repo: str
    path: str
    ticket_id: int | None
    acquired_at: datetime
    chat_session_id: int | None = None

    @property
    def holder(self) -> tuple[Literal["ticket", "chat"], int]:
        """``("ticket", id)`` or ``("chat", id)``."""
        if self.chat_session_id is not None:
            return ("chat", self.chat_session_id)
        assert self.ticket_id is not None
        return ("ticket", self.ticket_id)


@dataclass(frozen=True, slots=True)
class ChatSession:
    """#60 (migration 012): one interactive chat session."""

    id: int
    repo: str
    base_branch: str
    base_commit: str | None
    branch: str
    worktree: str | None
    state: ChatState
    tier: int
    model: str
    opencode_session_id: str | None
    trace_id: str | None
    pr_number: int | None
    end_reason: str | None
    started_at: datetime
    ended_at: datetime | None


@dataclass(frozen=True, slots=True)
class ChatTurn:
    """#60 (migration 012): one user message in a chat session and the work on it."""

    id: int
    session_id: int
    seq: int
    tier: int
    model: str
    status: ChatTurnStatus | None
    tokens_in: int
    tokens_out: int
    cost_usd: float
    tool_calls: int
    edits: int
    started_at: datetime
    ended_at: datetime | None


@dataclass(frozen=True, slots=True)
class PostMergeSignal:
    """#24 (migration 009): a merged ticket was reverted, or followed up by another."""

    id: int
    ticket_id: int
    attempt_id: int | None
    kind: SignalKind
    at: datetime
    detail: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class Pair:
    """#34 (migration 016): an ``ab:pair`` head-to-head, two sibling tickets on one issue.

    ``winner_ticket_id`` is the record of the result; ``loser_outcome`` says how the other
    side lost. Both are None until the pair is decided."""

    id: int
    repo: str
    issue_number: int
    ticket_a: int
    ticket_b: int
    opponent_variant: str
    opponent_reason: OpponentReason
    experiment_id: int | None
    status: PairStatus
    winner_ticket_id: int | None
    loser_outcome: LoserOutcome | None
    created_at: datetime
    decided_at: datetime | None

    def other(self, ticket_id: int) -> int:
        """The sibling of ``ticket_id`` (which must be one of this pair's tickets)."""
        if ticket_id == self.ticket_a:
            return self.ticket_b
        if ticket_id == self.ticket_b:
            return self.ticket_a
        raise StoreError(f"ticket {ticket_id} is not in pair {self.id}")


@dataclass(frozen=True, slots=True)
class SplitSubIssue:
    """#176 (migration 020): one sub-issue of a stored split proposal, as posted."""

    position: int
    title: str
    body: str
    files: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SplitProposal:
    """#176 (migration 020): the split proposed for one ticket; a ticket has at most one.
    A ticket routed before 020 has none."""

    ticket_id: int
    created_at: datetime
    sub_issues: tuple[SplitSubIssue, ...] = ()  # filled in by ``Store.split_proposal``


@dataclass(frozen=True, slots=True)
class SplitAcceptance:
    """#176 (migration 020): the user accepted a ticket's proposed split."""

    ticket_id: int
    accepted_by: str
    label_event_id: int
    accepted_at: datetime


@dataclass(frozen=True, slots=True)
class SplitIssue:
    """#176 (migration 020): the GitHub issue created for one sub-issue of an accepted
    split (the table's ``issue_created_at``)."""

    ticket_id: int
    position: int
    issue_number: int
    created_at: datetime
