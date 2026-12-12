"""The worker's queue and dispatch (todo #21): which job each ticket needs next.

``QueueSteps`` is mixed into ``Worker``. The queue is derived from the store on every
pass, never kept in memory, so a restarted worker picks up exactly where the dead one
stopped (``Worker`` docstring, "Crash safety"). The one piece of memory, the set of
reviews already finalized, is empty after a restart on purpose: every open ticket's
latest review is finalized once more, idempotently.

Per ticket (``job_for``), first match wins:

=================================================  ==========  =========================
State                                              Job         Lock gate (#19)
=================================================  ==========  =========================
latest review not finalized in this process        finalize    no
``todo`` with an unmet dependency (``depends``)    (none)      — (holds no locks)
flagged (handed over, spend pause, no verify...)   (none)      —
``todo`` waiting on ``needs-info`` (#44)           (none)      —
``todo``, no ``routed_tier`` or clarify not done   route       no
last attempt still running                         (none)      —
``in_progress`` with a rebase pending (#43)        rebase      no
``in_progress``, last attempt passed, no outcome   publish     open-PR cap, ``may_start``
``testing``, last attempt passed, no review row    review      no (waits at the CI gate)
``testing``, a re-check pending (#194)             recheck     no
``testing`` otherwise                              (none)      — (waits for you)
escalation gives a step (#16)                      attempt     ``may_start``, except a
                                                               hand-over
=================================================  ==========  =========================

Background work (wave 9): when a repo has no job running and none due, the shadow
reviews it owes the running challenger are queued on the shadow lane
(``worker_background``), which runs beside the job slots and never takes one.

A ticket whose lock gate fails *waits*: no attempt is counted and nothing is flagged; it
starts as soon as the holder releases. With ``file_locks = "optimistic"`` (#196) the gate
lets a ticket through when only other *tickets* hold files it wants (a chat's lock still
holds it), records the overlap on both tickets (``locks.record_overlap``) and logs it
once; see ``locks``'s "Optimistic mode". Per repo at most ``config.max_parallel_per_repo``
jobs run at once (one per ticket); mirror operations stay serialised per repo
(``SerialMirror``), whatever the cap.

Dependencies (``tickets.depends``): a ``todo`` ticket whose issue says ``Depends on #N``
waits, before routing, until each dependency is merged (``dependency_gate``). Like the
lock gate it is logged once per change, not every poll, takes no locks and counts
nothing; ``fman status`` shows ``WAITING: on issue #N (not merged yet)``. A dependency
that can never be met (closed as not planned, dropped, missing, a cycle) is flagged
``dependency: ...`` with one issue comment; the flag clears itself once the problem is
gone (an edited issue, a reopened dependency).

Open-PR cap (#77): a ticket with no PR yet publishes (opens its draft PR) only while
its repo has fewer than ``config.max_open_prs_per_repo`` open ``fman/`` PRs (0 = no
cap). Open PRs are counted from the store: open tickets with a ``pr_number`` (the poller
moves a merged or closed PR's ticket to done/dropped). An ab:pair (#16) is two tickets,
so each side's PR counts as one; side B waits at the cap like any other ticket. At the
cap the ticket *waits* like at the lock gate: the passed attempt is kept, nothing is
counted or flagged, and the ``publish`` job is due again once a PR merges or closes.
Attempts still run; a ticket that already has a PR (a kickback's retry) is never held.
"""

from __future__ import annotations

import logging
import threading
import zlib
from dataclasses import dataclass, field
from typing import Any, Literal

from foreman_inator.db.store import Store, Ticket
from foreman_inator.locks import flag_kind, holders_text, record_overlap
from foreman_inator.routing import escalation
from foreman_inator.runner.worktree import RepoMirror, parse_attempt_dir
from foreman_inator.tickets import depends

log = logging.getLogger("foreman_inator.worker")

JOIN_TIMEOUT = 90.0  # shutdown: how long to wait for running jobs to unwind
BACKOFF_START, BACKOFF_MAX = 30.0, 900.0  # a repo whose job raised waits, doubling

JobKind = Literal["route", "attempt", "publish", "review", "finalize", "rebase", "recheck"]
_ORDER = {"in_progress": 0, "testing": 1, "todo": 2}
_OPEN = tuple(_ORDER)
#: #77: ``Config.max_open_prs_per_repo``'s default, for configs (test fakes) without it.
DEFAULT_MAX_OPEN_PRS = 5


