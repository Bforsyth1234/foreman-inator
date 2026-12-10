"""``Store`` methods for attempts, kickbacks and reviews."""

from __future__ import annotations

from typing import Any

from foreman_inator.db.base import StoreBase
from foreman_inator.db.convert import _row_to
from foreman_inator.db.enums import (
    CiStatus,
    EndReason,
    FailureStep,
    KickbackBy,
    ModelKind,
    Outcome,
    RanApp,
    ReviewMode,
    Tag,
    Trigger,
    Verdict,
    WriterMode,
)
from foreman_inator.db.rows import (
    Attempt,
    Kickback,
    NotFoundError,
    Review,
)


class AttemptsMixin(StoreBase):
    """Attempts methods of ``Store`` (store.py)."""

    # -- attempts --

    _ATTEMPT_UPDATABLE = frozenset(
        {
            "variant_id",
            "worktree",
            "branch",
            "base_commit",
            "tests_passed",
            "build_passed",
            "diff_files",
            "diff_lines",
            "tokens_in",
            "tokens_out",
            "cost_usd",
            "seconds",
            "verify_output_path",
        }
    )

    def add_attempt(
        self,
        ticket_id: int,
        *,
        model: str,
        tier: int,
        trigger: Trigger,
        variant_id: str | None = None,
        worktree: str | None = None,
        branch: str | None = None,
        base_commit: str | None = None,
        writer_mode: WriterMode | None = None,
        review_mode: ReviewMode | None = None,
        kind: ModelKind = "cloud",
    ) -> Attempt:
        """A new attempt row. ``writer_mode`` / ``review_mode`` (#51) default to the
        ticket's repo profile at this moment (``normal`` when the repo has none), so every
        attempt records the modes it ran under. ``kind`` (#124) is the model's kind from
        its config entry (``ModelEndpoint.kind``), stored now because ``[[models]]`` may
        later drop the model; ``cloud`` when the caller gives none."""
        values: dict[str, Any] = {
            "ticket_id": ticket_id,
            "model": model,
            "tier": tier,
            "trigger": trigger,
            "variant_id": variant_id,
            "worktree": worktree,
            "branch": branch,
            "base_commit": base_commit,
            "started_at": self.now(),
        }
        with self.transaction():
            if self._has_column("attempts", "writer_mode"):  # a store migrated past 008
                if writer_mode is None or review_mode is None:
                    row = self._one(
                        "SELECT r.writer_mode, r.review_mode FROM tickets t"
                        " LEFT JOIN repo_settings r ON r.repo = t.repo WHERE t.id = ?",
                        (ticket_id,),
                    )
                    writer_mode = writer_mode or (row and row["writer_mode"]) or "normal"
                    review_mode = review_mode or (row and row["review_mode"]) or "normal"
                values["writer_mode"] = writer_mode
                values["review_mode"] = review_mode
            if self._has_column("attempts", "kind"):  # a store migrated past 018
                values["kind"] = kind
            attempt_id = self._insert("attempts", values)
        return self.get_attempt(attempt_id)

    def get_attempt(self, attempt_id: int) -> Attempt:
        row = self._one("SELECT * FROM attempts WHERE id = ?", (attempt_id,))
        if row is None:
            raise NotFoundError(f"no attempt {attempt_id}")
        return _row_to(Attempt, row)

    def list_attempts(self, ticket_id: int) -> list[Attempt]:
        rows = self.query("SELECT * FROM attempts WHERE ticket_id = ? ORDER BY id", (ticket_id,))
        return [_row_to(Attempt, r) for r in rows]

    def update_attempt(self, attempt_id: int, **values: Any) -> Attempt:
        """Set measured fields (see ``_ATTEMPT_UPDATABLE``)."""
        self._update("attempts", "id", attempt_id, values, self._ATTEMPT_UPDATABLE)
        return self.get_attempt(attempt_id)

    def add_attempt_usage(
        self,
        attempt_id: int,
        *,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        tokens_cached: int = 0,
    ) -> Attempt:
        """Add one model call's usage to the attempt's running totals (the proxy, #9).
        ``tokens_cached`` is the part of ``tokens_in`` read from the provider's prompt
        cache (clamped to it); a store not yet migrated to 019 drops it."""
        cached = min(max(0, int(tokens_cached)), max(0, int(tokens_in)))
        sets = "tokens_in = tokens_in + ?, tokens_out = tokens_out + ?, cost_usd = cost_usd + ?"
        args: list[Any] = [tokens_in, tokens_out, cost_usd]
        if cached and self._has_column("attempts", "tokens_cached"):
            sets += ", tokens_cached = tokens_cached + ?"
            args.append(cached)
        with self.transaction() as conn:
            cur = conn.execute(f"UPDATE attempts SET {sets} WHERE id = ?", (*args, attempt_id))
            if cur.rowcount == 0:
                raise NotFoundError(f"no attempt {attempt_id}")
        return self.get_attempt(attempt_id)

    def finish_attempt(
        self, attempt_id: int, outcome: Outcome | None = None, **values: Any
    ) -> Attempt:
        """Stamp ``ended_at`` (and ``seconds`` if not given), set fields and the outcome.

        ``outcome`` may stay None when the attempt passed checks and now waits on review.
        """
        with self.transaction():
            attempt = self.get_attempt(attempt_id)
            ended = self.now()
            values.setdefault("seconds", max(0.0, (ended - attempt.started_at).total_seconds()))
            self._update("attempts", "id", attempt_id, values, self._ATTEMPT_UPDATABLE)
            self._update(
                "attempts",
                "id",
                attempt_id,
                {"ended_at": ended, "outcome": outcome},
                frozenset({"ended_at", "outcome"}),
            )
        return self.get_attempt(attempt_id)

    def set_ci_result(
        self, attempt_id: int, status: CiStatus, *, failure_output_path: str | None = None
    ) -> Attempt:
        """Record how the CI step ended for an attempt (#41), in one transaction.

        ``ci_passed`` follows from ``status``: True for ``passed``, False for ``failed``,
        None otherwise (CI did not judge the change). ``failed`` also stores the attempt
        as ``failed_checks`` and points ``verify_output_path`` at ``failure_output_path``
        (the CI log tail the worker saved), so escalation counts it as failed checks and
        the retry prompt shows that log (``prompt.read_failure_output``)."""
        passed = {"passed": True, "failed": False}.get(status)
        values: dict[str, Any] = {"ci_status": status, "ci_passed": passed}
        if status == "failed":
            values["outcome"] = "failed_checks"
            if failure_output_path is not None:
                values["verify_output_path"] = failure_output_path
        self._update(
            "attempts",
            "id",
            attempt_id,
            values,
            frozenset({"ci_status", "ci_passed", "outcome", "verify_output_path"}),
        )
        return self.get_attempt(attempt_id)

    def set_attempt_end_reason(
        self, attempt_id: int, reason: EndReason | None, detail: str | None = None
    ) -> Attempt:
        """Record why an attempt ended (#58), e.g. ``("budget", "spent $1.52 of $1.50")``."""
        self._update(
            "attempts",
            "id",
            attempt_id,
            {"end_reason": reason, "end_detail": detail},
            frozenset({"end_reason", "end_detail"}),
        )
        return self.get_attempt(attempt_id)

    def set_attempt_outcome(self, attempt_id: int, outcome: Outcome) -> Attempt:
        self._update("attempts", "id", attempt_id, {"outcome": outcome}, frozenset({"outcome"}))
        return self.get_attempt(attempt_id)

    # -- kickbacks --

    def record_kickback(
        self,
        attempt_id: int,
        *,
        by: KickbackBy,
        tag: Tag | None = None,
        note: str | None = None,
        failure_step: FailureStep | None = None,
        failure_step_index: int | None = None,
    ) -> Kickback:
        kickback_id = self._insert(
            "kickbacks",
            {
                "attempt_id": attempt_id,
                "by": by,
                "tag": tag,
                "note": note,
                "failure_step": failure_step,
                "failure_step_index": failure_step_index,
                "created_at": self.now(),
            },
        )
        return self.get_kickback(kickback_id)

    def get_kickback(self, kickback_id: int) -> Kickback:
        row = self._one("SELECT * FROM kickbacks WHERE id = ?", (kickback_id,))
        if row is None:
            raise NotFoundError(f"no kickback {kickback_id}")
        return _row_to(Kickback, row)

    def set_failure_step(
        self, kickback_id: int, failure_step: FailureStep, step_index: int | None = None
    ) -> Kickback:
        self._update(
            "kickbacks",
            "id",
            kickback_id,
            {"failure_step": failure_step, "failure_step_index": step_index},
            frozenset({"failure_step", "failure_step_index"}),
        )
        return self.get_kickback(kickback_id)

    def list_kickbacks(
        self, *, attempt_id: int | None = None, ticket_id: int | None = None
    ) -> list[Kickback]:
        if attempt_id is not None:
            rows = self.query(
                "SELECT * FROM kickbacks WHERE attempt_id = ? ORDER BY id", (attempt_id,)
            )
        elif ticket_id is not None:
            rows = self.query(
                "SELECT k.* FROM kickbacks k JOIN attempts a ON a.id = k.attempt_id"
                " WHERE a.ticket_id = ? ORDER BY k.id",
                (ticket_id,),
            )
        else:
            rows = self.query("SELECT * FROM kickbacks ORDER BY id")
        return [_row_to(Kickback, r) for r in rows]

    # -- reviews --

    def record_review(
        self,
        attempt_id: int,
        *,
        reviewer_model: str,
        verdict: Verdict,
        variant_id: str | None = None,
        tests_passed: bool | None = None,
        changed_line_coverage: float | None = None,
        tests_nonvacuous: bool | None = None,
        ran_app: RanApp | None = None,
        tag: Tag | None = None,
        note: str | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        shadow: bool = False,
    ) -> Review:
        """Store an AI review. Only one non-shadow review per attempt (unique index)."""
        review_id = self._insert(
            "reviews",
            {
                "attempt_id": attempt_id,
                "reviewer_model": reviewer_model,
                "verdict": verdict,
                "variant_id": variant_id,
                "tests_passed": tests_passed,
                "changed_line_coverage": changed_line_coverage,
                "tests_nonvacuous": tests_nonvacuous,
                "ran_app": ran_app,
                "tag": tag,
                "note": note,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "cost_usd": cost_usd,
                "shadow": shadow,
                "created_at": self.now(),
            },
        )
        return self.get_review(review_id)

    def get_review(self, review_id: int) -> Review:
        row = self._one("SELECT * FROM reviews WHERE id = ?", (review_id,))
        if row is None:
            raise NotFoundError(f"no review {review_id}")
        return _row_to(Review, row)

    def list_reviews(
        self,
        *,
        attempt_id: int | None = None,
        ticket_id: int | None = None,
        shadow: bool | None = None,
    ) -> list[Review]:
        where, params = [], []
        if attempt_id is not None:
            where.append("r.attempt_id = ?")
            params.append(attempt_id)
        if ticket_id is not None:
            where.append("a.ticket_id = ?")
            params.append(ticket_id)
        if shadow is not None:
            where.append("r.shadow = ?")
            params.append(int(shadow))
        sql = "SELECT r.* FROM reviews r JOIN attempts a ON a.id = r.attempt_id"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return [_row_to(Review, r) for r in self.query(sql + " ORDER BY r.id", params)]
