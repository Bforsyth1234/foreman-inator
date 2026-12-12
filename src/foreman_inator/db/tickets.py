"""``Store`` methods for tickets, ``ab:pair`` pairs, post-merge signals and splits."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from foreman_inator.db.attempts import AttemptsMixin
from foreman_inator.db.convert import _row_to, _to_db, _ts
from foreman_inator.db.enums import (
    SIGNAL_KINDS,
    Column,
    LoserOutcome,
    OpponentReason,
    PairSide,
    PairStatus,
    SignalKind,
    Source,
)
from foreman_inator.db.rows import (
    NotFoundError,
    Pair,
    PostMergeSignal,
    SplitAcceptance,
    SplitIssue,
    SplitProposal,
    SplitSubIssue,
    StoreError,
    Ticket,
)


class TicketsMixin(AttemptsMixin):
    """Tickets methods of ``Store`` (store.py)."""

    # -- tickets --

    _TICKET_UPDATABLE = frozenset(
        {
            "title",
            "request",
            "base_branch",
            "pr_number",
            "owned_files",
            "route_reason",
            "trace_id",
            "routed_tier",
            "depends_on",
        }
    )

    def create_ticket(
        self,
        *,
        repo: str,
        issue_number: int,
        title: str,
        request: str,
        base_branch: str,
        source: Source = "issue",
        owned_files: Iterable[str] = (),
        route_reason: str | None = None,
        trace_id: str | None = None,
        routed_tier: int | None = None,
        pair_side: PairSide | None = None,
    ) -> Ticket:
        """A new ticket in ``todo``. ``pair_side`` (#34): 'b' for the opponent side of an
        ``ab:pair`` (it may be open beside the issue's normal ticket); None otherwise."""
        values: dict[str, Any] = {
            "repo": repo,
            "issue_number": issue_number,
            "title": title,
            "request": request,
            "base_branch": base_branch,
            "source": source,
            "owned_files": owned_files,
            "route_reason": route_reason,
            "trace_id": trace_id,
            "routed_tier": routed_tier,
            "column": "todo",
            "created_at": self.now(),
        }
        if pair_side is not None:
            values["pair_side"] = pair_side
        ticket_id = self._insert("tickets", values)
        return self.get_ticket(ticket_id)

    def get_ticket(self, ticket_id: int) -> Ticket:
        row = self._one("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
        if row is None:
            raise NotFoundError(f"no ticket {ticket_id}")
        return _row_to(Ticket, row)

    def find_open_ticket(self, repo: str, issue_number: int) -> Ticket | None:
        """The ticket in todo/in_progress/testing for this issue, if any.

        With an open ``ab:pair`` (#34) this is side A; side B only when it is the one
        open ticket left. ``open_tickets_for_issue`` returns both."""
        row = self._one(
            "SELECT * FROM tickets WHERE repo = ? AND issue_number = ?"
            " AND \"column\" IN ('todo', 'in_progress', 'testing')"
            " ORDER BY COALESCE(pair_side, 'a'), id LIMIT 1",
            (repo, issue_number),
        )
        return _row_to(Ticket, row) if row else None

    def open_tickets_for_issue(self, repo: str, issue_number: int) -> list[Ticket]:
        """Every open ticket for this issue (#34): side A first, then side B."""
        rows = self.query(
            "SELECT * FROM tickets WHERE repo = ? AND issue_number = ?"
            " AND \"column\" IN ('todo', 'in_progress', 'testing')"
            " ORDER BY COALESCE(pair_side, 'a'), id",
            (repo, issue_number),
        )
        return [_row_to(Ticket, r) for r in rows]

    def tickets_for_issue(self, repo: str, issue_number: int) -> list[Ticket]:
        rows = self.query(
            "SELECT * FROM tickets WHERE repo = ? AND issue_number = ? ORDER BY id",
            (repo, issue_number),
        )
        return [_row_to(Ticket, r) for r in rows]

    def list_tickets(
        self, *, column: Column | Sequence[Column] | None = None, repo: str | None = None
    ) -> list[Ticket]:
        where, params = [], []
        if column is not None:
            cols = [column] if isinstance(column, str) else list(column)
            where.append(f'"column" IN ({", ".join("?" for _ in cols)})')
            params.extend(cols)
        if repo is not None:
            where.append("repo = ?")
            params.append(repo)
        sql = "SELECT * FROM tickets"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return [_row_to(Ticket, r) for r in self.query(sql + " ORDER BY id", params)]

    def update_ticket(self, ticket_id: int, **values: Any) -> Ticket:
        """Update plain ticket fields (see ``_TICKET_UPDATABLE``)."""
        self._update("tickets", "id", ticket_id, values, self._TICKET_UPDATABLE)
        return self.get_ticket(ticket_id)

    def set_column(self, ticket_id: int, column: Column) -> Ticket:
        """Move a ticket. ``done_at`` is stamped on done/dropped and cleared otherwise.

        Transition rules belong to the lifecycle (#11); the store only enforces the enum.
        """
        done_at = self.now() if column in ("done", "dropped") else None
        self._update(
            "tickets",
            "id",
            ticket_id,
            {"column": column, "done_at": done_at},
            frozenset({"column", "done_at"}),
        )
        return self.get_ticket(ticket_id)

    def set_accepted_attempt(self, ticket_id: int, attempt_id: int) -> Ticket:
        """Record the user's accept: ticket.accepted_attempt_id and attempt outcome."""
        with self.transaction():
            attempt = self.get_attempt(attempt_id)
            if attempt.ticket_id != ticket_id:
                raise StoreError(f"attempt {attempt_id} belongs to ticket {attempt.ticket_id}")
            self._update(
                "tickets",
                "id",
                ticket_id,
                {"accepted_attempt_id": attempt_id},
                frozenset({"accepted_attempt_id"}),
            )
            self.set_attempt_outcome(attempt_id, "accepted")
        return self.get_ticket(ticket_id)

    def flag_ticket(self, ticket_id: int, reason: str) -> Ticket:
        """Mark a ticket as handed to the user (invariant 7e)."""
        self._update(
            "tickets",
            "id",
            ticket_id,
            {"flag_reason": reason, "flagged_at": self.now()},
            frozenset({"flag_reason", "flagged_at"}),
        )
        return self.get_ticket(ticket_id)

    def clear_flag(self, ticket_id: int) -> Ticket:
        self._update(
            "tickets",
            "id",
            ticket_id,
            {"flag_reason": None, "flagged_at": None},
            frozenset({"flag_reason", "flagged_at"}),
        )
        return self.get_ticket(ticket_id)

    # -- pairs (#34 ab:pair, migration 016) --

    def create_pair(
        self,
        *,
        ticket_a: int,
        ticket_b: int,
        opponent_variant: str,
        opponent_reason: OpponentReason,
        experiment_id: int | None = None,
    ) -> Pair:
        """Link two sibling tickets on one issue as a running pair.

        ``ticket_b`` must have been created with ``pair_side='b'``; ``ticket_a`` (the
        issue's normal ticket, usually ``pair_side`` None) is marked side 'a' here.
        Neither ticket may already be in a pair."""
        with self.transaction() as conn:
            a, b = self.get_ticket(ticket_a), self.get_ticket(ticket_b)
            if (a.repo, a.issue_number) != (b.repo, b.issue_number):
                raise StoreError(
                    f"tickets {a.id} and {b.id} are on different issues"
                    f" ({a.repo}#{a.issue_number}, {b.repo}#{b.issue_number})"
                )
            if b.pair_side != "b":
                raise StoreError(f"ticket {b.id} is not a side-b ticket")
            if a.pair_side == "b":
                raise StoreError(f"ticket {a.id} is a side-b ticket")
            for t in (a, b):
                if self.pair_for_ticket(t.id) is not None:
                    raise StoreError(f"ticket {t.id} is already in a pair")
            if a.pair_side is None:
                conn.execute("UPDATE tickets SET pair_side = 'a' WHERE id = ?", (a.id,))
            pair_id = self._insert(
                "pairs",
                {
                    "repo": a.repo,
                    "issue_number": a.issue_number,
                    "ticket_a": a.id,
                    "ticket_b": b.id,
                    "opponent_variant": opponent_variant,
                    "opponent_reason": opponent_reason,
                    "experiment_id": experiment_id,
                    "status": "running",
                    "created_at": self.now(),
                },
            )
        return self.get_pair(pair_id)

    def get_pair(self, pair_id: int) -> Pair:
        row = self._one("SELECT * FROM pairs WHERE id = ?", (pair_id,))
        if row is None:
            raise NotFoundError(f"no pair {pair_id}")
        return _row_to(Pair, row)

    def pair_for_ticket(self, ticket_id: int) -> Pair | None:
        """The pair this ticket is a side of (any status), or None for an unpaired one."""
        row = self._one(
            "SELECT * FROM pairs WHERE ticket_a = ? OR ticket_b = ?", (ticket_id, ticket_id)
        )
        return _row_to(Pair, row) if row else None

    def sibling(self, ticket_id: int) -> Ticket | None:
        """The other side's ticket (any column), or None for an unpaired ticket."""
        pair = self.pair_for_ticket(ticket_id)
        return None if pair is None else self.get_ticket(pair.other(ticket_id))

    def decide_pair(
        self, pair_id: int, *, winner_ticket_id: int, loser_outcome: LoserOutcome
    ) -> Pair:
        """Record the result of a running pair: ``winner_ticket_id`` won; the other side
        lost by ``loser_outcome`` ('merged_other' or 'rejected').

        Deciding again with the same result is a no-op (a re-read event); a different
        result, or deciding a dropped pair, raises ``StoreError``."""
        with self.transaction():
            pair = self.get_pair(pair_id)
            pair.other(winner_ticket_id)  # raises unless the winner is one of its sides
            if pair.status == "decided":
                if (pair.winner_ticket_id, pair.loser_outcome) == (
                    winner_ticket_id,
                    loser_outcome,
                ):
                    return pair
                raise StoreError(
                    f"pair {pair_id} is already decided (winner ticket {pair.winner_ticket_id})"
                )
            if pair.status != "running":
                raise StoreError(f"pair {pair_id} is {pair.status}")
            self._update(
                "pairs",
                "id",
                pair_id,
                {
                    "status": "decided",
                    "winner_ticket_id": winner_ticket_id,
                    "loser_outcome": loser_outcome,
                    "decided_at": self.now(),
                },
                frozenset({"status", "winner_ticket_id", "loser_outcome", "decided_at"}),
            )
        return self.get_pair(pair_id)

    def set_pair_opponent(
        self,
        pair_id: int,
        *,
        opponent_variant: str,
        opponent_reason: OpponentReason,
        experiment_id: int | None = None,
    ) -> Pair:
        """Re-choose a running pair's opponent (#16: once side A is routed, before side
        B's first attempt). A decided or dropped pair raises ``StoreError``."""
        with self.transaction():
            pair = self.get_pair(pair_id)
            if pair.status != "running":
                raise StoreError(f"pair {pair_id} is {pair.status}")
            self._update(
                "pairs",
                "id",
                pair_id,
                {
                    "opponent_variant": opponent_variant,
                    "opponent_reason": opponent_reason,
                    "experiment_id": experiment_id,
                },
                frozenset({"opponent_variant", "opponent_reason", "experiment_id"}),
            )
        return self.get_pair(pair_id)

    def drop_pair(self, pair_id: int) -> Pair:
        """End a running pair with no result (both PRs closed, issue closed, a label
        removed). Dropping a dropped pair is a no-op; a decided pair keeps its result
        and raises ``StoreError``."""
        with self.transaction():
            pair = self.get_pair(pair_id)
            if pair.status == "dropped":
                return pair
            if pair.status != "running":
                raise StoreError(f"pair {pair_id} is {pair.status}")
            self._update(
                "pairs",
                "id",
                pair_id,
                {"status": "dropped", "decided_at": self.now()},
                frozenset({"status", "decided_at"}),
            )
        return self.get_pair(pair_id)

    def list_pairs(
        self,
        *,
        repo: str | None = None,
        issue_number: int | None = None,
        status: PairStatus | Sequence[PairStatus] | None = None,
        experiment_id: int | None = None,
    ) -> list[Pair]:
        """Pairs matching every given filter, oldest first."""
        where: list[str] = []
        params: list[Any] = []
        if repo is not None:
            where.append("repo = ?")
            params.append(repo)
        if issue_number is not None:
            where.append("issue_number = ?")
            params.append(issue_number)
        if status is not None:
            statuses = [status] if isinstance(status, str) else list(status)
            where.append(f"status IN ({', '.join('?' for _ in statuses)})")
            params.extend(statuses)
        if experiment_id is not None:
            where.append("experiment_id = ?")
            params.append(experiment_id)
        sql = "SELECT * FROM pairs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return [_row_to(Pair, r) for r in self.query(sql + " ORDER BY id", params)]

    # -- post-merge signals (#24, migration 009) --

    def merged_tickets(self, *, since: datetime, repo: str | None = None) -> list[Ticket]:
        """Tickets the user merged (done, with an accepted attempt and a PR) whose
        ``done_at`` is at or after ``since``, oldest first."""
        sql = (
            "SELECT * FROM tickets WHERE \"column\" = 'done' AND accepted_attempt_id IS NOT NULL"
            " AND pr_number IS NOT NULL AND done_at >= ?"
        )
        params: list[Any] = [_ts(since)]
        if repo is not None:
            sql += " AND repo = ?"
            params.append(repo)
        return [_row_to(Ticket, r) for r in self.query(sql + " ORDER BY done_at, id", params)]

    def record_post_merge_signal(
        self,
        ticket_id: int,
        kind: SignalKind,
        *,
        at: datetime,
        detail: str = "",
        attempt_id: int | None = None,
    ) -> bool:
        """Record a signal once per (ticket, kind). True if new, False if already there.

        ``attempt_id`` defaults to the ticket's accepted attempt."""
        if kind not in SIGNAL_KINDS:
            raise ValueError(f"unknown post-merge signal kind {kind!r}")
        if attempt_id is None:
            attempt_id = self.get_ticket(ticket_id).accepted_attempt_id
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO post_merge_signals"
                " (ticket_id, attempt_id, kind, at, detail, recorded_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (ticket_id, attempt_id, kind, _ts(at), detail, _ts(self.now())),
            )
            return cur.rowcount == 1

    def list_post_merge_signals(
        self, *, ticket_id: int | None = None, kind: SignalKind | None = None
    ) -> list[PostMergeSignal]:
        where, params = [], []
        if ticket_id is not None:
            where.append("ticket_id = ?")
            params.append(ticket_id)
        if kind is not None:
            where.append("kind = ?")
            params.append(kind)
        sql = "SELECT * FROM post_merge_signals"
        if where:
            sql += " WHERE " + " AND ".join(where)
        out = []
        for r in self.query(sql + " ORDER BY id", params):
            sig = _row_to(PostMergeSignal, r)
            out.append(replace(sig, at=datetime.fromisoformat(r["at"])))
        return out

    # -- split proposals (#176, migration 020) --

    def record_split_proposal(self, ticket_id: int, sub_issues: Iterable[Any]) -> SplitProposal:
        """Store the split proposed for ``ticket_id``: its sub-issues (anything with a
        ``title``, ``body`` and ``files``, such as ``decompose.SubIssue``) as posted, in
        order. One proposal per ticket, all or nothing.

        ``ValueError`` for no sub-issue; ``sqlite3.IntegrityError`` for a ticket that does
        not exist, or that already has a proposal."""
        rows = [
            (ticket_id, position, s.title, s.body, _to_db("files", s.files))
            for position, s in enumerate(sub_issues, 1)
        ]
        if not rows:
            raise ValueError("a split proposal needs at least one sub-issue")
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO split_proposals (ticket_id, created_at) VALUES (?, ?)",
                (ticket_id, _ts(self.now())),
            )
            conn.executemany(
                "INSERT INTO split_sub_issues (ticket_id, position, title, body, files)"
                " VALUES (?, ?, ?, ?, ?)",
                rows,
            )
        stored = self.split_proposal(ticket_id)
        assert stored is not None  # just written
        return stored

    def split_proposal(self, ticket_id: int) -> SplitProposal | None:
        """The split proposal stored for ``ticket_id``, or None: a ticket routed before
        020, one that was not split, or one whose proposal could not be stored."""
        row = self._one("SELECT * FROM split_proposals WHERE ticket_id = ?", (ticket_id,))
        if row is None:
            return None
        sub_issues = tuple(self._split_sub_issues("ticket_id = ?", (ticket_id,)))
        return replace(_row_to(SplitProposal, row), sub_issues=sub_issues)

    def uncreated_split_issues(self, ticket_id: int) -> list[SplitSubIssue]:
        """The stored proposal's sub-issues that have no issue recorded yet, in order:
        what is left to create. Empty for a ticket without a stored proposal."""
        return self._split_sub_issues("ticket_id = ? AND issue_number IS NULL", (ticket_id,))

    def _split_sub_issues(self, where: str, params: Sequence[Any]) -> list[SplitSubIssue]:
        rows = self.query(
            "SELECT * FROM split_sub_issues WHERE " + where + " ORDER BY position", params
        )
        return [_row_to(SplitSubIssue, r) for r in rows]

    def accept_split(
        self, ticket_id: int, *, accepted_by: str, label_event_id: int
    ) -> SplitAcceptance:
        """Record that ``accepted_by`` accepted the split proposed for ``ticket_id``, by
        the label event ``label_event_id``.

        ``NotFoundError`` when the ticket has no stored proposal. The same label event
        again returns the same record (an event read twice); another one raises
        ``StoreError``."""
        with self.transaction():
            if self.split_proposal(ticket_id) is None:
                raise NotFoundError(f"no split proposal for ticket {ticket_id}")
            stored = self.split_acceptance(ticket_id)
            if stored is not None:
                if stored.label_event_id != label_event_id:
                    raise StoreError(
                        f"the split of ticket {ticket_id} is already accepted"
                        f" (label event {stored.label_event_id})"
                    )
                return stored
            self._insert(
                "split_acceptances",
                {
                    "ticket_id": ticket_id,
                    "accepted_by": accepted_by,
                    "label_event_id": label_event_id,
                    "accepted_at": self.now(),
                },
            )
        stored = self.split_acceptance(ticket_id)
        assert stored is not None  # just written
        return stored

    def split_acceptance(self, ticket_id: int) -> SplitAcceptance | None:
        """The record of the user accepting ``ticket_id``'s split, or None."""
        row = self._one("SELECT * FROM split_acceptances WHERE ticket_id = ?", (ticket_id,))
        return _row_to(SplitAcceptance, row) if row else None

    def record_split_issue(self, ticket_id: int, position: int, issue_number: int) -> SplitIssue:
        """Record that sub-issue ``position`` of ``ticket_id``'s accepted split is now the
        GitHub issue ``issue_number``. Called once per created issue, in any order.

        ``NotFoundError`` when the ticket has no such sub-issue, or its split is not
        accepted. The same number again returns the same record (an event read twice);
        another number for the sub-issue, or one that is already a sub-issue's issue in
        this repository, raises ``StoreError``."""
        with self.transaction() as conn:
            row = self._one(
                "SELECT * FROM split_sub_issues WHERE ticket_id = ? AND position = ?",
                (ticket_id, position),
            )
            if row is None:
                raise NotFoundError(f"no sub-issue {position} of ticket {ticket_id}")
            if self.split_acceptance(ticket_id) is None:
                raise NotFoundError(f"no accepted split for ticket {ticket_id}")
            repo = self.get_ticket(ticket_id).repo
            if row["issue_number"] != issue_number:
                if row["issue_number"] is not None:
                    raise StoreError(
                        f"sub-issue {position} of ticket {ticket_id} is already issue"
                        f" {row['issue_number']}, not {issue_number}"
                    )
                taken = self._one(
                    "SELECT s.ticket_id, s.position FROM split_sub_issues s"
                    " JOIN tickets t ON t.id = s.ticket_id"
                    " WHERE t.repo = ? AND s.issue_number = ?",
                    (repo, issue_number),
                )
                if taken is not None:
                    raise StoreError(
                        f"issue {issue_number} in {repo} is already sub-issue"
                        f" {taken['position']} of ticket {taken['ticket_id']}"
                    )
                conn.execute(
                    "UPDATE split_sub_issues SET issue_number = ?, issue_created_at = ?"
                    " WHERE ticket_id = ? AND position = ?",
                    (issue_number, _ts(self.now()), ticket_id, position),
                )
            stored = self.split_issue_for(repo, issue_number)
            assert stored is not None
            return stored

    def split_issue_for(self, repo: str, issue_number: int) -> SplitIssue | None:
        """The sub-issue of an accepted split that ``issue_number`` was created from, or
        None: an unknown number, one of another repository, or one of a split nobody
        accepted."""
        row = self._one(
            "SELECT s.ticket_id, s.position, s.issue_number, s.issue_created_at AS created_at"
            " FROM split_sub_issues s"
            " JOIN split_acceptances a ON a.ticket_id = s.ticket_id"
            " JOIN tickets t ON t.id = s.ticket_id"
            " WHERE t.repo = ? AND s.issue_number = ?",
            (repo, issue_number),
        )
        return _row_to(SplitIssue, row) if row else None
