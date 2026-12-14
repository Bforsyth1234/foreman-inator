"""The engine's shared internals: help text, state-dir and limit constants, the
secret patterns, the in-process host registry (``_HOSTED``), ``ChatServerLike``,
``VerifyOutcome``, the running turn (``_Turn``) and live session (``_Live``) records,
and the row views and event-text helpers the ``ChatManager`` parts share. Imports only
``chat.data``."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from foreman_inator.chat.data import ChatSession, ChatTurn, IssueDraft, Rung
from foreman_inator.spend import Refusal

# --------------------------------------------------------------------------- the engine

HELP = (
    "/tier up|down|N (/up, /down): the next message's tier · /model [name]: show or pick "
    "the model · /abort: stop the running turn · /cost: spend · /status: the session · "
    "/verify: run the repo's checks · /approve: allow the refused message once · "
    "/pr [title]: open as a draft PR · /issue <what>: have the model draft an issue, "
    "then /issue create puts it on GitHub (no labels) or /issue discard drops it · "
    "/discard yes: drop the work · //text: send text starting with /"
)
# <home>/opencode-v2/chats/<id>: the ChatServer state dir (OpenCode 2.5's own state root,
# ``runner.opencode.STATE_DIR``; 1.18's chats under <home>/opencode are left as they were)
STATE_DIR = ("opencode-v2", "chats")
HOST_FILE = "host.json"  # which process hosts a live session (crash recovery)
#: States whose row still claims a live server (recovery looks at these).
CLAIMED_STATES: tuple[str, ...] = ("starting", "idle", "busy", "closing")
TITLE_LIMIT = 72
SUMMARY_LIMIT = 120
TAIL_LIMIT = 1500
#: shutdown: how long to wait for an aborted turn's thread. Read at call time as
#: ``foreman_inator.chat._JOIN_S`` (closing.py), so patch it on the package, not here.
_JOIN_S = 10.0

#: 7d: the proxy's key-shaped patterns plus GitHub tokens and token-bearing URLs.
_GH_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})")
_URL_CRED = re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@")
#: Sessions hosted by a live ``ChatManager`` in this process: (database path, session id).
_HOSTED: set[tuple[str, int]] = set()
_HOSTED_LOCK = threading.Lock()


class ChatServerLike(Protocol):
    """What the engine needs of ``runner.opencode.ChatServer`` (tests inject a fake)."""

    session_id: str | None

    def start(self, *, resume: str | None = None, title: str | None = None) -> str: ...
    def send(self, text: str, model_id: str) -> Any: ...  # iterable; ``.result`` after
    def abort(self) -> bool: ...
    def stop(self) -> None: ...


ServerFactory = Callable[..., ChatServerLike]


@dataclass(frozen=True)
class VerifyOutcome:
    """A ``/verify`` (or pre-PR verify) result. ``passed`` None: nothing was run."""

    passed: bool | None
    summary: str
    tail: str = ""


@dataclass
class _Turn:
    """The running turn's accumulators (the proxy's ``on_usage`` adds to them)."""

    row_id: int
    seq: int
    tier: int
    model: str
    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    models: dict[str, int] = field(default_factory=dict)  # config name -> calls answered
    answered_by: str | None = None  # the last model that answered a call
    fallback: str | None = None  # decision 2: the cloud model used while local was busy
    parts: dict[str, str] = field(default_factory=dict)  # part id -> text so far
    held: list[Any] = field(default_factory=list)
    tool_calls: int = 0
    refused: bool = False
    issue: bool = False  # GH #192: an ``/issue <what>``; its reply should hold a draft
    prompt: str = ""  # what the server is sent when it is not ``text`` (an issue turn)
    done: threading.Event = field(default_factory=threading.Event)


@dataclass
class _Live:
    """A session with a running OpenCode server in this process."""

    id: int
    repo: str
    base_branch: str
    branch: str
    ladder: tuple[Rung, ...]
    rung: Rung
    worktree: Any
    server: ChatServerLike
    ctx_cm: Any
    ctx: Any
    trace_id: str
    recorder: Any
    state_dir: Path
    state: str = "idle"
    lock: threading.RLock = field(default_factory=threading.RLock)
    thread: threading.Thread | None = None
    turn: _Turn | None = None
    last: _Turn | None = None
    last_activity: float = 0.0
    first_message: str | None = None
    refused_text: str | None = None
    refused_issue: bool = False  # the refused message was an ``/issue <what>``
    issue_draft: IssueDraft | None = None  # GH #192: kept in memory with the server
    warned: frozenset[tuple[int, tuple[str, ...]]] = frozenset()
    roles: dict[str, str] = field(default_factory=dict)


def _iso(value: Any) -> str | None:
    return None if value is None else value.isoformat() if hasattr(value, "isoformat") else value


def _view(row: Any) -> ChatSession:
    """A store ``ChatSession`` row as this module's ``ChatSession``."""
    return ChatSession(
        id=row.id,
        repo=row.repo,
        base_branch=row.base_branch,
        branch=row.branch,
        state=row.state,
        tier=row.tier,
        model=row.model,
        started_at=_iso(row.started_at) or "",
        worktree=row.worktree,
        base_commit=row.base_commit,
        opencode_session_id=row.opencode_session_id,
        trace_id=row.trace_id,
        pr_number=row.pr_number,
        end_reason=row.end_reason,
        ended_at=_iso(row.ended_at),
    )


def _turn_view(row: Any) -> ChatTurn:
    return ChatTurn(
        session_id=row.session_id,
        seq=row.seq,
        tier=row.tier,
        model=row.model,
        started_at=_iso(row.started_at) or "",
        status=row.status,
        tokens_in=row.tokens_in,
        tokens_out=row.tokens_out,
        cost_usd=row.cost_usd,
        tool_calls=row.tool_calls,
        edits=row.edits,
        ended_at=_iso(row.ended_at),
    )


def _one_line(text: str, limit: int) -> str:
    line = " ".join(str(text).split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _tool_summary(name: str, data: dict[str, Any]) -> str:
    """A one-line summary of a tool call's input (the output is only in the recording)."""
    for key in ("command", "filePath", "path", "pattern", "url", "description"):
        if isinstance(data.get(key), str) and data[key]:
            return _one_line(f"{name} {data[key]}", SUMMARY_LIMIT)
    try:
        raw = json.dumps(data, sort_keys=True, default=str)
    except (TypeError, ValueError):
        raw = ""
    return _one_line(f"{name} {raw}", SUMMARY_LIMIT)


def _refusal_data(r: Refusal) -> dict[str, Any]:
    """The ``refused`` event: the numbers and what the user can do."""
    if r.cap == "local_only":
        hint = "this repo is local only; no approval can send it to a cloud model (/tier down)"
    elif r.cap == "chat_model":
        hint = "the call named a model that is not this session's; it was not sent"
    elif r.cap == "chat_turn":
        hint = "this message used its whole turn budget; send a new message to go on"
    elif r.needs_approval:
        hint = "type /approve to allow this message once"
    else:
        hint = "refused"
    return {
        "cap": r.cap,
        "cap_usd": round(r.cap_usd, 4),
        "spent_usd": round(r.spent_usd, 4),
        "reserved_usd": round(r.reserved_usd, 4),
        "estimate_usd": round(r.estimate_usd, 4),
        "model": r.model,
        "approvable": r.needs_approval,
        "message": r.flag_reason,
        "hint": hint,
    }
