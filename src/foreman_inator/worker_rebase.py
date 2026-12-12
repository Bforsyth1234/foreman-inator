"""Keeping a PR mergeable when its base branch moves (todo #43, wired in wave 6b).

``RebaseSteps`` is mixed into ``Worker``.

Flow
----
1. The poller (``Poller(conflicts=True)``) sees ``mergeable is False`` on the PR of a
   ticket in ``testing`` and emits ``BaseConflict`` once per PR head. Under the cap
   (``lifecycle.REBASE_CAP`` = 2 rebase attempts per ticket) it moves the ticket to
   ``in_progress`` with ``START_REBASE``; at the cap it flags the ticket (``rebase_cap``,
   the PR is not marked ready).
2. ``START_REBASE`` (inside the poll transaction, store only): the pending mark
   ``worker:rebase:<ticket>`` = the id of the attempt now on the PR, and any running job
   of the ticket (an AI review) is cancelled; a review that finishes anyway re-checks the
   column and stores nothing (``worker_review``).
3. The queue gives the ticket a ``rebase`` job while a rebase is pending: the mark names
   the ticket's latest attempt (no rebase attempt has started since), or the latest
   attempt is a rebase attempt that failed its checks or was cut short. A rebase attempt
   stopped at its per-attempt budget (#58, ``end_reason`` budget) is not retried: it stays
   visible to escalation (``lifecycle.rebase_uncounted``), which hands the ticket to the
   user with ``attempt_budget`` as for any attempt.
4. ``rebase_job``: under the cap, replay the PR head (``origin/<pr branch>``) onto the moved
   base (``RepoMirror.replay_onto_base``), store an attempt with trigger ``rebase`` on the
   model and tier that wrote the change, and run it like any attempt with the conflicted
   files in the writer prompt (``rebase`` section). Leftover ``<<<<<<<``/``>>>>>>>`` lines
   in those files count as failed checks. Passed → force-push onto the ticket's own
   ``fman/`` PR branch (7a) → ``testing`` → CI gate (#41) → AI review, as for any attempt.
   Failed → back to step 3 (another rebase attempt, or the ``rebase_cap`` flag). A replay
   git itself cannot do (not a conflict) flags ``rebase_failed``.

Counting (decision 3): a rebase is not a kickback and not escalation's business.
``Worker.history`` leaves out ``lifecycle.rebase_uncounted`` (failed or interrupted
rebase attempts, and the attempt each rebase replaced on the PR), so a passing rebase
attempt simply continues the writer's stint; ``metrics.queries`` hides failed rebase
attempts from the model metrics. The replaced attempt keeps its row as it was (outcome
NULL): it is still the change on the PR until a rebase attempt passes, so a merge in the
meantime accepts it.

Optimistic file locks (#196): with ``file_locks = "optimistic"``, a rebase attempt of a
ticket that was let run beside another one (``locks.overlapped_with``) once one of those
has merged runs on the strongest configured writer (``Config.strongest_writer``: the
first model of the highest tier; for a local-only repo, of the local models), not on the
model that wrote the change: resolving two changes together needs the stronger model.
The spend gate below, the per-attempt budget and ``REBASE_CAP`` apply to it as to any
rebase attempt, and its id is counted (``locks.note_overlap_rebase``). In ``"strict"``
the model is chosen as in step 4, whatever overlaps were recorded.

Crash safety: killed with a rebase pending but not started → the mark is durable, the job
is derived again. Killed during the rebase attempt → ``recover`` stores it ``superseded``;
it is still pending (step 3) and re-runs, and every rebase attempt counts toward the cap
whatever its outcome, so a crash loop is bounded too.

Re-check when the base moved without a conflict (#194)
------------------------------------------------------
1. The poller (``Poller(rechecks=True)``, config ``recheck_on_base_move``) sees a ticket
   in ``testing`` whose PR is ``mergeable`` but whose base branch head is not the base
   the PR attempt's checks ran on, and emits ``BaseMoved`` once per base head.
2. ``START_RECHECK`` (poll transaction, store only): the pending mark
   ``worker:recheck:<ticket>`` = ``<PR attempt id>:<base sha>``. A running job is not
   cancelled: the queue gives no job to a ticket that has one running, so the re-check
   waits for it (and for the AI review, which the queue puts first). The base moving
   again before the job runs only rewrites the mark: one re-check, on the latest base.
3. ``recheck_job``: fetch, replay the PR head onto ``origin/<base>`` as step 4 does (the
   worktree of the next attempt ordinal; no attempt row), run the full verify command in
   the sandbox, failures judged as for an attempt (``_judge_failures``). No model call.
   Passed → commit, force-push onto the ticket's own ``fman/`` PR branch, then in one
   transaction ``recheck_cursor`` = ``<attempt>:<base checked>`` (that base head is
   never re-checked) and the mark cleared. The ticket stays in ``testing``.
   Failed (or the replay now conflicts) → the output's path in
   ``worker:recheck-failed:<ticket>``, then ``RecheckFailed``: under ``REBASE_CAP`` →
   ``in_progress`` + ``START_REBASE`` (step 2 above) in the same transaction as the
   cursors, so the rebase attempt's writer prompt gets that output; at the cap → flagged
   ``rebase_cap``.
Counting: a re-check stores no attempt, so a clean one counts toward nothing (escalation,
``REBASE_CAP``, metrics); only the rebase attempt a failed one starts counts, as above.
Crash safety: the mark is a store cursor; killed mid re-check → the job is derived again
and runs from the start (the push is idempotent: a force-push of the same change).
"""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Any

