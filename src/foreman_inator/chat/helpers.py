"""Pure chat helpers: the command parser, the chat branch name, the per-session tier
ladder and tier moves, the text-part delta and the ``EventBuffer`` (``Last-Event-ID``
replay). Imports only ``chat.data``."""

from __future__ import annotations

import threading
from collections.abc import Iterable
from typing import Any, Literal

from foreman_inator.chat.data import (
    _ALIASES,
    CHAT_BRANCH_PREFIX,
    COMMANDS,
    DEFAULT_START_TIER,
    EVENT_BUFFER,
    ChatError,
    ChatEvent,
    Command,
    Rung,
)
from foreman_inator.config import TIERS, ModelEndpoint

# --------------------------------------------------------------------------- pure helpers


def parse_command(text: str) -> Command | str:
    """A message line -> a ``Command``, or the text to send to the model.

    A line starting with ``/`` is a command (``/up`` and ``/down`` are short for ``/tier
    up|down``); ``//`` sends the rest as text with one ``/`` removed. An unknown command
    raises ``ChatError`` rather than going to the model (a typo must not cost a turn)."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return text
    if stripped.startswith("//"):
        return stripped[1:]
    head, _, rest = stripped[1:].partition(" ")
    name = head.lower()
    if name in _ALIASES:
        name, arg = _ALIASES[name]
        return Command(name, arg)  # type: ignore[arg-type]
    if name not in COMMANDS:
        raise ChatError(f"unknown command /{head}; /help lists them")
    return Command(name, rest.strip())  # type: ignore[arg-type]


def chat_branch(session_id: int) -> str:
    """The session's branch, ``fman/chat/<id>`` (7a: always under ``fman/``)."""
    if isinstance(session_id, bool) or not isinstance(session_id, int) or session_id < 1:
        raise ValueError(f"chat session id must be a positive int, not {session_id!r}")
    return f"{CHAT_BRANCH_PREFIX}{session_id}"


def tier_ladder(models: Iterable[ModelEndpoint], *, local_only: bool = False) -> tuple[Rung, ...]:
    """The session's ladder: per tier, the first model in try order; tiers with no model
    skipped. ``local_only`` (#49, a repo set ``cloud = false``) keeps local models only."""
    first: dict[int, ModelEndpoint] = {}
    for m in models:
        if local_only and m.kind != "local":
            continue
        if m.tier in TIERS and m.tier not in first:
            first[m.tier] = m
    return tuple(Rung(t, first[t]) for t in sorted(first))


def rung_for(ladder: tuple[Rung, ...], tier: int) -> Rung:
    """The rung of ``tier``; ``ChatError`` when the ladder has none."""
    for r in ladder:
        if r.tier == tier:
            return r
    have = ", ".join(str(r.tier) for r in ladder) or "none"
    raise ChatError(f"tier {tier} has no model for this session (tiers: {have})")


def start_rung(
    ladder: tuple[Rung, ...], tier: int | None = None, *, default_tier: int = DEFAULT_START_TIER
) -> Rung:
    """The rung a session starts on: ``tier`` if given (must exist), else the lowest rung
    at or above ``default_tier`` (config ``chat_start_tier``), else the lowest rung."""
    if not ladder:
        raise ChatError(
            "no model is available for this repo (a local-only repo needs a local model)"
        )
    if tier is not None:
        return rung_for(ladder, tier)
    for r in ladder:
        if r.tier >= default_tier:
            return r
    return ladder[0]


def move_tier(ladder: tuple[Rung, ...], current: int, arg: str) -> Rung:
    """``/tier up`` / ``down`` / ``N`` from ``current``. Applies to the next message only
    (the caller's job). ``ChatError`` at the top, the bottom or for a tier not in the
    ladder; for a local-only ladder the top is the last local tier."""
    arg = arg.strip().lower()
    tiers = [r.tier for r in ladder]
    if arg in ("", "up"):
        higher = [r for r in ladder if r.tier > current]
        if not higher:
            raise ChatError(f"already on the top tier available here (tier {current})")
        return higher[0]
    if arg == "down":
        lower = [r for r in ladder if r.tier < current]
        if not lower:
            raise ChatError(f"already on the lowest tier available here (tier {current})")
        return lower[-1]
    if arg.isdigit():
        return rung_for(ladder, int(arg))
    raise ChatError(f"/tier takes up, down or a tier number ({tiers}), not {arg!r}")


def text_delta(prev: str, new: str) -> tuple[Literal["append", "replace"], str]:
    """OpenCode sends a text part's whole text so far (``runner.opencode.TextEvent``).
    Returns ``("append", suffix)`` when ``new`` extends ``prev`` (the usual case), else
    ``("replace", new)`` (the part was rewritten)."""
    if new.startswith(prev):
        return "append", new[len(prev) :]
    return "replace", new


class EventBuffer:
    """The last ``limit`` events of a session, for ``Last-Event-ID`` replay. Thread-safe:
    the OpenCode event pump appends while SSE handlers read."""

    def __init__(self, limit: int = EVENT_BUFFER) -> None:
        if limit < 1:
            raise ValueError("limit must be positive")
        self.limit = limit
        self._events: list[ChatEvent] = []
        self._seq = 0
        self._lock = threading.Condition()

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def add(self, type_: str, data: dict[str, Any] | None = None) -> ChatEvent:
        with self._lock:
            ev = ChatEvent(self._seq + 1, type_, dict(data or {}))
            self._seq = ev.seq
            self._events.append(ev)
            if len(self._events) > self.limit:
                del self._events[: len(self._events) - self.limit]
            self._lock.notify_all()
            return ev

    def after(self, seq: int) -> list[ChatEvent]:
        """Events with ``seq`` greater than the given one, oldest first. Events that fell
        out of the buffer are gone (the page then reloads the transcript)."""
        with self._lock:
            return [e for e in self._events if e.seq > seq]

    def wait_after(self, seq: int, timeout: float | None = None) -> list[ChatEvent]:
        """``after(seq)``, waiting up to ``timeout`` seconds (None: forever) for one."""
        with self._lock:
            self._lock.wait_for(lambda: self._seq > seq, timeout)
            return [e for e in self._events if e.seq > seq]