def optimistic_locks(config: Any) -> bool:
    """#196: is ``config`` (or a test's stand-in without the key) ``file_locks =
    "optimistic"``?"""
    return getattr(config, "file_locks", "strict") == "optimistic"


def open_fman_prs(store: Store, repo: str) -> int:
    """#77: open ``fman/`` PRs of ``repo``: open tickets that have a PR."""
    row = store.query(
        "SELECT COUNT(*) AS n FROM tickets WHERE repo = ? AND pr_number IS NOT NULL"
        f' AND "column" IN ({", ".join("?" for _ in _OPEN)})',
        (repo, *_OPEN),
    )[0]
    return int(row["n"])


def open_pr_cap_wait(store: Store, t: Ticket, cap: int) -> tuple[int, int] | None:
    """#77: ``(open, cap)`` when ``t`` would open a new PR and ``repo`` is at the cap,
    else None. ``cap`` 0 means no cap; a ticket that already has a PR never waits."""
    if cap <= 0 or t.pr_number is not None:
        return None
    n = open_fman_prs(store, t.repo)
    return (n, cap) if n >= cap else None


def open_pr_wait_text(store: Store, t: Ticket, cap: int) -> str | None:
    """#77: the `fman status` WAITING text for a passed attempt held at the cap."""
    if t.column != "in_progress" or t.flag_reason:
        return None
    attempts = store.list_attempts(t.id)
    last = attempts[-1] if attempts else None
    if last is None or last.ended_at is None or last.outcome is not None:
        return None
    if not last.tests_passed:
        return None
    wait = open_pr_cap_wait(store, t, cap)
    return None if wait is None else f"open-PR cap ({wait[0]}/{wait[1]})"


@dataclass(frozen=True)
class Job:
    repo: str
    ticket_id: int
    kind: JobKind


@dataclass
class _Running:
    job: Job
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


