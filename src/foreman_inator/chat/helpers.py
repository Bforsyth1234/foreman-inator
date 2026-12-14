"""Pure chat helpers: the command parser, the chat branch name, the per-session tier
ladder and tier moves, the text-part delta, the ``EventBuffer`` (``Last-Event-ID`` replay)
and the ``/issue`` draft (the request to the model, the parser of its reply). Imports only
``chat.data``."""

from __future__ import annotations

import re
import threading
from collections.abc import Iterable
from typing import Any, Literal

from foreman_inator.chat.data import (
    _ALIASES,
    CHAT_BRANCH_PREFIX,
    COMMANDS,
    DEFAULT_START_TIER,
    EVENT_BUFFER,
    ISSUE_BODY_LIMIT,
    ISSUE_TITLE_LIMIT,
    ChatError,
    ChatEvent,
    Command,
    IssueDraft,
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


#: The ``/issue`` sub-commands (GH #192). Only the whole argument is one: ``/issue create a
#: login page`` is a request to draft, not to create.
ISSUE_ACTIONS: tuple[str, ...] = ("create", "discard")

_FENCE_OPEN = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_FENCE_CLOSE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*")
_TITLE_LINE = re.compile(r"title[ \t]*:[ \t]*(.*)", re.IGNORECASE)


def issue_action(arg: str) -> str | None:
    """What a ``/issue`` line asks for: ``"create"`` or ``"discard"`` when the argument is
    exactly that word, ``"show"`` when there is none, else None: the argument describes
    the issue, and the model drafts it."""
    stripped = arg.strip()
    if not stripped:
        return "show"
    head, _, rest = stripped.partition(" ")
    if head.lower() in ISSUE_ACTIONS and not rest.strip():
        return head.lower()
    return None


def issue_prompt(what: str) -> str:
    """What the model is sent on ``/issue <what>``: the user's words and the one form the
    reply must have for ``parse_issue_draft``. The model only writes the draft: the app
    puts the issue on GitHub, without labels, after the user says so."""
    return (
        f"Draft a GitHub issue for this repository from the user's request: {what}\n\n"
        "Reply with the draft and nothing else, in exactly this form (the fence is four "
        "backticks so that the body may hold fenced code):\n\n"
        "````issue\n"
        "title: <one line>\n"
        "\n"
        "<the body, in Markdown: what is wrong or wanted, where, and how to check it>\n"
        "````\n\n"
        "Keep the title on one line. Do not use GitHub or any tool that reaches it: "
        "nothing is created until the user approves the draft. Do not put labels in the "
        "draft; the issue is created without any."
    )


def _units(text: str) -> int:
    """Length in UTF-16 code units (a character above U+FFFF counts as two)."""
    return len(text.encode("utf-16-le")) // 2


def _clip(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` UTF-16 code units, never inside a character."""
    if _units(text) <= limit:
        return text
    out: list[str] = []
    used = 0
    for ch in text:
        used += 2 if ord(ch) > 0xFFFF else 1
        if used > limit:
            break
        out.append(ch)
    return "".join(out).rstrip()


def _fenced_blocks(text: str) -> list[tuple[str, str]]:
    """Every fenced code block of ``text`` as ``(info string, content)``, in order. The
    fences CommonMark knows: three or more backticks or tildes after at most three spaces,
    closed by a line of at least as many of the same character and nothing else. A fence
    that is never closed runs to the end (a reply cut short still holds its draft)."""
    blocks: list[tuple[str, str]] = []
    fence: tuple[str, int] | None = None  # the open fence's character and length
    info = ""
    lines: list[str] = []
    for line in text.split("\n"):
        if fence is None:
            opened = _FENCE_OPEN.fullmatch(line)
            if opened is not None and not (opened.group(1)[0] == "`" and "`" in opened.group(2)):
                fence = (opened.group(1)[0], len(opened.group(1)))
                info = opened.group(2).strip()
                lines = []
            continue
        closing = _FENCE_CLOSE.fullmatch(line)
        if (
            closing is not None
            and closing.group(1)[0] == fence[0]
            and len(closing.group(1)) >= fence[1]
        ):
            blocks.append((info, "\n".join(lines)))
            fence = None
            continue
        lines.append(line)
    if fence is not None:
        blocks.append((info, "\n".join(lines)))
    return blocks


def _draft_in(block: str) -> IssueDraft | None:
    """The draft one block holds: a ``title: <one line>`` first line, then the body. None
    when the block is not of that form, or its title or body is empty."""
    content = block.strip()
    if not content:
        return None
    head, _, rest = content.partition("\n")
    m = _TITLE_LINE.fullmatch(head.strip())
    if m is None:
        return None
    clean = "".join(" " if c.isspace() or not c.isprintable() else c for c in m.group(1))
    title, body = " ".join(clean.split()), rest.strip()
    if not title or not body:
        return None
    return IssueDraft(_clip(title, ISSUE_TITLE_LIMIT), _clip(body, ISSUE_BODY_LIMIT))


def parse_issue_draft(text: str) -> IssueDraft | None:
    """The issue draft in a model reply to ``/issue <what>``, or None when the reply has
    none. A draft is one fenced block whose first line is ``title: <one line>`` and whose
    other lines are the body: a block tagged ``issue`` when there is one, else any block.
    When several qualify the last wins. The text is the model's, untrusted: it is kept as
    written, with the title on one line and both cut to GitHub's limits."""
    blocks = _fenced_blocks(text.replace("\r\n", "\n"))
    tagged = [body for info, body in blocks if info.lower().split()[:1] == ["issue"]]
    for block in reversed(tagged or [body for _, body in blocks]):
        draft = _draft_in(block)
        if draft is not None:
            return draft
    return None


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