from foreman_inator import tracing
from foreman_inator.config import ConfigError
from foreman_inator.db.store import Attempt, Ticket
from foreman_inator.locks import note_overlap_rebase, overlapped_with
from foreman_inator.pr.publisher import pr_head_branch
from foreman_inator.runner import verify as verify_mod
from foreman_inator.runner.worktree import WorktreeError
from foreman_inator.tickets import lifecycle
from foreman_inator.tickets.lifecycle import (
    FLAG_REBASE_CAP,
    AttemptStarted,
    RecheckFailed,
    recheck_cursor,
)
from foreman_inator.worker_actions import Ctx
from foreman_inator.worker_policy import FLAG_NO_VERIFY, published_attempt

if TYPE_CHECKING:
    from foreman_inator.worker_queue import Job

log = logging.getLogger("foreman_inator.worker")

FLAG_REBASE_FAILED = "rebase_failed"


def _rebase_key(ticket_id: int) -> str:
    return f"worker:rebase:{ticket_id}"


def recheck_key(ticket_id: int) -> str:
    """#194: the pending re-check mark, ``<PR attempt id>:<base sha>`` ("" = none)."""
    return f"worker:recheck:{ticket_id}"


def recheck_failed_key(ticket_id: int) -> str:
    """#194: ``<PR attempt id>:<base sha>:<output path>`` of the last failed re-check."""
    return f"worker:recheck-failed:{ticket_id}"


def recheck_failed(store: Any, t: Ticket, attempts: list[Attempt]) -> tuple[str, str] | None:
    """``(base sha, output path)`` of a failed re-check of the change now on the PR."""
    att = published_attempt(attempts)
    raw = store.get_cursor(t.repo, recheck_failed_key(t.id)) or ""
    parts = raw.split(":", 2)
    if att is None or len(parts) != 3 or parts[0] != str(att.id):
        return None
    return parts[1], parts[2]


def recheck_waiting(store: Any, t: Ticket, attempts: list[Attempt]) -> str | None:
    """The base sha of the re-check pending for the change on the PR, or None."""
    att = published_attempt(attempts)
    raw = store.get_cursor(t.repo, recheck_key(t.id)) or ""
    att_id, _, sha = raw.partition(":")
    if att is None or att_id != str(att.id) or t.column != "testing":
        return None
    return sha or "?"


