"""Chat constants and data types: defaults, session/turn states, event types,
``ChatError``, ``Rung``, ``ChatSession``, ``ChatTurn``, ``ChatEvent`` (SSE framing) and
``Command``. Imports nothing else from the chat package."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal

from foreman_inator.config import ModelEndpoint

# --------------------------------------------------------------------------- defaults
# The wiring step adds the config keys (docs/chat-design.md section 13) with these values.

DEFAULT_START_TIER = 1  # chat_start_tier: the cheap local tier
DEFAULT_CHAT_MONTHLY_USD = 20.0  # spend_caps.chat_monthly_usd (option C sub-cap)
DEFAULT_TURN_BUDGET_USD = 1.50  # chat_turn_budget_usd (= config.attempt_budget_usd default)
DEFAULT_IDLE_MINUTES = 30  # chat_idle_minutes
DEFAULT_MAX_SESSIONS = 1  # chat_max_sessions (per host process)
EVENT_BUFFER = 2000  # events kept per session for Last-Event-ID replay

CHAT_BRANCH_PREFIX = "fman/chat/"  # invariant 7a: every bot branch starts with fman/
RECORDER_ROLE = "chat"

ChatState = Literal[
    "starting", "idle", "busy", "closing", "opened_pr", "discarded", "ended", "failed"
]
#: States a session can still take messages in (a live OpenCode server).
LIVE_STATES: frozenset[str] = frozenset({"starting", "idle", "busy"})
#: States after which nothing more happens to the worktree.
FINAL_STATES: frozenset[str] = frozenset({"opened_pr", "discarded", "failed"})

TurnStatus = Literal["finished", "aborted", "timed_out", "errored", "refused"]

#: ``user`` echoes a sent message (scrubbed); ``info`` is a command's reply; ``warning``
#: a ticket holding a file the chat edited (decision 6); ``fallback`` "local slot busy,
#: used <model>" (decision 2); ``issue`` is the session's issue draft changing (GH #192).
EventType = Literal[
    "text", "tool", "status", "tier", "cost", "refused", "error", "end",
    "user", "info", "warning", "fallback", "issue",
]  # fmt: skip
EVENT_TYPES: frozenset[str] = frozenset(
    {"text", "tool", "status", "tier", "cost", "refused", "error", "end"}
    | {"user", "info", "warning", "fallback", "issue"}
)


class ChatError(RuntimeError):
    """A chat request that cannot be done (shown to the user as is)."""


# --------------------------------------------------------------------------- data


@dataclass(frozen=True)
class Rung:
    """One tier of a session's ladder: the first model of that tier in try order."""

    tier: int
    endpoint: ModelEndpoint


@dataclass(frozen=True)
class ChatSession:
    """A ``chat_sessions`` row (migration 012, wave C1a) as the manager sees it."""

    id: int
    repo: str
    base_branch: str
    branch: str
    state: ChatState
    tier: int
    model: str
    started_at: str
    worktree: str | None = None
    base_commit: str | None = None
    opencode_session_id: str | None = None
    trace_id: str | None = None
    pr_number: int | None = None
    end_reason: str | None = None
    ended_at: str | None = None


@dataclass(frozen=True)
class ChatTurn:
    """A ``chat_turns`` row: one user message and the model's work on it."""

    session_id: int
    seq: int
    tier: int
    model: str
    started_at: str
    status: TurnStatus | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    tool_calls: int = 0
    edits: int = 0
    ended_at: str | None = None


@dataclass(frozen=True)
class ChatEvent:
    """One event for the page (SSE) or the terminal printer."""

    seq: int
    type: str
    data: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.type not in EVENT_TYPES:
            raise ValueError(f"unknown chat event type {self.type!r}")
        if self.seq < 1:
            raise ValueError("chat event seq starts at 1")

    def to_sse(self) -> str:
        """The event as one SSE frame: ``id``, ``event``, one ``data`` line of JSON."""
        payload = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))
        # json.dumps never emits a raw CR or LF (they are escaped inside strings), and
        # U+2028/U+2029 are not SSE line breaks, so the payload is always one data line.
        return f"id: {self.seq}\nevent: {self.type}\ndata: {payload}\n\n"


@dataclass(frozen=True)
class Command:
    """An in-chat command (``/tier up`` ...); ``arg`` is the rest of the line, stripped."""

    name: Literal[
        "tier", "model", "abort", "cost", "status", "verify", "pr",
        "discard", "approve", "help", "issue",
    ]  # fmt: skip
    arg: str = ""


COMMANDS: frozenset[str] = frozenset(
    {"tier", "model", "abort", "cost", "status", "verify", "pr", "discard", "approve", "help"}
    | {"issue"}
)
_ALIASES = {"up": ("tier", "up"), "down": ("tier", "down")}


# --------------------------------------------------------------------------- issue draft (GH #192)


@dataclass(frozen=True)
class IssueDraft:
    """An issue the model drafted on ``/issue <what>``. The app, never the model, puts it
    on GitHub, and only when the user says so (``/issue create``, the page's button). It
    lives in memory with the session's server: nothing is stored, and it is gone when the
    session ends."""

    title: str
    body: str


#: GitHub's limits for an issue (docs read 2026-11-23), counted in UTF-16 code units.
ISSUE_TITLE_LIMIT = 256
ISSUE_BODY_LIMIT = 65_536
NO_ISSUE_DRAFT = "no issue draft: /issue <what> has the model write one"
NO_ISSUE_IN_REPLY = (
    "no issue draft in the reply: nothing changed (an earlier draft is kept); "
    "/issue <what> asks the model again"
)
