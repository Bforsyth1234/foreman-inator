"""``Store`` methods for chat sessions and chat turns."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from foreman_inator.db.base import StoreBase
from foreman_inator.db.convert import _row_to
from foreman_inator.db.enums import (
    CHAT_ENDED_STATES,
    CHAT_FINAL_STATES,
    CHAT_STATES,
    CHAT_TURN_STATUSES,
    ChatState,
    ChatTurnStatus,
)
from foreman_inator.db.rows import (
    ChatSession,
    ChatTurn,
    NotFoundError,
    StoreError,
)


class ChatSessionsMixin(StoreBase):
    """ChatSessions methods of ``Store`` (store.py)."""

    # -- chat sessions and turns (#60, migration 012) --

    _CHAT_UPDATABLE = frozenset(
        {"base_commit", "worktree", "tier", "model", "opencode_session_id", "trace_id"}
    )

    def create_chat_session(
        self,
        repo: str,
        *,
        base_branch: str,
        tier: int,
        model: str,
        branch: str | None = None,
        base_commit: str | None = None,
        worktree: str | None = None,
    ) -> ChatSession:
        """A new session row in state ``starting``. ``branch`` defaults to
        ``fman/chat/<id>`` (the id is known only after the insert, so it is set in the
        same transaction)."""
        with self.transaction() as conn:
            session_id = self._insert(
                "chat_sessions",
                {
                    "repo": repo,
                    "base_branch": base_branch,
                    "base_commit": base_commit,
                    "branch": branch or "fman/chat/new",
                    "worktree": worktree,
                    "tier": tier,
                    "model": model,
                    "started_at": self.now(),
                },
            )
            if branch is None:
                conn.execute(
                    "UPDATE chat_sessions SET branch = ? WHERE id = ?",
                    (f"fman/chat/{session_id}", session_id),
                )
        return self.get_chat_session(session_id)

    def get_chat_session(self, session_id: int) -> ChatSession:
        row = self._one("SELECT * FROM chat_sessions WHERE id = ?", (session_id,))
        if row is None:
            raise NotFoundError(f"no chat session {session_id}")
        return _row_to(ChatSession, row)

    def list_chat_sessions(
        self, *, repo: str | None = None, states: Iterable[str] | None = None
    ) -> list[ChatSession]:
        """Sessions, newest first; optionally only ``repo``'s or those in ``states``."""
        where, params = [], []
        if repo is not None:
            where.append("repo = ?")
            params.append(repo)
        if states is not None:
            wanted = list(states)
            if not wanted:
                return []
            where.append(f"state IN ({', '.join('?' for _ in wanted)})")
            params.extend(wanted)
        sql = "SELECT * FROM chat_sessions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return [_row_to(ChatSession, r) for r in self.query(sql + " ORDER BY id DESC", params)]

    def update_chat_session(self, session_id: int, **values: Any) -> ChatSession:
        """Set descriptive fields (see ``_CHAT_UPDATABLE``); the state goes through
        ``set_chat_state``."""
        self._update("chat_sessions", "id", session_id, values, self._CHAT_UPDATABLE)
        return self.get_chat_session(session_id)

    def set_chat_state(
        self,
        session_id: int,
        state: ChatState,
        *,
        end_reason: str | None = None,
        pr_number: int | None = None,
    ) -> ChatSession:
        """Move a session to ``state``.

        ``opened_pr`` / ``discarded`` / ``failed`` are final: leaving one raises
        ``StoreError``. Entering any of ``CHAT_ENDED_STATES`` stamps ``ended_at`` and
        stores ``end_reason``; going back to a live state (resuming an ``ended`` session)
        clears both. ``pr_number`` is required for ``opened_pr``.
        """
        if state not in CHAT_STATES:
            raise ValueError(f"unknown chat state {state!r}; valid: {CHAT_STATES}")
        if state == "opened_pr" and pr_number is None:
            raise ValueError("opened_pr needs the pr_number")
        with self.transaction():
            current = self.get_chat_session(session_id)
            if current.state in CHAT_FINAL_STATES and state != current.state:
                raise StoreError(
                    f"chat session {session_id} is {current.state}; cannot move to {state}"
                )
            values: dict[str, Any] = {"state": state}
            if state in CHAT_ENDED_STATES:
                values["ended_at"] = current.ended_at or self.now()
                values["end_reason"] = end_reason
            else:
                values["ended_at"] = None
                values["end_reason"] = None
            if pr_number is not None:
                values["pr_number"] = pr_number
            self._update("chat_sessions", "id", session_id, values, frozenset(values))
        return self.get_chat_session(session_id)

    def add_chat_turn(self, session_id: int, *, tier: int, model: str) -> ChatTurn:
        """A new running turn (status NULL) with the next ``seq`` for the session."""
        with self.transaction() as conn:
            self.get_chat_session(session_id)  # NotFoundError before the FK error
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM chat_turns WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            turn_id = self._insert(
                "chat_turns",
                {
                    "session_id": session_id,
                    "seq": int(row["n"]),
                    "tier": tier,
                    "model": model,
                    "started_at": self.now(),
                },
            )
        return self.get_chat_turn(turn_id)

    def get_chat_turn(self, turn_id: int) -> ChatTurn:
        row = self._one("SELECT * FROM chat_turns WHERE id = ?", (turn_id,))
        if row is None:
            raise NotFoundError(f"no chat turn {turn_id}")
        return _row_to(ChatTurn, row)

    def list_chat_turns(self, session_id: int) -> list[ChatTurn]:
        rows = self.query(
            "SELECT * FROM chat_turns WHERE session_id = ? ORDER BY seq", (session_id,)
        )
        return [_row_to(ChatTurn, r) for r in rows]

    def finish_chat_turn(
        self,
        turn_id: int,
        status: ChatTurnStatus,
        *,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        cost_usd: float | None = None,
        tool_calls: int | None = None,
        edits: int | None = None,
    ) -> ChatTurn:
        """Stamp ``ended_at`` and the status, and set the turn's totals (None keeps the
        stored value). A turn finishes once: a second call raises ``StoreError``."""
        if status not in CHAT_TURN_STATUSES:
            raise ValueError(f"unknown chat turn status {status!r}; valid: {CHAT_TURN_STATUSES}")
        given = {
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_usd": None if cost_usd is None else float(cost_usd),
            "tool_calls": tool_calls,
            "edits": edits,
        }
        values: dict[str, Any] = {k: v for k, v in given.items() if v is not None}
        values["status"] = status
        values["ended_at"] = self.now()
        with self.transaction():
            if self.get_chat_turn(turn_id).status is not None:
                raise StoreError(f"chat turn {turn_id} has already finished")
            self._update("chat_turns", "id", turn_id, values, frozenset(values))
        return self.get_chat_turn(turn_id)
