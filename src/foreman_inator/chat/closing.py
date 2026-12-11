"""``ChatManager`` part: how a session ends. ``/pr`` (draft PR), ``/discard``, idle
timeout, host exit (``shutdown``) and crash recovery (``recover``)."""

from __future__ import annotations

import contextlib
import gzip
import json
import logging
from typing import Any

# ``_JOIN_S`` is read through the package at call time, so a test patching
# ``foreman_inator.chat._JOIN_S`` still takes effect (as it did on the one module).
from foreman_inator import chat as _chat_pkg
from foreman_inator.chat.data import (
    FINAL_STATES,
    ChatError,
    ChatSession,
)
from foreman_inator.chat.live import (
    _HOSTED,
    _HOSTED_LOCK,
    CLAIMED_STATES,
    HOST_FILE,
    TAIL_LIMIT,
    TITLE_LIMIT,
    VerifyOutcome,
    _Live,
    _one_line,
    _view,
)
from foreman_inator.db.store import NotFoundError, StoreError
from foreman_inator.runner import sandbox as sb
from foreman_inator.runner.worktree import Worktree
from foreman_inator.tracing.recorder import chat_recording_path

log = logging.getLogger("foreman_inator.chat")  # the name it had as one module


class _ClosingMixin:
    """Ends of ``ChatManager``: PR, discard, idle, shutdown, recovery."""

    # ------------------------------------------------------------------ ends

    def _close_live(self, live: _Live | None, outcome: str, **extra: Any) -> None:
        """Stop the server and the proxy context, close the recording, forget it."""
        if live is None:
            return
        with self._lock:
            if self._live.get(live.id) is live:
                del self._live[live.id]
        with _HOSTED_LOCK:
            _HOSTED.discard(self._db_key(live.id))
        with contextlib.suppress(Exception):
            live.server.stop()
        with contextlib.suppress(Exception):
            live.ctx_cm.__exit__(None, None, None)
        if live.recorder is not None:
            with contextlib.suppress(Exception):
                live.recorder.close(outcome, **extra)
        self.spend.end_chat_session(live.id)
        with contextlib.suppress(OSError):
            (live.state_dir / HOST_FILE).unlink()

    def _closable(self, session_id: int) -> tuple[Any, _Live | None]:
        try:
            row = self.store.get_chat_session(session_id)
        except NotFoundError as exc:
            raise ChatError(f"no chat session {session_id}") from exc
        if row.state in FINAL_STATES:
            raise ChatError(f"chat session {session_id} is already {row.state}")
        live = self._live.get(session_id)
        if live is None and row.state in CLAIMED_STATES and self._host_alive(session_id):
            raise ChatError(f"chat session {session_id} is open in another process")
        if live is not None:
            with live.lock:  # check and claim at once: a message cannot start in between
                if live.state != "idle" or live.turn is not None:
                    raise ChatError("still working: /abort or wait")
                live.state = "closing"
        return row, live

    def open_pr(self, session_id: int, *, title: str | None = None) -> ChatSession:
        """Commit, verify (sandboxed), push ``fman/chat/<id>``, open a **draft** PR with
        no AI review (decision 3, 7a: the bot never marks it ready, merges or approves).
        A failing verify does not block (the user decided); the body's first line says
        so. Then the server stops, the worktree goes (the remote branch stays), the
        locks are released and the row is ``opened_pr``."""
        if self.github is None:
            raise ChatError("no GitHub client: cannot open a PR")
        row, live = self._closable(session_id)
        try:
            self.store.set_chat_state(session_id, "closing")
            wt = live.worktree if live else self._mirror(row.repo).open_chat(session_id)
            pr_title = self._pr_title(session_id, title, live)
            # as for an attempt (``worker_attempt``): under the sandbox the writer cannot
            # read nested instruction files, so its changes to them are undone, and said
            undone: list[str] = []
            if getattr(self.config, "sandbox", "on") != "off":
                undone = wt.restore_instruction_files()
            note = sb.instruction_note(undone)
            if note:
                self._emit(session_id, "warning", {"kind": "instruction_files",
                                                   "paths": undone, "message": note})  # fmt: skip
            msg = f"{pr_title}\n\nFrom foreman-inator chat session {session_id}."
            head = wt.commit_all(msg + (f"\n\n{note}" if note else ""))
            if wt.head_sha() == wt.base_sha:
                raise ChatError("nothing to open: the session changed no files")
            outcome = self._verifier(_view(row), wt)
            body = self._pr_body(_view(row), outcome)
            if note:
                body = f"**{note}**\n\n{body}"
            self._push(wt, self._token())
            pr = self.github.create_draft_pr(
                row.repo, head=row.branch, base=row.base_branch, title=pr_title, body=body
            )
        except Exception as exc:
            with contextlib.suppress(StoreError):
                self.store.set_chat_state(session_id, "idle" if live is not None else "ended")
            if live is not None:
                live.state = "idle"
            if isinstance(exc, ChatError):
                raise
            raise ChatError(f"could not open the PR: {self.scrub(exc)}") from exc
        head_sha = head or wt.head_sha()
        self._close_live(live, "opened_pr", pr_number=pr.number, head_commit=head_sha)
        with contextlib.suppress(Exception):
            wt.remove(delete_branch=True)
        self.store.set_chat_state(
            session_id, "opened_pr", pr_number=pr.number, end_reason="opened_pr"
        )
        self.locks.release_chat(session_id)
        self._emit(session_id, "end", {"reason": "opened_pr", "pr_number": pr.number})
        return self.get(session_id)

    def _first_message(self, session_id: int, live: _Live | None) -> str | None:
        if live is not None and live.first_message:
            return live.first_message
        path = chat_recording_path(self.recordings_dir, session_id)
        side = path.parent / f"{session_id}.files"
        candidates = sorted(side.glob("before-resume-*.jsonl.gz")) + [path]
        for p in candidates:
            try:
                with gzip.open(p, "rt", encoding="utf-8") as fh:
                    for line in fh:
                        row = json.loads(line)
                        if row.get("kind") == "user" and row.get("text"):
                            return str(row["text"])
            except (OSError, ValueError):
                continue
        return None

    def _pr_title(self, session_id: int, title: str | None, live: _Live | None) -> str:
        from foreman_inator.tickets.prompt import defuse

        if title and title.strip():
            return _one_line(self.scrub(title), TITLE_LIMIT)
        first = self._first_message(session_id, live)
        if first and first.strip():
            line = next(ln for ln in first.splitlines() if ln.strip())
            return _one_line(defuse(self.scrub(line)), TITLE_LIMIT)
        return f"Chat session {session_id}"

    def _pr_body(self, session: ChatSession, outcome: VerifyOutcome) -> str:
        """No ticket marker (``publisher.body_ticket_id`` is None), so the worker never
        adopts the PR."""
        from foreman_inator.runner import sandbox as sb
        from foreman_inator.tickets.prompt import defuse

        used: dict[tuple[int, str], None] = {}
        for t in self.store.list_chat_turns(session.id):
            used[(t.tier, t.model)] = None
        models = ", ".join(f"tier {t} {m}" for t, m in used) or "none (no message sent)"
        lines: list[str] = []
        if outcome.passed is False:
            lines += [f"**Verify failed** ({outcome.summary}); opened as asked.", ""]
        lines += [
            f"Opened from chat session {session.id} (branch `{session.branch}` from "
            f"`{session.base_branch}`).",
            "",
            f"- Tiers and models used: {models}",
            f"- Cost: ${self.store.chat_spend(session.id):.2f}",
            f"- Verify: {outcome.summary}",
        ]
        if self.store.repo_allows_chat_network(session.repo):
            lines.append("- Chat network: on for this repo (ports 443/80)")
        lines += [
            "",
            sb.describe(getattr(self.config, "sandbox", "on"), dict(self.config.sandbox_network)),
            "",
            "Not reviewed by the AI reviewer: the user was in the loop for every change.",
        ]
        if outcome.tail:
            tail = defuse(self.scrub(outcome.tail[-TAIL_LIMIT:])).replace("```", "'''")
            lines += ["", "<details><summary>Verify output (tail)</summary>", "", "```text",
                      tail, "```", "</details>"]  # fmt: skip
        return self.scrub("\n".join(lines))

    def discard(self, session_id: int) -> ChatSession:
        """Server stopped, worktree and local branch removed, nothing pushed."""
        row, live = self._closable(session_id)
        self._close_live(live, "discarded")
        if live is not None:
            wt = live.worktree
        else:
            mirror = self._mirror(row.repo)
            wt = Worktree(mirror, mirror.chat_path(session_id), row.branch, row.base_commit or "")
        wt.remove(delete_branch=True)
        self.store.set_chat_state(session_id, "discarded", end_reason="discarded")
        self.locks.release_chat(session_id)
        self._emit(session_id, "end", {"reason": "discarded"})
        return self.get(session_id)

    def _end(self, live: _Live, reason: str) -> None:
        """Idle timeout or host exit: server stopped, worktree kept, locks released,
        row ``ended`` (it can be resumed, opened as a PR or discarded later). The state
        flips under ``live.lock`` first, so a turn thread still running (or about to
        start) cannot take locks or begin a turn after the release below."""
        with live.lock:
            live.state = "ended"
            with self._lock:
                if self._live.get(live.id) is live:
                    del self._live[live.id]
        self._close_live(live, "ended", end_reason=reason)
        with contextlib.suppress(StoreError):
            self.store.set_chat_state(live.id, "ended", end_reason=reason)
        self.locks.release_chat(live.id)
        self._emit(live.id, "end", {"reason": reason})

    def end_idle(self) -> list[int]:
        """Sessions idle past ``idle_minutes`` -> ``ended`` (worktree kept; 7e)."""
        now = self._clock()
        limit = self.idle_minutes * 60.0
        ended = []
        for live in list(self._live.values()):
            with live.lock:  # held through _end: a concurrent send cannot slip in
                stale = live.state == "idle" and live.turn is None
                stale = stale and now - live.last_activity >= limit
                if stale:
                    self._end(live, "idle_timeout")
                    ended.append(live.id)
        return ended

    def shutdown(self) -> None:
        """Host process exit: every live session -> ``ended``; servers stopped."""
        self._stop.set()
        for live in list(self._live.values()):
            if live.turn is not None:
                with contextlib.suppress(Exception):
                    live.server.abort()
                if live.thread is not None:
                    live.thread.join(_chat_pkg._JOIN_S)
            self._end(live, "host_exit")
        if self._owns_proxy and self.proxy is not None:
            with contextlib.suppress(Exception):
                self.proxy.stop()

    def recover(self) -> list[int]:
        """Crash safety: rows that claim a live server no live host has (this one
        included) are settled: ``starting`` -> ``failed`` (its half-made worktree
        removed: nothing of the user's is in it; a resume that died while opening, which
        has an OpenCode session id, -> ``ended`` instead, worktree kept),
        ``idle``/``busy``/``closing`` -> ``ended`` (``host_restart``; worktree kept,
        resumable); their running turns
        -> ``errored``. Any lock held by a session that is not open goes (decision 6)."""
        fixed = []
        for row in self.store.list_chat_sessions(states=CLAIMED_STATES):
            if row.id in self._live or row.id in self._starting or self._host_alive(row.id):
                continue
            for t in self.store.list_chat_turns(row.id):
                if t.status is None:
                    with contextlib.suppress(StoreError):
                        self.store.finish_chat_turn(t.id, "errored")
            if row.state == "starting" and not row.opencode_session_id:
                with contextlib.suppress(Exception):
                    mirror = self._mirror(row.repo)
                    Worktree(mirror, mirror.chat_path(row.id), row.branch, "").remove()
                self.store.set_chat_state(row.id, "failed", end_reason="host_restart")
            else:
                self.store.set_chat_state(row.id, "ended", end_reason="host_restart")
            fixed.append(row.id)
        holders = {lk.chat_session_id for lk in self.store.list_locks() if lk.chat_session_id}
        for sid in sorted(holders):
            if sid in self._live:
                continue
            state = self.store.get_chat_session(sid).state
            if state not in CLAIMED_STATES or not self._host_alive(sid):
                self.locks.release_chat(sid)
        return fixed
