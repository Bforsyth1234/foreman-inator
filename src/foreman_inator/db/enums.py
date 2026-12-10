"""Enum values of the store's columns: ``Literal`` types and their value tuples.

Enum values are enforced by CHECK constraints in the schema, not in Python: an
invalid value raises ``sqlite3.IntegrityError``.
"""

from __future__ import annotations

from typing import Literal

# --- Enum values, copied from SPEC.md "Data model" ---------------------------------

Column = Literal["todo", "in_progress", "testing", "done", "dropped"]
Source = Literal["issue", "botinator", "ci"]
Trigger = Literal["first", "escalation", "kickback", "ai_kickback", "explore", "rebase"]
Outcome = Literal["accepted", "kicked_back", "failed_checks", "superseded"]
KickbackBy = Literal["user", "reviewer"]
Tag = Literal["wrong", "incomplete", "broke", "style"]
FailureStep = Literal[
    "misread_issue", "missed_file", "wrong_edit", "ignored_failure", "weak_tests", "reviewer_miss"
]
Verdict = Literal["approve", "request_changes", "handed_to_user"]
RanApp = Literal["yes", "no", "not_runnable"]
Role = Literal["writer", "reviewer"]
ExperimentMode = Literal["replay", "seeded", "shadow", "split", "pair"]
ExperimentStatus = Literal["running", "promoted", "rejected"]
#: experiments.origin (#69, migration 011): who wrote the challenger.
ExperimentOrigin = Literal["human", "llm"]
EXPERIMENT_ORIGINS: tuple[str, ...] = ("human", "llm")
#: prompt_drafts.status (#69, migration 011).
DraftStatus = Literal["draft", "approved", "discarded"]
SpendBucket = Literal["live", "experiments"]
#: attempts.end_reason (#58, migration 007): why an attempt ended, beyond its outcome.
EndReason = Literal["budget", "timeout"]
#: Repo profile modes (#51, migration 008); NULL in a row means "normal".
WriterMode = Literal["thrifty", "normal", "fast"]
ReviewMode = Literal["off", "light", "normal", "strict"]
WRITER_MODES: tuple[str, ...] = ("thrifty", "normal", "fast")
REVIEW_MODES: tuple[str, ...] = ("off", "light", "normal", "strict")
#: post_merge_signals.kind (#24, migration 009).
SignalKind = Literal["reverted", "followup"]
SIGNAL_KINDS: tuple[str, ...] = ("reverted", "followup")
#: tickets.pair_side and the pairs table (#34 ab:pair, migration 016).
PairSide = Literal["a", "b"]
PAIR_SIDES: tuple[str, ...] = ("a", "b")
OpponentReason = Literal["challenger", "next_rung", "lower_rung"]
OPPONENT_REASONS: tuple[str, ...] = ("challenger", "next_rung", "lower_rung")
PairStatus = Literal["running", "decided", "dropped"]
PAIR_STATUSES: tuple[str, ...] = ("running", "decided", "dropped")
LoserOutcome = Literal["merged_other", "rejected"]
LOSER_OUTCOMES: tuple[str, ...] = ("merged_other", "rejected")
CiStatus = Literal["passed", "failed", "base_red", "no_ci", "timed_out", "no_permission"]
#: attempts.kind (#124, migration 018): whether the attempt's model is local or cloud.
ModelKind = Literal["local", "cloud"]
MODEL_KINDS: tuple[str, ...] = ("local", "cloud")

COLUMNS: tuple[str, ...] = ("todo", "in_progress", "testing", "done", "dropped")
OPEN_COLUMNS: tuple[str, ...] = ("todo", "in_progress", "testing")
SOURCES: tuple[str, ...] = ("issue", "botinator", "ci")
#: "rebase" added by migration 003 (#43): replay the PR's change onto a moved base branch.
TRIGGERS: tuple[str, ...] = (
    "first",
    "escalation",
    "kickback",
    "ai_kickback",
    "explore",
    "rebase",
)
OUTCOMES: tuple[str, ...] = ("accepted", "kicked_back", "failed_checks", "superseded")
KICKBACK_BY: tuple[str, ...] = ("user", "reviewer")
TAGS: tuple[str, ...] = ("wrong", "incomplete", "broke", "style")
FAILURE_STEPS: tuple[str, ...] = (
    "misread_issue",
    "missed_file",
    "wrong_edit",
    "ignored_failure",
    "weak_tests",
    "reviewer_miss",
)
VERDICTS: tuple[str, ...] = ("approve", "request_changes", "handed_to_user")
RAN_APP: tuple[str, ...] = ("yes", "no", "not_runnable")
ROLES: tuple[str, ...] = ("writer", "reviewer")
EXPERIMENT_MODES: tuple[str, ...] = ("replay", "seeded", "shadow", "split", "pair")
EXPERIMENT_STATUSES: tuple[str, ...] = ("running", "promoted", "rejected")
SPEND_BUCKETS: tuple[str, ...] = ("live", "experiments")
#: attempts.ci_status (#41, migration 002). Only "failed" is charged to the attempt.
CI_STATUSES: tuple[str, ...] = (
    "passed",
    "failed",
    "base_red",
    "no_ci",
    "timed_out",
    "no_permission",
)

#: chat_sessions.state (#60, migration 012; docs/chat-design.md section 2).
ChatState = Literal[
    "starting", "idle", "busy", "closing", "opened_pr", "discarded", "ended", "failed"
]
CHAT_STATES: tuple[str, ...] = (
    "starting",
    "idle",
    "busy",
    "closing",
    "opened_pr",
    "discarded",
    "ended",
    "failed",
)
#: A session in one of these states is over for good: no state change leaves it.
CHAT_FINAL_STATES: tuple[str, ...] = ("opened_pr", "discarded", "failed")
#: States that stamp ``ended_at`` (``ended`` keeps its worktree and can be resumed,
#: opened as a PR or discarded).
CHAT_ENDED_STATES: tuple[str, ...] = ("opened_pr", "discarded", "ended", "failed")
#: chat_turns.status (#60, migration 012). NULL while the turn runs.
ChatTurnStatus = Literal["finished", "aborted", "timed_out", "errored", "refused"]
CHAT_TURN_STATUSES: tuple[str, ...] = ("finished", "aborted", "timed_out", "errored", "refused")

DEFAULT_CURSOR = "default"