class RebaseSteps:
    # Provided by Worker.
    store: Any
    config: Any
    _lock: Any
    _running: Any

    # ------------------------------------------------------------------ state

    def rebase_pending(self, t: Ticket, attempts: list[Attempt] | None = None) -> bool:
        """Does ``t`` need a (another) rebase attempt? See the module docstring, step 3."""
        attempts = self.store.list_attempts(t.id) if attempts is None else attempts
        if not attempts:
            return False
        last = attempts[-1]
        if last.trigger == "rebase":
            if getattr(last, "end_reason", None) == "budget":
                return False  # #58: stopped at its budget; escalation hands it over
            return last.ended_at is not None and last.outcome in ("failed_checks", "superseded")
        return self.store.get_cursor(t.repo, _rebase_key(t.id)) == str(last.id)

    def recheck_pending(self, t: Ticket, attempts: list[Attempt] | None = None) -> bool:
        """#194: is a re-check of the PR's change on the moved base due?"""
        attempts = self.store.list_attempts(t.id) if attempts is None else attempts
        return recheck_waiting(self.store, t, attempts) is not None

    def _a_start_recheck(self, ctx: Ctx) -> None:
        """``START_RECHECK`` (poll transaction, store only): mark the re-check pending."""
        assert ctx.ticket is not None
        t, ev = ctx.ticket, ctx.event
        self.store.set_cursor(t.repo, f"{ev.attempt_id}:{ev.base_sha}", recheck_key(t.id))
        log.info(
            "ticket %d: %s moved to %s; PR #%s's checks re-run on it queued",
            t.id,
            t.base_branch,
            ev.base_sha[:12],
            t.pr_number,
        )

    def _a_start_rebase(self, ctx: Ctx) -> None:
        """``START_REBASE`` (poll transaction, store only): mark the rebase pending."""
        assert ctx.ticket is not None
        t = ctx.ticket
        attempts = self.store.list_attempts(t.id)
        if not attempts:
            return
        self.store.set_cursor(t.repo, str(attempts[-1].id), _rebase_key(t.id))
        with self._lock:
            run = self._running.get(t.id)
            if run is not None:
                run.cancel.set()  # its AI review would judge the conflicting change
        why = "fails its checks on" if isinstance(ctx.event, RecheckFailed) else "conflicts with"
        log.info(
            "ticket %d: PR #%s %s %s; rebase attempt %d of %d queued",
            t.id,
            t.pr_number,
            why,
            t.base_branch,
            lifecycle.count_rebase_attempts(attempts) + 1,
            lifecycle.REBASE_CAP,
        )

    # ------------------------------------------------------------------ the job

    def rebase_job(self, job: Job, cancel: threading.Event) -> None:
        t = self.store.get_ticket(job.ticket_id)
        if t.column != "in_progress" or t.flag_reason:
            return
        attempts = self.store.list_attempts(t.id)
        if not self.rebase_pending(t, attempts):
            return
        if not lifecycle.rebase_allowed(attempts):
            done = lifecycle.count_rebase_attempts(attempts)
            self._event(  # type: ignore[attr-defined]
                t.id,
                lifecycle.HandedToUser(
                    t.id,
                    f"{FLAG_REBASE_CAP}: PR #{t.pr_number} still conflicts with its base "
                    f"branch after {done} rebase attempts",
                ),
            )
            return
        src = published_attempt(attempts)
        if src is None:  # pragma: no cover - a PR always has a passing attempt
            log.warning("ticket %d: rebase with no published attempt", t.id)
            return
        endpoint, merged = self._rebase_endpoint(t, src)
        if endpoint.metered:
            refusal = self.spend.blocked(t.id)  # type: ignore[attr-defined]
        else:  # #85: a flat-fee plan at its quota waits for the reset
            refusal = self.spend.plan_gate(endpoint, t.id)  # type: ignore[attr-defined]
        if refusal is not None:
            self.pause_for_spend(t, refusal)  # type: ignore[attr-defined]
            return
        from foreman_inator.worker_attempt import _remove_old_worktrees, _write_excludes

        mirror = self._mirror(t.repo)  # type: ignore[attr-defined]
        token = self._token(t.repo)  # type: ignore[attr-defined]
        mirror.ensure(token)
        _write_excludes(mirror)
        ordinal = len(attempts) + 1
        try:
            rp = mirror.replay_onto_base(
                t.base_branch,
                t.issue_number,
                ordinal,
                previous=f"refs/remotes/origin/{pr_head_branch(t)}",
                token=token,
                fetch=False,
                side=t.pair_side,  # #16: side B replays onto its own -b names
            )
        except WorktreeError as exc:
            self._event(  # type: ignore[attr-defined]
                t.id, lifecycle.HandedToUser(t.id, f"{FLAG_REBASE_FAILED}: {exc}")
            )
            return
        wt = rp.worktree
        _remove_old_worktrees(mirror, t, ordinal)
        settings = self.store.get_repo_settings(t.repo)
        cmd = verify_mod.detect(wt.path, override=settings.verify_command if settings else None)
        if cmd is None:
            wt.remove()
            self._event(  # type: ignore[attr-defined]
                t.id, lifecycle.HandedToUser(t.id, f"{FLAG_NO_VERIFY}: no verify command found")
            )
            return
        if self._sandbox_refused(t, wt):  # type: ignore[attr-defined]
            return
        with self.store.transaction():
            if self._commit(t.id, AttemptStarted(t.id, trigger="rebase")) is None:  # type: ignore[attr-defined]
                wt.remove()
                return
            att = self.store.add_attempt(
                t.id,
                model=endpoint.name,
                tier=endpoint.tier,
                trigger="rebase",
                worktree=str(wt.path),
                branch=wt.branch,
                base_commit=wt.base_sha,
                kind=endpoint.kind,
            )
            if merged:
                note_overlap_rebase(self.store, t, att.id)
        log.info(
            "ticket %d: rebase attempt %d started (%s, tier %d): %d conflicted file(s)%s",
            t.id,
            att.id,
            endpoint.name,
            endpoint.tier,
            len(rp.conflicted),
            f"; after an allowed overlap with #{merged}, on the strongest writer" if merged else "",
        )
        failed = recheck_failed(self.store, t, attempts)  # #194: the re-check's output
        self._run_and_finish(  # type: ignore[attr-defined]
            self.store.get_ticket(t.id),
            att,
            wt,
            endpoint,
            cmd,
            cancel,
            conflicted=rp.conflicted,
            base_check=_read_tail(failed[1]) if failed else None,
        )

    def _rebase_endpoint(self, t: Ticket, src: Attempt) -> tuple[Any, int | None]:
        """The rebase attempt's model, and the merged overlapping ticket that made it the
        strongest writer (#196, optimistic mode only), or None."""
        try:
            endpoint = self.config.model(src.model)
        except ConfigError:
            endpoint = self.config.models_for_tier(src.tier)[0]
        if getattr(self.config, "file_locks", "strict") != "optimistic":
            return endpoint, None
        done = [
            o for o in overlapped_with(self.store, t) if self.store.get_ticket(o).column == "done"
        ]
        merged = done[0] if done else None
        if merged is None:
            return endpoint, None
        local_only = not self.store.repo_allows_cloud(t.repo)
        top = self.config.strongest_writer(local_only=local_only)
        return (endpoint, None) if top is None else (top, merged)

    # ------------------------------------------------------------------ the re-check (#194)

    def recheck_job(self, job: Job, cancel: threading.Event) -> None:
        t = self.store.get_ticket(job.ticket_id)
        if t.column != "testing" or t.flag_reason:
            return
        attempts = self.store.list_attempts(t.id)
        if not self.recheck_pending(t, attempts):
            return
        att = published_attempt(attempts)
        assert att is not None  # recheck_pending needs one
        from foreman_inator.worker_attempt import _write_excludes

        mirror = self._mirror(t.repo)  # type: ignore[attr-defined]
        token = self._token(t.repo)  # type: ignore[attr-defined]
        mirror.ensure(token)
        _write_excludes(mirror)
        try:
            rp = mirror.replay_onto_base(
                t.base_branch,
                t.issue_number,
                len(attempts) + 1,  # the next attempt's worktree; no attempt row is stored
                previous=f"refs/remotes/origin/{pr_head_branch(t)}",
                token=token,
                fetch=False,
                side=t.pair_side,
            )
        except WorktreeError as exc:
            self._event(  # type: ignore[attr-defined]
                t.id, lifecycle.HandedToUser(t.id, f"{FLAG_REBASE_FAILED}: {exc}")
            )
            return
        wt = rp.worktree
        try:
            self._recheck_in(t, att, rp, cancel)
        finally:
            wt.remove()

    def _recheck_in(self, t: Ticket, att: Attempt, rp: Any, cancel: threading.Event) -> None:
        wt = rp.worktree
        base = wt.base_sha
        done = f"{att.id}:{base}"
        if base == att.base_commit:  # the base came back to where the checks ran
            self._recheck_done(t, done)
            return
        out = self.traces_dir / str(t.id) / f"recheck-a{att.id}-{base[:12]}-verify.log"  # type: ignore[attr-defined]
        if rp.conflicted:  # it conflicts after all (GitHub had not caught up)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(
                f"The change no longer replays cleanly onto {t.base_branch}: git conflicts "
                "in " + ", ".join(rp.conflicted) + ".\n"
            )
            self._recheck_failed(t, att, done, out)
            return
        settings = self.store.get_repo_settings(t.repo)
        cmd = verify_mod.detect(wt.path, override=settings.verify_command if settings else None)
        if cmd is None:
            self._event(  # type: ignore[attr-defined]
                t.id, lifecycle.HandedToUser(t.id, f"{FLAG_NO_VERIFY}: no verify command found")
            )
            return
        if self._sandbox_refused(t, wt):  # type: ignore[attr-defined]
            return
        log.info(
            "ticket %d: re-checking PR #%s on %s at %s (no model call)",
            t.id,
            t.pr_number,
            t.base_branch,
            base[:12],
        )
        vr = self._launch_verify(  # type: ignore[attr-defined]
            cmd, wt.path, ticket=t, attempt_id=att.id,
            timeout=self.verify_timeout,  # type: ignore[attr-defined]
            output_path=out, cancel=cancel,
        )  # fmt: skip
        if not vr.passed and not cancel.is_set():
            vr = self._judge_failures(t, att, wt, cmd, vr, cancel)  # type: ignore[attr-defined]
        if cancel.is_set():
            log.info("ticket %d: re-check cancelled; it runs again if still due", t.id)
            return
        if not vr.passed:
            self._recheck_failed(t, att, done, out)
            return
        now = self.store.get_ticket(t.id)
        if now.column != "testing" or not self.recheck_pending(now):
            log.info("ticket %d: moved on during the re-check; not pushing", t.id)
            return
        head = wt.commit_all(
            f"foreman-inator: issue #{t.issue_number}, attempt {att.id} on {t.base_branch} "
            f"{base[:12]}\n\nThe change replayed onto the moved base branch; its checks "
            f"passed there (no model call). Refs #{t.issue_number}."
        )
        if head is not None:
            with (
                self._trace(t),  # type: ignore[attr-defined]
                tracing.github_span("branch_pushed", attempt_id=att.id),
            ):
                wt.push(self._token(t.repo), remote_branch=pr_head_branch(t), force=True)  # type: ignore[attr-defined]
        self._recheck_done(t, done)
        log.info(
            "ticket %d: PR #%s passed its checks on %s at %s; branch updated",
            t.id,
            t.pr_number,
            t.base_branch,
            base[:12],
        )

    def _recheck_done(self, t: Ticket, done: str) -> None:
        with self.store.transaction():
            self.store.set_cursor(t.repo, done, recheck_cursor(t.id))
            self.store.set_cursor(t.repo, "", recheck_key(t.id))

    def _recheck_failed(self, t: Ticket, att: Attempt, done: str, out: Any) -> None:
        """The re-check failed: a rebase attempt with the output, or the cap's flag."""
        attempts = self.store.list_attempts(t.id)
        ev = RecheckFailed(t.id, t.pr_number, lifecycle.count_rebase_attempts(attempts))
        log.info("ticket %d: PR #%s failed its checks on the moved base", t.id, t.pr_number)
        self.store.set_cursor(t.repo, f"{done}:{out}", recheck_failed_key(t.id))
        if not lifecycle.rebase_allowed(attempts):
            self._event(t.id, ev)  # type: ignore[attr-defined]  # flags (GitHub writes)
            self._recheck_done(t, done)
            return
        with self.store.transaction():
            self._recheck_done(t, done)
            self._event(t.id, ev)  # type: ignore[attr-defined]  # store only: START_REBASE


def _read_tail(path: str, budget: int = 16_000) -> str | None:
    """The end of a saved check output (the prompt builder clips it further)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - budget))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None


__all__ = [
    "FLAG_REBASE_FAILED",
    "RebaseSteps",
    "recheck_failed",
    "recheck_failed_key",
    "recheck_key",
    "recheck_waiting",
]