class SerialMirror(RepoMirror):
    """A ``RepoMirror`` whose mutating git operations hold one lock per repo (#19 note 4).

    Lock order: the serial lock first, then the mirror's own lock (``MirrorLock``). Every
    ``RepoMirror`` method that takes the mirror lock is overridden here to take the serial
    lock first; one that is not would take them in the other order when it calls another
    such method, and deadlock against a thread already holding the serial lock.

    Worktrees made through it keep a reference to it, so their ``remove()`` is
    serialised too, including the reviewer's scratch worktrees. Pushes and commits in a
    worktree are not: they touch only that worktree's own branch."""

    def __init__(self, *args: Any, serial: threading.RLock, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self._serial = serial

    def ensure(self, token: str | None = None) -> Any:
        with self._serial:
            return super().ensure(token)

    def fetch(self, token: str | None = None) -> None:
        with self._serial:
            super().fetch(token)

    def prune(self) -> None:
        with self._serial:
            super().prune()

    def create(self, *args: Any, **kw: Any) -> Any:
        with self._serial:
            return super().create(*args, **kw)

    def replay_onto_base(self, *args: Any, **kw: Any) -> Any:
        # Takes the mirror lock and then calls ``create``: without the serial lock first,
        # it deadlocks against another thread's ``ensure`` (serial lock, then mirror lock)
        # until the mirror lock times out. Seen live 2026-12-12: a rebase and an attempt
        # of two tickets of one repo, nothing ran for the 30-minute timeout.
        with self._serial:
            return super().replay_onto_base(*args, **kw)

    def create_chat(self, *args: Any, **kw: Any) -> Any:
        with self._serial:
            return super().create_chat(*args, **kw)

    def scratch(self, *args: Any, **kw: Any) -> Any:
        with self._serial:
            return super().scratch(*args, **kw)

    def cleanup_issue(self, issue: int, side: str | None = None) -> None:
        with self._serial:
            super().cleanup_issue(issue, side)

    def _remove_path(self, path: Any) -> None:
        with self._serial:
            super()._remove_path(path)

    def _delete_local_branch(self, branch: str) -> None:
        with self._serial:
            super()._delete_local_branch(branch)

    def remove_scratch(self) -> int:
        """Remove leftover scratch worktrees (a reviewer killed mid-review). Call only
        when no job of this repo runs."""
        n = 0
        for p in sorted(self.repo_dir.glob("scratch-*")):
            self._remove_path(p)
            n += 1
        return n


class QueueSteps:
    # Provided by Worker.
    store: Any
    config: Any
    worktrees: Any
    locks: Any
    repos: tuple[str, ...]
    parallel: int
    clock: Any
    clone_url: Any
    _stop: threading.Event
    _lock: threading.Lock
    _finalized: set[int]

    def _init_queue(self) -> None:
        self._running: dict[int, _Running] = {}  # ticket id -> its running job
        self._cooldown: dict[str, float] = {}  # repo -> monotonic time it may work again
        self._backoff: dict[str, float] = {}  # repo -> last error delay
        self._sweep: set[str] = set()
        self._repo_locks: dict[str, threading.RLock] = {}
        # ticket -> lock holders (logging): ticket ids, chat session ids negated
        self._waiting: dict[int, tuple[int, ...]] = {}
        self._pr_capped: set[int] = set()  # tickets waiting at the open-PR cap (logging)
        # ticket -> the dependency waits last logged (logging)
        self._dep_waiting: dict[int, tuple[str, ...]] = {}
        # #77: repo -> lock held across the open-PR gate and the PR's creation, so two
        # publishes at cap - 1 (max_parallel_per_repo > 1) cannot both open one.
        self._pr_open_locks: dict[str, threading.Lock] = {}

    # ------------------------------------------------------------------ mirrors

    def _mirror(self, repo: str) -> SerialMirror:
        with self._lock:
            serial = self._repo_locks.setdefault(repo, threading.RLock())
        return SerialMirror(
            self.worktrees.root,
            repo,
            self.clone_url(repo),
            identity=self.worktrees.identity,
            serial=serial,
        )

    # ------------------------------------------------------------------ the queue

    def next_job(self, repo: str, *, exclude: set[int] | None = None) -> Job | None:
        """The repo's next piece of work, derived from the store (crash safe)."""
        tickets = self.store.list_tickets(column=tuple(_ORDER), repo=repo)
        tickets.sort(key=lambda t: (_ORDER[t.column], t.id))
        for t in tickets:
            if exclude and t.id in exclude:
                continue
            kind = self.job_for(t)
            if kind is not None:
                return Job(repo, t.id, kind)
        return None

    def job_for(self, t: Ticket) -> JobKind | None:
        """What ``t`` needs next (the table in the module docstring), or None."""
        reviews = self.store.list_reviews(ticket_id=t.id, shadow=False)
        if reviews and reviews[-1].id not in self._finalized:
            return "finalize"
        if t.column == "todo":
            held = self.dependency_gate(t)
            if held is None:
                return None
            t = held
        if t.flag_reason:
            return None
        if t.column == "todo":
            if self.clarify_parked(t):  # type: ignore[attr-defined]
                return None
            if t.routed_tier is None or self.clarify_due(t):  # type: ignore[attr-defined]
                return "route"
        attempts = self.store.list_attempts(t.id)
        last = attempts[-1] if attempts else None
        if last is not None and last.ended_at is None:
            return None
        if t.column == "in_progress" and self.rebase_pending(t, attempts):  # type: ignore[attr-defined]
            return "rebase"
        if last is not None and last.outcome is None and last.tests_passed:
            if t.column == "in_progress":
                if not self.open_pr_gate(t):
                    return None
                return "publish" if self._lock_gate(t) else None
            if t.column == "testing" and not any(r.attempt_id == last.id for r in reviews):
                return "review"
            if t.column == "testing" and self.recheck_pending(t, attempts):  # type: ignore[attr-defined]
                return "recheck"
            return None
        if t.column == "testing":
            return None
        step = self.policy_for(t)  # type: ignore[attr-defined]
        if step is None:
            return None
        if isinstance(step, escalation.HandToUser) or self._lock_gate(t):
            return "attempt"
        return None

    def dependency_gate(self, t: Ticket) -> Ticket | None:
        """May ``t`` (in ``todo``) go on, as far as its declared dependencies go? None
        holds it. Flags a dependency that can never be met, and clears that flag once the
        problem is gone (``tickets.depends``). A ticket with another flag is left to the
        flag check."""
        kind = flag_kind(t.flag_reason)
        if not t.depends_on and kind != depends.FLAG_DEPENDENCY:
            return t
        if t.flag_reason and kind != depends.FLAG_DEPENDENCY:
            return t
        chk = depends.check(self.store, t)
        if chk.problem is not None:
            self._dep_waiting.pop(t.id, None)
            if t.flag_reason != chk.problem:
                self.flag_dependency(t, chk.problem)
            return None
        if kind == depends.FLAG_DEPENDENCY:
            t = self.store.clear_flag(t.id)
            log.info("ticket %d: the dependency problem is gone; flag cleared", t.id)
        if chk.waits:
            if self._dep_waiting.get(t.id) != chk.waits:
                self._dep_waiting[t.id] = chk.waits
                log.info("ticket %d: waiting %s", t.id, "; ".join(chk.waits))
            return None
        if self._dep_waiting.pop(t.id, None) is not None:
            log.info("ticket %d: dependencies merged; starting", t.id)
        return t

    def flag_dependency(self, t: Ticket, reason: str) -> None:
        """Hand ``t`` to the user for a dependency that can never be met: one issue
        comment per distinct reason, then the flag (stored last, as ``hand_over`` does)."""
        from foreman_inator.worker_actions import flag_comment

        key = f"dependency-{zlib.crc32(reason.encode())}"
        try:
            self.post_once(t, key, flag_comment(t, reason), name="issue_flagged")  # type: ignore[attr-defined]
        except Exception as exc:  # the flag still stops the ticket; the log says why
            log.warning("ticket %d: dependency comment not posted (%s)", t.id, exc)
        self.store.flag_ticket(t.id, reason)
        self.status_update(t, "handed_over", reason=reason)  # type: ignore[attr-defined]
        log.info("ticket %d: flagged (%s)", t.id, reason)

    def open_pr_gate(self, t: Ticket) -> bool:
        """May ``t`` open its PR now (#77)? False while its repo is at the open-PR cap."""
        cap = getattr(self.config, "max_open_prs_per_repo", DEFAULT_MAX_OPEN_PRS)
        wait = open_pr_cap_wait(self.store, t, cap)
        if wait is None:
            if t.id in self._pr_capped:
                self._pr_capped.discard(t.id)
                log.info("ticket %d: below the open-PR cap; publishing", t.id)
            return True
        if t.id not in self._pr_capped:
            self._pr_capped.add(t.id)
            log.info(
                "ticket %d: passed; waiting to open its PR: %s has %d/%d open PRs "
                "(max_open_prs_per_repo)",
                t.id,
                t.repo,
                *wait,
            )
        return False

    def pr_open_lock(self, repo: str) -> threading.Lock:
        """#77: the lock a publish holds from its last open-PR gate check until its new PR
        is saved on the ticket (see ``PublishSteps.publish_job_for``)."""
        with self._lock:
            return self._pr_open_locks.setdefault(repo, threading.Lock())

    def optimistic_locks(self) -> bool:
        """#196: ``file_locks = "optimistic"`` (read on every decision: a reload applies)."""
        return optimistic_locks(getattr(self, "config", None))

    def allow_overlap(self, t: Ticket, r: Any) -> bool:
        """#196: in optimistic mode, a lock result whose only holders are tickets lets
        ``t`` go on; the overlap is recorded on both tickets. False otherwise."""
        if not self.optimistic_locks() or r.closed or r.chats or not r.blockers:
            return False
        new = record_overlap(self.store, t, r.blockers)
        if new:
            log.info(
                "ticket %d: going on beside %s, which hold files it wants (file_locks = "
                "optimistic); whichever merges second is rebased or re-checked",
                t.id,
                holders_text(new),
            )
        return True

    def _lock_gate(self, t: Ticket) -> bool:
        """May ``t`` start (or publish) now? Locks its wanted files if so (#19)."""
        if optimistic_locks(getattr(self, "config", None)):
            r = self.locks.may_start(t, optimistic=True)
            go = r.ok or self.allow_overlap(t, r)
        else:
            r = self.locks.may_start(t)
            go = r.ok
        if go:
            if self._waiting.pop(t.id, None) is not None:
                log.info("ticket %d: file locks free; resuming", t.id)
            return True
        holders = (*r.blockers, *(-c for c in r.chats))  # chats negated: one cache key
        if self._waiting.get(t.id) != holders:
            self._waiting[t.id] = holders
            log.info(
                "ticket %d: waiting on files held by %s",
                t.id,
                holders_text(r.blockers, r.chats),
            )
        return False

    # ------------------------------------------------------------------ dispatch

    def _running_in(self, repo: str) -> list[_Running]:
        with self._lock:
            return [r for r in self._running.values() if r.job.repo == repo]

    def dispatch(self, *, inline: bool) -> None:
        if self.opencode_paused():  # type: ignore[attr-defined]  # not 2.5.x: no new jobs
            return
        for repo in self.repos:
            if self._stop.is_set():
                return
            if self.clock() < self._cooldown.get(repo, 0.0):
                continue
            self.resume_paused(repo)  # type: ignore[attr-defined]
            if repo in self._sweep and not self._running_in(repo):
                self._sweep.discard(repo)
                self._sweep_worktrees(repo)
            started: set[int] = set()
            while not self._stop.is_set():
                with self._lock:
                    busy = {tid for tid, r in self._running.items() if r.job.repo == repo}
                if len(busy) >= self.parallel or (inline and len(started) >= self.parallel):
                    break
                job = self.next_job(repo, exclude=busy | started)
                if job is None:
                    if not busy and not self._running_in(repo):
                        # Nothing live runs or is due: background work may go (#26).
                        self.queue_shadows(repo)  # type: ignore[attr-defined]
                    break
                started.add(job.ticket_id)
                run = _Running(job)
                with self._lock:
                    self._running[job.ticket_id] = run
                if inline:
                    self._run_job(run)
                else:
                    run.thread = threading.Thread(
                        target=self._run_job, args=(run,), name=f"fman-{job.kind}-{job.ticket_id}"
                    )
                    run.thread.start()

    def _run_job(self, run: _Running) -> None:
        job = run.job
        handler = {
            "route": self.route_job,  # type: ignore[attr-defined]
            "attempt": self.attempt_job,  # type: ignore[attr-defined]
            "publish": self.publish_job,  # type: ignore[attr-defined]
            "review": self.review_job,  # type: ignore[attr-defined]
            "finalize": self.finalize_job,  # type: ignore[attr-defined]
            "rebase": self.rebase_job,  # type: ignore[attr-defined]
            "recheck": self.recheck_job,  # type: ignore[attr-defined]
        }[job.kind]
        try:
            handler(job, run.cancel)
            self._backoff.pop(job.repo, None)
        except Exception as exc:
            delay = min(BACKOFF_MAX, max(BACKOFF_START, self._backoff.get(job.repo, 0.0) * 2))
            self._backoff[job.repo] = delay
            self._cooldown[job.repo] = self.clock() + delay
            log.warning(
                "ticket %d: %s job failed (%s: %s); %s waits %.0fs",
                job.ticket_id,
                job.kind,
                type(exc).__name__,
                exc,
                job.repo,
                delay,
            )
        finally:
            with self._lock:
                self._running.pop(job.ticket_id, None)

    def hold_repo(self, repo: str, seconds: float | None = None) -> None:
        """Start no job for ``repo`` for a while (default: one poll interval)."""
        wait = float(self.config.poll_interval_seconds if seconds is None else seconds)
        self._cooldown[repo] = self.clock() + wait

    def _sweep_worktrees(self, repo: str) -> None:
        """Remove worktrees of issues with no open ticket (after merge, drop or a crash),
        and scratch worktrees a killed review left behind.

        ab:pair (#16): a worktree belongs to one side (``parse_attempt_dir``): side B's
        ``issue-<n>-b-a<k>``, else side A / unpaired ``issue-<n>-a<k>``. Each side is
        removed only when that side has no open ticket, so a lost or dropped side's
        worktrees go while its sibling runs on, and a running side's never do."""
        mirror = self._mirror(repo)
        found: set[tuple[int, str | None]] = set()
        for p in mirror.repo_dir.glob("issue-*-a*"):
            parsed = parse_attempt_dir(p.name)
            if parsed is not None:
                found.add((parsed[0], parsed[1]))
        for n, side in sorted(found, key=lambda x: (x[0], x[1] or "")):
            open_sides = {
                "b" if t.pair_side == "b" else None
                for t in self.store.open_tickets_for_issue(repo, n)
            }
            if side not in open_sides:
                mirror.cleanup_issue(n, side)
                label = f"{repo}#{n}" + (" side B" if side == "b" else "")
                log.info("%s: worktrees removed", label)
        if mirror.mirror_path.exists() and mirror.remove_scratch():
            log.info("%s: leftover review worktrees removed", repo)


__all__ = [
    "BACKOFF_MAX",
    "BACKOFF_START",
    "JOIN_TIMEOUT",
    "Job",
    "QueueSteps",
    "SerialMirror",
    "open_fman_prs",
    "open_pr_cap_wait",
    "open_pr_wait_text",
    "optimistic_locks",
]
