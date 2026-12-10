"""``Store`` methods for file locks, held by tickets or chat sessions."""

from __future__ import annotations

from collections.abc import Iterable

from foreman_inator.db.base import StoreBase
from foreman_inator.db.convert import _row_to, _ts
from foreman_inator.db.rows import (
    FileLock,
)


class FileLocksMixin(StoreBase):
    """FileLocks methods of ``Store`` (store.py)."""

    # -- file locks --

    def acquire_locks(self, ticket_id: int, repo: str, paths: Iterable[str]) -> list[FileLock]:
        """All-or-nothing: lock every path for the ticket, or none.

        Returns the conflicting locks held by other tickets or by chat sessions (empty =
        acquired). Paths the ticket already holds are kept. Path normalisation is the
        caller's job (#19).
        """
        wanted = sorted(set(paths))
        if not wanted:
            return []
        marks = ", ".join("?" for _ in wanted)
        with self.transaction() as conn:
            rows = conn.execute(
                f"SELECT * FROM file_locks WHERE repo = ? AND path IN ({marks})"
                " AND ticket_id IS NOT ? ORDER BY path",
                [repo, *wanted, ticket_id],
            ).fetchall()
            if rows:
                return [_row_to(FileLock, r) for r in rows]
            now = _ts(self.now())
            conn.executemany(
                "INSERT INTO file_locks (repo, path, ticket_id, acquired_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (repo, path) DO NOTHING",
                [(repo, p, ticket_id, now) for p in wanted],
            )
        return []

    def list_locks(
        self,
        *,
        repo: str | None = None,
        ticket_id: int | None = None,
        chat_session_id: int | None = None,
    ) -> list[FileLock]:
        """Lock rows, ticket and chat holders alike unless filtered."""
        where, params = [], []
        if repo is not None:
            where.append("repo = ?")
            params.append(repo)
        if ticket_id is not None:
            where.append("ticket_id = ?")
            params.append(ticket_id)
        if chat_session_id is not None:
            where.append("chat_session_id = ?")
            params.append(chat_session_id)
        sql = "SELECT * FROM file_locks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return [_row_to(FileLock, r) for r in self.query(sql + " ORDER BY repo, path", params)]

    def release_locks(self, ticket_id: int) -> int:
        """Drop every lock the ticket holds; return how many."""
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM file_locks WHERE ticket_id = ?", (ticket_id,))
            return cur.rowcount

    # Chat holders (#60, decision 6). Low-level rows only: policy (what to lock, warnings
    # when a ticket holds a file the chat edits, release on /pr, /discard, end) is locks.py's.

    def chat_lock_rows(self, session_id: int) -> list[FileLock]:
        """Every lock the chat session holds, by repo and path."""
        return self.list_locks(chat_session_id=session_id)

    def insert_chat_locks(self, session_id: int, repo: str, paths: Iterable[str]) -> list[FileLock]:
        """Lock each free path for the chat session; return the locks others hold.

        Not all-or-nothing, unlike ``acquire_locks``: a chat never waits on a ticket's
        locks (decision 6), so it takes what is free and the caller warns about the rest.
        Paths the session already holds are kept; one holder per (repo, path) stands.
        """
        wanted = sorted(set(paths))
        if not wanted:
            return []
        marks = ", ".join("?" for _ in wanted)
        with self.transaction() as conn:
            now = _ts(self.now())
            conn.executemany(
                "INSERT INTO file_locks (repo, path, chat_session_id, acquired_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT (repo, path) DO NOTHING",
                [(repo, p, session_id, now) for p in wanted],
            )
            rows = conn.execute(
                f"SELECT * FROM file_locks WHERE repo = ? AND path IN ({marks})"
                " AND chat_session_id IS NOT ? ORDER BY path",
                [repo, *wanted, session_id],
            ).fetchall()
        return [_row_to(FileLock, r) for r in rows]

    def delete_chat_locks(self, session_id: int, paths: Iterable[str] | None = None) -> int:
        """Drop the chat session's locks (all of them, or just ``paths``); return how
        many. Never touches another holder's row."""
        with self.transaction() as conn:
            if paths is None:
                cur = conn.execute(
                    "DELETE FROM file_locks WHERE chat_session_id = ?", (session_id,)
                )
                return cur.rowcount
            wanted = sorted(set(paths))
            if not wanted:
                return 0
            marks = ", ".join("?" for _ in wanted)
            cur = conn.execute(
                f"DELETE FROM file_locks WHERE chat_session_id = ? AND path IN ({marks})",
                [session_id, *wanted],
            )
            return cur.rowcount
