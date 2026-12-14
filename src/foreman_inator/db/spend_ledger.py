"""``Store`` methods for the spend ledger, plan spend, spend approvals and plan
purchases (#205)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from foreman_inator.db.base import StoreBase
from foreman_inator.db.convert import _row_to, _ts
from foreman_inator.db.enums import (
    OPEN_COLUMNS,
    SpendBucket,
)
from foreman_inator.db.rows import (
    Attempt,
    NotFoundError,
    PlanPurchase,
    PlanSpend,
    SpendApproval,
    SpendEntry,
)


class SpendLedgerMixin(StoreBase):
    """SpendLedger methods of ``Store`` (store.py)."""

    # -- spend --

    def record_spend(
        self,
        bucket: SpendBucket,
        cost_usd: float,
        *,
        model: str | None = None,
        ticket_id: int | None = None,
        attempt_id: int | None = None,
        experiment_id: int | None = None,
        chat_session_id: int | None = None,
        plan: bool = False,
        credits: float | None = None,
    ) -> SpendEntry:
        """One ledger row. ``chat_session_id`` (#60) tags a chat call's row; chat rows are
        bucket ``live`` (option C) but nothing here enforces that (``spend`` does).
        ``plan`` (migration 013): a flat-fee plan call at list price, kept out of the caps.
        ``credits`` (migration 014, #85): its estimated Coding Plan credits."""
        values: dict[str, Any] = {
            "bucket": bucket,
            "cost_usd": float(cost_usd),
            "model": model,
            "ticket_id": ticket_id,
            "attempt_id": attempt_id,
            "experiment_id": experiment_id,
            "created_at": self.now(),
        }
        if chat_session_id is not None:
            values["chat_session_id"] = chat_session_id
        if plan:  # only then: a store migrated part-way (before 013) has no column
            values["plan"] = True
        if credits is not None:  # only then, as for ``plan``
            values["credits"] = float(credits)
        entry_id = self._insert("spend_ledger", values)
        row = self._one("SELECT * FROM spend_ledger WHERE id = ?", (entry_id,))
        assert row is not None
        return _row_to(SpendEntry, row)

    def spend_total(
        self, bucket: SpendBucket, *, since: datetime, until: datetime | None = None
    ) -> float:
        """Sum of ``bucket`` spend with ``since <= created_at < until``. Flat-fee plan
        calls (``plan = 1``, migration 013) are left out: they cost nothing extra."""
        sql = "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM spend_ledger"
        sql += " WHERE bucket = ? AND plan = 0 AND created_at >= ?"
        params: list[Any] = [bucket, _ts(since)]
        if until is not None:
            sql += " AND created_at < ?"
            params.append(_ts(until))
        row = self._one(sql, params)
        return float(row["total"]) if row else 0.0

    def chat_spend(self, session_id: int) -> float:
        """Every ledger row's cost for one chat session (#60), all time."""
        row = self._one(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM spend_ledger"
            " WHERE chat_session_id = ?",
            (session_id,),
        )
        return float(row["total"]) if row else 0.0

    def chat_spend_total(self, since: datetime, until: datetime | None = None) -> float:
        """Sum of every chat session's spend with ``since <= created_at < until`` (#60;
        the chat sub-cap, option C). Any bucket: chat rows are ``live`` by contract."""
        sql = "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM spend_ledger"
        sql += " WHERE chat_session_id IS NOT NULL AND plan = 0 AND created_at >= ?"
        params: list[Any] = [_ts(since)]
        if until is not None:
            sql += " AND created_at < ?"
            params.append(_ts(until))
        row = self._one(sql, params)
        return float(row["total"]) if row else 0.0

    def plan_use(
        self, *, since: datetime, until: datetime | None = None
    ) -> dict[str, tuple[int, float]]:
        """Flat-fee plan calls with ``since <= created_at < until``, both buckets, per
        model name: ``(calls, list-price USD)``. What the calls would have cost metered."""
        sql = (
            "SELECT model, COUNT(*) AS n, COALESCE(SUM(cost_usd), 0.0) AS total"
            " FROM spend_ledger WHERE plan = 1 AND created_at >= ?"
        )
        params: list[Any] = [_ts(since)]
        if until is not None:
            sql += " AND created_at < ?"
            params.append(_ts(until))
        rows = self.query(sql + " GROUP BY model", params)
        return {str(r["model"]): (int(r["n"]), float(r["total"])) for r in rows}

    def plan_credits(self, model: str, *, since: datetime, until: datetime | None = None) -> float:
        """#85: estimated Coding Plan credits of ``model``'s plan calls with
        ``since <= created_at < until``, both buckets."""
        sql = (
            "SELECT COALESCE(SUM(credits), 0.0) AS total FROM spend_ledger"
            " WHERE plan = 1 AND model = ? AND created_at >= ?"
        )
        params: list[Any] = [model, _ts(since)]
        if until is not None:
            sql += " AND created_at < ?"
            params.append(_ts(until))
        row = self._one(sql, params)
        return float(row["total"]) if row else 0.0

    def plan_credits_of(self, models: Sequence[str], *, since: datetime, until: datetime) -> float:
        """#169: estimated Coding Plan credits of the ``models``' plan calls with
        ``since <= created_at < until`` (a whole calendar month, for ``plan_quota``'s
        pricing), both buckets; 0 without a model."""
        if not models:
            return 0.0
        marks = ", ".join("?" for _ in models)
        sql = (
            "SELECT COALESCE(SUM(credits), 0.0) AS total FROM spend_ledger"
            f" WHERE plan = 1 AND model IN ({marks}) AND created_at >= ? AND created_at < ?"
        )
        row = self._one(sql, [*models, _ts(since), _ts(until)])
        return float(row["total"]) if row else 0.0

    def plan_call_credits(
        self, models: Sequence[str], *, since: datetime
    ) -> list[tuple[datetime, float]]:
        """#175: the ``models``' plan calls with ``created_at >= since``, both buckets,
        oldest first, as ``(created_at, credits)`` (0 without an estimate): the ledger
        behind ``plan_quota``'s 5-hour windows."""
        if not models:
            return []
        marks = ", ".join("?" for _ in models)
        rows = self.query(
            "SELECT created_at, COALESCE(credits, 0.0) AS credits FROM spend_ledger"
            f" WHERE plan = 1 AND model IN ({marks}) AND created_at >= ?"
            " ORDER BY created_at, id",
            [*models, _ts(since)],
        )
        return [(datetime.fromisoformat(r["created_at"]), float(r["credits"])) for r in rows]

    def spend_entries(
        self, *, since: datetime | None = None, until: datetime | None = None
    ) -> list[SpendEntry]:
        """#169: the ledger rows with ``since <= created_at < until`` (either may be
        open), plan and metered alike, in order, for ``plan_quota``'s pricing."""
        clauses: list[str] = []
        params: list[Any] = []
        for op, bound in ((">=", since), ("<", until)):
            if bound is not None:
                clauses.append(f"created_at {op} ?")
                params.append(_ts(bound))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.query(f"SELECT * FROM spend_ledger{where} ORDER BY id", params)
        return [_row_to(SpendEntry, r) for r in rows]

    # Read-only: the plan part of an attempt's or a ticket's spend, for the cost displays.
    _PLAN_COLS = (
        "COALESCE(SUM(l.cost_usd), 0.0) AS list_usd, COALESCE(SUM(l.credits), 0.0) AS credits,"
        " COUNT(*) AS calls, SUM(CASE WHEN l.credits IS NULL THEN 1 ELSE 0 END) AS no_credits"
    )

    def _plan_rows(self, sql: str, ids: Sequence[int]) -> dict[int, PlanSpend]:
        if not ids:
            return {}
        marks = ", ".join("?" for _ in ids)
        try:
            rows = self.query(sql.format(marks=marks), [int(i) for i in ids])
        except sqlite3.OperationalError:  # a store from before migration 013/014
            return {}
        return {
            int(r["id"]): PlanSpend(
                float(r["list_usd"]), float(r["credits"]), int(r["calls"]), int(r["no_credits"])
            )
            for r in rows
        }

    def attempt_plan_spend(
        self, attempt_ids: Iterable[int], *, review: bool = False
    ) -> dict[int, PlanSpend]:
        """Per attempt id, its flat-fee plan calls (``plan = 1`` ledger rows); attempts
        with none are left out. A review's calls carry the reviewed attempt's id, so the
        writer's calls are the rows written before the attempt ended (all of them while it
        runs; the review starts after ``finish_attempt``) and, with ``review``, the
        non-shadow review's are the live rows written after it ended."""
        when = (
            "a.ended_at IS NOT NULL AND l.created_at > a.ended_at AND l.bucket = 'live'"
            if review
            else "(a.ended_at IS NULL OR l.created_at <= a.ended_at)"
        )
        sql = (
            f"SELECT a.id AS id, {self._PLAN_COLS} FROM spend_ledger l"
            " JOIN attempts a ON a.id = l.attempt_id"
            f" WHERE l.plan = 1 AND a.id IN ({{marks}}) AND {when} GROUP BY a.id"
        )
        return self._plan_rows(sql, list(attempt_ids))

    def ticket_plan_spend(self, ticket_ids: Iterable[int]) -> dict[int, PlanSpend]:
        """Per ticket id, the flat-fee plan calls of its attempts and non-shadow reviews
        (``plan = 1`` live ledger rows; shadow reviews are experiments spend). Tickets with
        none are left out."""
        sql = (
            f"SELECT l.ticket_id AS id, {self._PLAN_COLS} FROM spend_ledger l"
            " WHERE l.plan = 1 AND l.bucket = 'live' AND l.ticket_id IN ({marks})"
            " GROUP BY l.ticket_id"
        )
        return self._plan_rows(sql, list(ticket_ids))

    # -- plan purchases (#205) --

    def record_plan_purchase(
        self,
        account: str,
        usd: float,
        *,
        purchased_at: datetime | None = None,
        note: str | None = None,
    ) -> PlanPurchase:
        """One-off money paid for the ``account``'s plan on top of its monthly fee
        (migration 021, #205: a limit reset). Not a ledger row: it is never in the
        spend caps, only in the plan's cost for the month of ``purchased_at``."""
        purchase_id = self._insert(
            "plan_purchases",
            {
                "account": account,
                "usd": float(usd),
                "purchased_at": purchased_at or self.now(),
                "note": note or None,
            },
        )
        row = self._one("SELECT * FROM plan_purchases WHERE id = ?", (purchase_id,))
        assert row is not None
        return _row_to(PlanPurchase, row)

    def plan_purchases(
        self,
        *,
        account: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[PlanPurchase]:
        """The purchases of ``account`` (every account without one) with
        ``since <= purchased_at < until`` (either may be open), oldest first."""
        clauses: list[str] = []
        params: list[Any] = []
        if account is not None:
            clauses.append("account = ?")
            params.append(account)
        for op, bound in ((">=", since), ("<", until)):
            if bound is not None:
                clauses.append(f"purchased_at {op} ?")
                params.append(_ts(bound))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.query(f"SELECT * FROM plan_purchases{where} ORDER BY id", params)
        return [_row_to(PlanPurchase, r) for r in rows]

    def delete_plan_purchase(self, purchase_id: int) -> None:
        """Remove a mistaken entry (#205). Raises ``NotFoundError`` without one."""
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM plan_purchases WHERE id = ?", (purchase_id,))
            if cur.rowcount != 1:
                raise NotFoundError(f"no plan purchase {purchase_id}")

    def approve_spend(self, ticket_id: int) -> SpendApproval:
        approval_id = self._insert(
            "spend_approvals", {"ticket_id": ticket_id, "approved_at": self.now()}
        )
        row = self._one("SELECT * FROM spend_approvals WHERE id = ?", (approval_id,))
        assert row is not None
        return _row_to(SpendApproval, row)

    def open_spend_approval(self, ticket_id: int) -> SpendApproval | None:
        """The oldest unconsumed approval for the ticket, if any."""
        row = self._one(
            "SELECT * FROM spend_approvals WHERE ticket_id = ? AND consumed_at IS NULL"
            " ORDER BY id LIMIT 1",
            (ticket_id,),
        )
        return _row_to(SpendApproval, row) if row else None

    def consume_spend_approval(
        self,
        approval_id: int,
        *,
        kind: str | None = None,
        attempt_id: int | None = None,
        limit_usd: float | None = None,
    ) -> bool:
        """Use an approval once. False if it was already consumed or does not exist.
        ``kind`` / ``attempt_id`` / ``limit_usd`` (migration 015, #82): how, by which
        attempt, and its room (set at its first use only; a carried approval keeps its
        room and its spend). Only an approval with a ``kind`` is carried."""
        sql = "UPDATE spend_approvals SET consumed_at = ?"
        params: list[Any] = [_ts(self.now())]
        if kind is not None:  # only then: a store migrated part-way (before 015) has no column
            sql += ", kind = ?, attempt_id = ?, limit_usd = COALESCE(limit_usd, ?)"
            params += [kind, attempt_id, limit_usd]
        with self.transaction() as conn:
            sql += " WHERE id = ? AND consumed_at IS NULL"
            cur = conn.execute(sql, [*params, approval_id])
            return cur.rowcount == 1

    def get_spend_approval(self, approval_id: int) -> SpendApproval:
        row = self._one("SELECT * FROM spend_approvals WHERE id = ?", (approval_id,))
        if row is None:
            raise NotFoundError(f"no spend approval {approval_id}")
        return _row_to(SpendApproval, row)

    def add_spend_approval_spend(self, approval_id: int, cost_usd: float) -> None:
        """#82: cloud spend under an approval, kept with it (a restart still knows it)."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE spend_approvals SET spent_usd = spent_usd + ? WHERE id = ?",
                (max(float(cost_usd), 0.0), approval_id),
            )

    def bind_spend_approval(self, approval_id: int, attempt_id: int) -> None:
        """#82: a thrifty approval's attempt made its first cloud call."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE spend_approvals SET attempt_id = ? WHERE id = ?", (attempt_id, approval_id)
            )

    def unsettled_spend_approvals(self, ticket_id: int | None = None) -> list[SpendApproval]:
        """#82: used approvals (with a ``kind``) not closed yet."""
        sql = (
            "SELECT * FROM spend_approvals WHERE consumed_at IS NOT NULL"
            " AND kind IS NOT NULL AND settled_at IS NULL"
        )
        params: list[Any] = []
        if ticket_id is not None:
            sql += " AND ticket_id = ?"
            params.append(ticket_id)
        return [_row_to(SpendApproval, r) for r in self.query(sql + " ORDER BY id", params)]

    def first_attempt_since(self, ticket_id: int, at: datetime) -> Attempt | None:
        """The ticket's first attempt started at or after ``at`` (lowest id)."""
        row = self._one(
            "SELECT * FROM attempts WHERE ticket_id = ? AND started_at >= ? ORDER BY id LIMIT 1",
            (ticket_id, _ts(at)),
        )
        return _row_to(Attempt, row) if row else None

    def settle_spend_approval(self, approval_id: int, *, attempt_id: int | None = None) -> bool:
        """#82: close a used approval (used up, or its attempt finished normally)."""
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE spend_approvals SET settled_at = ?, attempt_id = COALESCE(?, attempt_id)"
                " WHERE id = ? AND consumed_at IS NOT NULL AND settled_at IS NULL",
                (_ts(self.now()), attempt_id, approval_id),
            )
            return cur.rowcount == 1

    def close_spend_approval(self, approval_id: int) -> bool:
        """#82: close an approval whether or not it is in use (a carried one the user
        replaces with a fresh approval). False if it was already closed."""
        with self.transaction() as conn:
            now = _ts(self.now())
            cur = conn.execute(
                "UPDATE spend_approvals SET consumed_at = COALESCE(consumed_at, ?),"
                " settled_at = ? WHERE id = ? AND settled_at IS NULL",
                (now, now, approval_id),
            )
            return cur.rowcount == 1

    def reopen_spend_approval(self, approval_id: int) -> bool:
        """#82: its attempt was cut short with room left: open again for the ticket's
        next attempt, keeping its room and its spend. False if closed meanwhile."""
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE spend_approvals SET consumed_at = NULL, kind = NULL, attempt_id = NULL,"
                " reopened = reopened + 1"
                " WHERE id = ? AND consumed_at IS NOT NULL AND settled_at IS NULL",
                (approval_id,),
            )
            return cur.rowcount == 1

    def carried_spend_approvals(self) -> list[SpendApproval]:
        """#82: approvals of open tickets, not closed, with spend under them already."""
        marks = ", ".join("?" for _ in OPEN_COLUMNS)
        rows = self.query(
            "SELECT a.* FROM spend_approvals a JOIN tickets t ON t.id = a.ticket_id"
            f' WHERE a.settled_at IS NULL AND a.spent_usd > 0 AND t."column" IN ({marks})'
            " AND (a.consumed_at IS NULL OR a.kind IS NOT NULL)"
            " ORDER BY a.ticket_id, a.id",
            list(OPEN_COLUMNS),
        )
        return [_row_to(SpendApproval, r) for r in rows]
