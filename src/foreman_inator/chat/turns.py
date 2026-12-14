"""``ChatManager`` part: messages. A sent line, the cap precheck, the turn thread,
OpenCode events to chat events (role filter, text deltas), the turn's end and the
chat file locks (decision 6)."""

from __future__ import annotations

import contextlib
import logging
import threading
from dataclasses import replace
from typing import Any

from foreman_inator.chat.data import (
    NO_ISSUE_IN_REPLY,
    ChatError,
    ChatTurn,
    Command,
    Rung,
)
from foreman_inator.chat.helpers import (
    issue_action,
    issue_prompt,
    parse_command,
    parse_issue_draft,
    text_delta,
)
from foreman_inator.chat.live import (
    _Live,
    _one_line,
    _refusal_data,
    _tool_summary,
    _Turn,
    _turn_view,
)
from foreman_inator.db.store import StoreError
from foreman_inator.runner import opencode as oc
from foreman_inator.spend import Refusal
from foreman_inator.tracing import otel

log = logging.getLogger("foreman_inator.chat")  # the name it had as one module


class _TurnsMixin:
    """Messages and turns of ``ChatManager``."""

    # ------------------------------------------------------------------ messages

    def _live_or_raise(self, session_id: int) -> _Live:
        live = self._live.get(session_id)
        if live is None:
            state = self.get(session_id).state
            raise ChatError(f"chat session {session_id} is {state}, not open here")
        return live

    def send(self, session_id: int, text: str) -> ChatTurn | Command:
        """One user line: a command is handled here (its reply is an ``info`` event);
        text starts a turn on the current tier's model, on its own thread. Refused
        (``ChatError``) while the session is busy: no queueing (7e). ``/issue <what>``
        is a turn (GH #192): the model writes the draft; the app alone, on the user's
        ``/issue create``, puts it on GitHub."""
        parsed = parse_command(text)
        if isinstance(parsed, Command):
            if parsed.name != "issue" or issue_action(parsed.arg) is not None:
                self.command(session_id, parsed)
                return parsed
            return self._begin_turn(self._live_or_raise(session_id), text, issue=True)
        return self._begin_turn(self._live_or_raise(session_id), parsed)

    def _begin_turn(self, live: _Live, text: str, *, issue: bool = False) -> ChatTurn:
        """Start a turn for ``text``: a message, or (``issue``) an ``/issue <what>``
        line, which stays the turn's text (the record, ``/approve``) while the model is
        sent the draft request built from it (``issue_prompt``)."""
        sid = live.id
        cmd = parse_command(text) if issue else None
        prompt = issue_prompt(cmd.arg) if isinstance(cmd, Command) else ""
        with live.lock:
            if live.state == "closing":
                raise ChatError("closing: /pr or /discard is running")
            if live.state != "idle" or live.turn is not None:
                raise ChatError("still working: /abort or wait")
            rung = live.rung
            self.spend.start_chat_turn(sid)
            row = self.store.add_chat_turn(sid, tier=rung.tier, model=rung.endpoint.name)
            if live.first_message is None:
                live.first_message = text
            live.refused_text = None
            live.refused_issue = False
            live.last_activity = self._clock()
            clean = self.scrub(text)
            if live.recorder is not None:
                live.recorder.user(clean, by="user")
            self._emit(sid, "user", {"text": clean, "turn": row.seq})
            refusal = self._precheck(live, rung)
            if refusal is not None:
                live.refused_text = text
                live.refused_issue = issue
                done = self.store.finish_chat_turn(row.id, "refused")
                self._emit(sid, "refused", {**_refusal_data(refusal), "turn": row.seq})
                return _turn_view(done)
            turn = _Turn(
                row.id, row.seq, rung.tier, rung.endpoint.name, text, issue=issue, prompt=prompt
            )
            live.turn = turn
            live.state = "busy"
            self.store.set_chat_state(sid, "busy")
            self._emit(sid, "status", {"state": "busy", "turn": row.seq})
            thread = threading.Thread(
                target=self._run_turn, args=(live, turn, rung), name=f"chat-{sid}-turn-{row.seq}",
                daemon=True,
            )  # fmt: skip
            live.thread = thread
            thread.start()
            return _turn_view(row)

    def _precheck(self, live: _Live, rung: Rung) -> Refusal | None:
        """Before sending a cloud-tier turn: a local-only repo (7c) or no room under the
        caps refuses it up front unless an approval is waiting (the proxy's spend hook
        checks every call again)."""
        if rung.endpoint.kind != "cloud":
            return None
        now = self.spend.now()
        if not self.store.repo_allows_cloud(live.repo):
            return Refusal(
                "live", "local_only", 0.0, 0.0, 0.0, 0.0, None, now,
                model=rung.endpoint.name, chat_session_id=live.id,
            )  # fmt: skip
        room = self.spend.chat_room(live.id)
        if room is not None and room.cap == "chat_turn":
            return None  # a fresh turn: the proxy's per-call check is the budget's
        if room is not None and not (
            room.needs_approval and self.spend.chat_approval_pending(live.id)
        ):
            return replace(room, model=rung.endpoint.name)
        return None

    def _snapshot(self, live: _Live) -> None:
        """The worktree as it is before this turn, kept on
        ``refs/fman/chat-snapshots/<id>`` in the mirror (``Worktree.snapshot``): if a
        tool deletes the worktree before the stop rule interrupts it, the user loses at
        most this turn's edits. A failure only logs: the turn still runs."""
        try:
            live.worktree.snapshot(f"refs/fman/chat-snapshots/{live.id}")
        except Exception as exc:
            log.warning("chat %s: no snapshot before the turn (%s)", live.id, exc)

    def _run_turn(self, live: _Live, turn: _Turn, rung: Rung) -> None:
        result: Any = None
        error: BaseException | None = None
        try:
            with (
                otel.chat_span(live.id, trace_id=live.trace_id),
                otel.chat_turn_span(live.id, turn.seq, tier=turn.tier, model=turn.model) as span,
            ):
                self._snapshot(live)
                stream = live.server.send(turn.prompt or turn.text, rung.endpoint.model)
                for ev in stream:
                    self._on_event(live, turn, ev)
                    if not turn.refused and self.spend.refusal_for_chat(live.id) is not None:
                        turn.refused = True  # 7e: the turn stops at a refused call
                        live.server.abort()
                result = getattr(stream, "result", None)
                span.set_attribute("chat.answered_by", turn.answered_by or "")
                if turn.fallback:
                    span.set_attribute(
                        "chat.local_fallback", f"local slot busy, used {turn.fallback}"
                    )
        except Exception as exc:
            error = exc
            log.warning("chat %s turn %s failed: %s", live.id, turn.seq, type(exc).__name__)
        finally:
            self._finish_turn(live, turn, result, error)

    def _on_event(self, live: _Live, turn: _Turn, ev: Any) -> None:
        """One OpenCode event -> chat events. Only the model's own text becomes ``text``
        (#86, GH #93): OpenCode publishes a text part for the *user* message too, so
        ``live.roles`` remembers each message's role from its ``message.updated``; a
        part of a ``user`` message is dropped, and one that arrives before its role is
        held until then."""
        sid = live.id
        if isinstance(ev, oc.TextEvent):
            role = live.roles.get(ev.message_id)
            if role == "user":
                return
            if role is None:
                turn.held.append(ev)
            else:
                self._text(live, turn, ev)
        elif isinstance(ev, oc.MessageEvent):
            live.roles[ev.message_id] = ev.role
            self._settle(live, turn, ev.message_id)
        elif isinstance(ev, oc.ToolEvent):
            turn.tool_calls += 1
            self._emit(
                sid,
                "tool",
                {
                    "name": ev.name,
                    "kind": oc.tool_kind(ev.name),
                    "summary": _tool_summary(ev.name, dict(ev.input or {})),
                    "is_error": bool(ev.is_error),
                },
            )
        elif isinstance(ev, oc.ErrorEvent):
            self._emit(sid, "error", {"message": _one_line(ev.message or ev.name, 500)})
        elif isinstance(ev, oc.StatusEvent) and ev.status == "retry":
            self._emit(sid, "status", {"state": "retry", "turn": turn.seq})

    def _text(self, live: _Live, turn: _Turn, ev: Any) -> None:
        """One model text part (the whole text so far) -> a ``text`` append or replace."""
        new = self.scrub(ev.text)
        mode, text = text_delta(turn.parts.get(ev.part_id, ""), new)
        turn.parts[ev.part_id] = new
        if text or mode == "replace":
            self._emit(live.id, "text", {"part": ev.part_id, "mode": mode, "text": text})

    def _settle(self, live: _Live, turn: _Turn, message_id: str | None) -> None:
        """The held text parts of ``message_id`` (every held part when None, at the turn's
        end): dropped for a ``user`` message, shown otherwise. A part whose role never
        came is shown: nothing says it is the user's, and a dropped event stream can lose
        the model's ``message.updated`` too."""
        kept: list[Any] = []
        for ev in turn.held:
            if message_id is not None and ev.message_id != message_id:
                kept.append(ev)
            elif live.roles.get(ev.message_id) != "user":
                self._text(live, turn, ev)
        turn.held = kept

    def _finish_turn(
        self, live: _Live, turn: _Turn, result: Any, error: BaseException | None
    ) -> None:
        sid = live.id
        self._settle(live, turn, None)
        refusal = self.spend.refusal_for_chat(sid)
        if refusal is not None:
            status = "refused"
        elif result is not None:
            status = result.status
        else:
            status = "errored"
        with live.lock:
            try:  # decision 6 first, so a finished turn row means its locks are taken
                self._touch_locks(live)
            except Exception as exc:
                log.warning("chat %s: taking locks failed: %s", sid, type(exc).__name__)
            with contextlib.suppress(StoreError):
                self.store.finish_chat_turn(
                    turn.row_id,
                    status,
                    tokens_in=turn.tokens_in or getattr(result, "tokens_in", 0),
                    tokens_out=turn.tokens_out or getattr(result, "tokens_out", 0),
                    cost_usd=turn.cost_usd,
                    tool_calls=max(turn.tool_calls, getattr(result, "tool_calls", 0)),
                    edits=getattr(result, "edits", 0),
                )
            if refusal is not None:
                live.refused_text = turn.text
                live.refused_issue = turn.issue
                self._emit(sid, "refused", {**_refusal_data(refusal), "turn": turn.seq})
            elif status != "finished":
                msg = getattr(result, "error", None) or (str(error) if error else status)
                self._emit(sid, "error", {"message": _one_line(msg, 500), "turn": turn.seq})
            elif turn.issue:
                self._take_issue_draft(live, turn)
            models = sorted(turn.models)
            self._emit(
                sid,
                "status",
                {
                    "state": "idle",
                    "turn": turn.seq,
                    "status": status,
                    "tier": turn.tier,
                    "model": turn.model,
                    "answered_by": turn.answered_by,
                    "models": models,
                    "fallback": turn.fallback,
                    "cost_usd": round(turn.cost_usd, 6),
                },
            )
            self._emit(sid, "cost", self.cost(sid))
            live.last = turn
            live.turn = None
            live.last_activity = self._clock()
            if live.state == "busy" and self._live.get(sid) is live:
                live.state = "idle"
                with contextlib.suppress(StoreError):
                    self.store.set_chat_state(sid, "idle")
            turn.done.set()

    def _take_issue_draft(self, live: _Live, turn: _Turn) -> None:
        """The draft in a finished ``/issue`` turn's reply (GH #192), the text the user
        saw: stored on the session (it replaces a draft not yet created) and shown as
        an ``issue`` event. A reply without one changes nothing: the user is told and
        an earlier draft stays. Called under ``live.lock``, before the turn goes idle."""
        draft = parse_issue_draft("\n\n".join(turn.parts.values()))
        if draft is None:
            self._emit(live.id, "info", {"command": "issue", "text": NO_ISSUE_IN_REPLY})
            return
        live.issue_draft = draft
        self._emit(
            live.id,
            "issue",
            {"kind": "draft", "title": draft.title, "body": draft.body, "turn": turn.seq},
        )

    def _touch_locks(self, live: _Live) -> None:
        """Decision 6: lock what the chat changed; warn about tickets holding the rest.
        Only for a session still open here: a turn thread outliving ``_end`` (shutdown's
        join timed out) or one finishing as ``/pr``/``/discard`` closes it must not take
        locks again after they were released. Called under ``live.lock``, which ``_end``
        and ``_closable`` also take to change the state, so the check cannot go stale."""
        with self._lock:
            current = self._live.get(live.id) is live
        if not current or live.state not in ("idle", "busy"):
            return
        try:
            paths = live.worktree.changed_files()
        except Exception as exc:
            log.warning("chat %s: changed files unknown: %s", live.id, type(exc).__name__)
            return
        if not paths:
            return
        holders = self.locks.chat_touch(live.id, live.repo, paths)
        seen = frozenset((h.ticket_id, tuple(h.paths)) for h in holders)
        if holders and seen != live.warned:
            names = ", ".join(f"#{h.issue_number} ({', '.join(h.paths)})" for h in holders)
            self._emit(
                live.id,
                "warning",
                {
                    "kind": "locks",
                    "holders": [
                        {"ticket": h.ticket_id, "issue": h.issue_number, "paths": list(h.paths)}
                        for h in holders
                    ],
                    "message": f"files this chat edited are held by ticket issue {names}; "
                    "the ticket's PR may conflict",
                },
            )
        live.warned = seen

    def wait_turn(self, session_id: int, timeout: float | None = None) -> ChatTurn | None:
        """Join the running turn (the terminal front end, tests); its finished row."""
        live = self._live.get(session_id)
        if live is not None:
            thread = live.thread
            if thread is not None:
                thread.join(timeout)
        turns = self.store.list_chat_turns(session_id)
        return _turn_view(turns[-1]) if turns else None
