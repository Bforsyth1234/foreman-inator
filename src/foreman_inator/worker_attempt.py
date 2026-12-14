"""One attempt (todo #21; v1 was #14; sandbox #40 and rebase hooks #43 in wave 6b).

``AttemptSteps`` is mixed into ``Worker`` and uses its collaborators and transition
helpers. No store transaction is held across slow work. Routing lives in
``worker_route``, publishing in ``worker_publish``, rebase attempts in ``worker_rebase``.

Attempt (``attempt_job``), in order:

1. escalation decides from the stored rows (``Worker.policy_for``): a step, a hand-over,
   or nothing;
2. the writer is ``step.model`` (``config.model``), so tier 3's GLM → Claude step runs
   Claude; a running writer traffic split (#34, ``experiments.split.pick``) may give a
   ticket's first attempt to the challenger's model and prompt (never a retry,
   escalation, explore or ``tier:N`` ticket; the attempt's ``variant_id`` is then the
   challenger's), and sends a retry after one back to the champion's model. Before the
   split, an ab:pair side B's FIRST attempt runs its pinned opponent
   (``experiments.pair.pick``, #16; ``local_only`` when the repo may not use cloud
   models): its model and prompt, and no split (paired tickets never split). Every later
   side-B attempt escalates, retries, budgets, reviews and follows its profile on its
   own history like any ticket. A cloud writer at the spend cap pauses the ticket before
   anything runs;
3. under the repo's mirror lock: fetch, and the attempt's worktree on
   ``fman/issue-<n>/a<k>`` (pair side B: ``fman/issue-<n>-b/a<k>``, ``side=``), starting
   from the previous attempt's work of the same side when there is one;
4. find the verify command (the repo's saved override first); none → hand over once;
5. the sandbox (#40) must be able to run (``sandbox = "on"`` and no backend → the ticket
   is flagged ``sandbox_unavailable``, no attempt row, nothing retried);
6. ``AttemptStarted`` + the attempt row in one transaction, then the writer prompt from
   the writer champion's prompt file (#24, ``writer_template``) and the attempt's
   registered variant id;
7. inside ``attempt_span`` and a ``Recorder``: ``prepare_worktree`` (the seam for #45's
   dependency install; a no-op here), ``_launch_writer`` (OpenCode, sandboxed), the
   worker's own commit, the diff, ``_launch_verify`` (sandboxed) inside ``verify_span``;
   a rebase attempt whose conflicted files still hold markers fails its checks without
   running verify. The writer is ended as soon as one of its calls is refused at the
   per-attempt budget (the driver's ``budget_stop``, status ``budget_stopped``; OpenCode
   would only keep retrying the call), as it is at the writer timeout; neither is a
   cancel. A writer that did not finish fails its checks without them, unless
   it was stopped by the per-attempt budget or the writer timeout and left a change:
   that change gets the same checks (``end_reason`` says which stop; a failure's saved
   output starts with the "did not finish" reason), and if they pass it goes on as any
   passing attempt, its PR body saying the change may be incomplete;
8. a writer call refused at the attempt's own budget (#58, ``Spend.budget_stop``) on an
   attempt that failed (its change, if it left one, failed the checks) → the attempt
   records ``end_reason = 'budget'`` and goes on as failed checks, so escalation hands
   the ticket over; a spend-cap refusal during the run → the attempt is set aside
   (uncounted) and the ticket pauses; otherwise the attempt's diff widens its file
   locks (#19), and if another ticket holds one of those files the attempt waits
   before publishing;
9. ``ChecksFailed`` → escalation on the next pass (a rebase attempt: another rebase or
   the flag), or publish → CI gate → AI review.

Could not run (#53, ``worker_setup``): a worktree that cannot be created, a
``SetupFailed`` from ``prepare_worktree``, or a writer run that never reached the model
(``worker_setup.could_not_run``; one immediate re-run first) is not failed checks: the
attempt is set aside (uncounted, like a spend pause) and the ticket is flagged once
``setup_failed: <what>: <detail>``. No escalation, no retry, no cloud call.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fde_kit.prompts import PromptRef

from foreman_inator import keep_awake, prompts, tracing
from foreman_inator.config import ConfigError, ModelEndpoint
from foreman_inator.db.store import Attempt, Ticket
from foreman_inator.experiments import pair as pair_mod
from foreman_inator.experiments import split as split_mod
from foreman_inator.experiments import variants
from foreman_inator.locks import holders_text
from foreman_inator.pr.publisher import pr_head_branch
from foreman_inator.resources import memory
from foreman_inator.routing import escalation as esc
from foreman_inator.routing import profile as prof
from foreman_inator.runner import blame, sandbox
from foreman_inator.runner import verify as verify_mod
from foreman_inator.runner.worktree import RepoMirror, Worktree, WorktreeError
from foreman_inator.tickets import conventions as conventions_mod
from foreman_inator.tickets import images as images_mod
from foreman_inator.tickets import lifecycle
from foreman_inator.tickets.lifecycle import AttemptStarted, ChecksFailed, clarify_qa_cursor
from foreman_inator.tickets.prompt import (
    WRITER_PROMPT_NAME,
    EarlierChange,
    build_writer_prompt,
    fetch_issue_comments,
    load_history,
)
from foreman_inator.worker_policy import (
    FLAG_NO_VERIFY,
    published_attempt,
    start_from,
)
from foreman_inator.worker_sandbox import FLAG_SANDBOX
from foreman_inator.worker_setup import (
    RETRIED_ONCE,
    WORKTREE,
    WRITER_SETUP_TRIES,
    SetupFailed,
    setup_failure,
)

if TYPE_CHECKING:
    from foreman_inator.worker_queue import Job

log = logging.getLogger("foreman_inator.worker")

#: Never committed by the worker, whatever the repo's .gitignore says (written to the
#: mirror's info/exclude, shared by every worktree).
EXCLUDES = (
    "__pycache__/",
    "*.pyc",
    ".pytest_cache/",
    ".ruff_cache/",
    ".mypy_cache/",
    ".coverage",
    "node_modules/",
    ".DS_Store",
    ".fman-verify.log",
)


def instruction_file_refusal(owned_files: Any, sandbox_mode: str) -> SetupFailed | None:
    """OpenCode 2.5: the writer's sandbox refuses nested ``AGENTS.md`` / ``CLAUDE.md``
    (``runner.sandbox``), so an issue that must change one cannot be done by the writer.
    The attempt is not run and the ticket is flagged with this, rather than failing
    silently. None when nothing is in the way (or the sandbox is off)."""
    if sandbox_mode == "off":
        return None
    blocked = sandbox.nested_instruction_files(owned_files or ())
    if not blocked:
        return None
    return SetupFailed(
        "instruction_file",
        "the writer cannot read or edit nested instruction files under the sandbox: "
        f"{', '.join(blocked)}; change them yourself",
    )


class _Cancelled(Exception):
    pass


class _Stalled(_Cancelled):
    """The writer's session ended on a model reply that stalled (no output at all,
    ``ModelProxy.last_call_stalled``; or OpenCode 2.5 timing out waiting for it,
    ``AttemptResult.provider_stalled``). The attempt is set aside (``superseded``) like one
    cut short by a crash: the policy re-runs it on the same model, at most
    ``MAX_INTERRUPTED`` times per ticket, and it never counts against the model or moves
    the ticket up the ladder."""


class _SetAside(_Stalled):
    """An attempt OpenCode ended for a reason that is not the model failing the task
    (OpenCode 2.5: a context summary that missed its template, or a call to a tool the
    worker does not allow). Set aside like a stalled reply; ``why`` goes in the log."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


class AttemptSteps:
    # Provided by Worker.
    store: Any
    config: Any
    driver: Any
    proxy: Any
    publisher: Any
    api: Any
    spend: Any
    locks: Any
    recordings_dir: Path
    traces_dir: Path
    attempt_timeout: float | None
    verify_timeout: float
    #: #59: ``ollama host -> span attributes``; an instance attribute replaces it in tests.
    resource_snapshot = staticmethod(memory.snapshot)
    #: #78: the httpx transport image fetches use (None: the network); tests replace it.
    image_transport: Any = None

    # ------------------------------------------------------------------ seams
    # ``before_route`` (#44) lives in ``worker_clarify``; the sandbox policy in
    # ``worker_sandbox``.

    def prepare_worktree(self, ticket: Ticket, attempt: Attempt, worktree: Worktree) -> None:
        """Seam for #45 (dependency install): called once per attempt (and per rebase
        attempt), after the attempt's worktree exists and its row is stored, before the
        writer is launched. A no-op here; a mixin earlier in ``Worker``'s bases overrides
        it. Raise ``worker_setup.SetupFailed(reason, detail)`` when the worktree cannot
        be made ready: the attempt is set aside (not counted against its model) and the
        ticket is flagged ``setup_failed: <reason>: <detail>`` once, with no escalation
        and no re-run. Any other exception is a crash of the job, as before."""
        return None

    def _launch_writer(self, *, ticket: Ticket, **kw: Any) -> Any:
        """Process launch point 1 of 3 (#40): the OpenCode session, under the attempt's
        sandbox (network: the proxy port only). ``SandboxUnavailable`` propagates."""
        wt = kw["worktree"]
        policy = self._sandbox_policy(  # type: ignore[attr-defined]
            ticket, getattr(wt, "path", wt), f"a{kw['attempt_id']}-writer", writer=True
        )
        try:
            sandbox.ensure_available(policy)
            if kw.get("timeout") is None:  # attempt_timeout is None unless a test sets it
                kw["timeout"] = float(self.config.writer_timeout_seconds)  # type: ignore[attr-defined]
            return self.driver.run(**kw, sandbox=policy)
        finally:
            self._drop_scratch(policy)  # type: ignore[attr-defined]
            # #34: the writer run is over; its queue-wait total is no longer read.
            forget = getattr(getattr(self, "proxy", None), "forget_queue_wait", None)
            if forget is not None:
                forget(kw["attempt_id"])

    def _launch_verify(
        self, cmd: verify_mod.VerifyCommand, cwd: Path, *, ticket: Ticket, attempt_id: int,
        **kw: Any,
    ) -> Any:  # fmt: skip
        """Process launch point 2 of 3 (#40): the repo's verify command, under the
        attempt's sandbox (network as the repo's ``sandbox_network`` says)."""
        policy = self._sandbox_policy(ticket, cwd, f"a{attempt_id}-verify", writer=False)  # type: ignore[attr-defined]
        try:
            return verify_mod.run(cmd, cwd, sandbox=policy, **kw)
        finally:
            self._drop_scratch(policy)  # type: ignore[attr-defined]

    def _judge_failures(
        self,
        ticket: Ticket,
        att: Attempt,
        wt: Worktree,
        cmd: verify_mod.VerifyCommand,
        vr: verify_mod.VerifyResult,
        cancel: threading.Event,
    ) -> verify_mod.VerifyResult:
        """A failed Verify, judged by ``runner.blame``: the failing tests run at the base
        commit in a scratch worktree (already broken there?), then the full checks run
        once more in the attempt's worktree without those; only if that run exits 0 is
        the failure set aside. Both runs go through ``_launch_verify`` (the attempt's
        sandbox) with the Verify timeout. The verdict is appended to the saved output;
        when cleared the result passes, with ``set_aside`` naming the failures and why.
        Anything going wrong here leaves the original failure standing."""
        out = vr.output_path

        def run(c: verify_mod.VerifyCommand, cwd: Path, label: str) -> verify_mod.VerifyResult:
            return self._launch_verify(
                c, cwd, ticket=ticket, attempt_id=att.id, timeout=self.verify_timeout,
                output_path=out.with_name(f"{out.stem}-{label}.log"), cancel=cancel,
            )  # fmt: skip

        @contextlib.contextmanager
        def base_tree() -> Iterator[Path]:
            scratch = wt.mirror.scratch(wt.base_sha, f"verify-a{att.id}")
            try:
                yield scratch.path
            finally:
                try:
                    scratch.remove()
                except WorktreeError as exc:
                    log.warning("attempt %d: could not remove the base worktree: %s", att.id, exc)

        try:
            verdict = blame.judge(
                vr, cmd, worktree=wt.path, base_sha=wt.base_sha, repo=ticket.repo, run=run,
                base_tree=base_tree, cancelled=cancel.is_set, changed_files=wt.changed_files(),
            )  # fmt: skip
        except Exception:  # never worse than before: the failure stands
            log.exception("ticket %d: attempt %d: comparing the failures failed", ticket.id, att.id)
            return vr
        if verdict is None:
            return vr
        _write(out, f"{_read(out)}\n\n{verdict.report()}")
        log.info(
            "ticket %d: attempt %d: failures judged (%s): %d charged, %d not the change's",
            ticket.id, att.id, "cleared" if verdict.cleared else "they stand",
            len(verdict.charged), len(verdict.set_aside),
        )  # fmt: skip
        if verdict.cleared:
            return replace(vr, passed=True, set_aside=verdict.set_aside)
        return vr

    # ------------------------------------------------------------------ attempt

    def _writer_endpoint(self, step: esc.Retry) -> ModelEndpoint:
        """The step's model (#16 picks the rung, e.g. tier 3's Claude after GLM)."""
        name = getattr(step, "model", None)
        if name:
            try:
                return self.config.model(name)
            except ConfigError:
                log.warning("model %r is no longer configured; using tier %d", name, step.tier)
        return self.config.models_for_tier(step.tier)[0]

    def attempt_job(self, job: Job, cancel: threading.Event) -> None:
        """One ticket's next step, with the Mac kept awake for it (``keep_awake``)."""
        with keep_awake.SHARED.hold(bool(getattr(self.config, "keep_awake", True))):
            self._attempt_job(job, cancel)

    def _attempt_job(self, job: Job, cancel: threading.Event) -> None:
        ticket = self.store.get_ticket(job.ticket_id)
        if ticket.column not in ("todo", "in_progress") or ticket.flag_reason:
            return
        step = self.policy_for(ticket)  # type: ignore[attr-defined]
        if step is None:
            return
        if isinstance(step, esc.HandToUser):
            counted = self.history(ticket).attempts  # type: ignore[attr-defined]
            self._event(  # type: ignore[attr-defined]
                ticket.id,
                lifecycle.HandedToUser(ticket.id, step.reason),
                mark_ready=bool(step.mark_ready and ticket.pr_number is not None),
                attempt=published_attempt(counted),
            )
            return
        endpoint = self._writer_endpoint(step)
        # #16: a pair side B's first attempt runs its opponent (checked before the split);
        # #34: else a running traffic split may give this first attempt to the challenger
        # (its model and prompt), or send a retry after one back to the champion.
        split_pick = self._split_pick(ticket, step, endpoint)
        template = None
        if split_pick is not None:
            endpoint, template = split_pick.endpoint, split_pick.template
        if endpoint.metered:  # a flat-fee plan model (plan_usd_month) is never capped
            # #51: a thrifty repo's cloud writer attempt also waits for an approval.
            refusal = self.spend.writer_gate(
                ticket.id,
                approval_required=prof.limits_for(self.repo_profile(ticket)).cloud_approval,  # type: ignore[attr-defined]
            )
            if refusal is not None:
                self.pause_for_spend(ticket, refusal)  # type: ignore[attr-defined]
                return
        elif (refusal := self.spend.plan_gate(endpoint, ticket.id)) is not None:
            # #85: the plan's quota is used up (z.ai 429): wait for its reset, no attempt.
            self.pause_for_spend(ticket, refusal)  # type: ignore[attr-defined]
            return
        mirror = self._mirror(ticket.repo)  # type: ignore[attr-defined]
        token = self._token(ticket.repo)
        mirror.ensure(token)
        _write_excludes(mirror)
        ordinal = len(self.store.list_attempts(ticket.id)) + 1
        counted = list(self.history(ticket).attempts)  # type: ignore[attr-defined]
        try:
            wt = mirror.create(
                ticket.base_branch,
                ticket.issue_number,
                ordinal,
                token=token,
                fetch=False,
                start_point=_start_point(mirror, ticket, counted),
                side=_side(ticket),
            )
        except WorktreeError as exc:
            # #53: no attempt row yet; nothing to set aside, the flag stops the ticket.
            self.flag_setup_failed(ticket, None, SetupFailed(WORKTREE, str(exc)))
            return
        _remove_old_worktrees(mirror, ticket, ordinal)
        settings = self.store.get_repo_settings(ticket.repo)
        cmd = verify_mod.detect(wt.path, override=settings.verify_command if settings else None)
        if cmd is None:
            wt.remove()
            self.store.mark_verify_prompted(ticket.repo)
            self._event(  # type: ignore[attr-defined]
                ticket.id,
                lifecycle.HandedToUser(ticket.id, f"{FLAG_NO_VERIFY}: no verify command found"),
            )
            return
        if self._sandbox_refused(ticket, wt):
            return
        with self.store.transaction():
            if self._commit(ticket.id, AttemptStarted(ticket.id, trigger=step.trigger)) is None:  # type: ignore[attr-defined]
                wt.remove()
                return
            att = self.store.add_attempt(
                ticket.id,
                model=endpoint.name,
                tier=endpoint.tier,
                trigger=step.trigger,
                worktree=str(wt.path),
                branch=wt.branch,
                base_commit=wt.base_sha,
                kind=endpoint.kind,
            )
        ticket = self.store.get_ticket(ticket.id)
        log.info(
            "ticket %d: attempt %d started (%s, tier %d, %s): %s",
            ticket.id,
            att.id,
            step.trigger,
            endpoint.tier,
            endpoint.name,
            step.reason,
        )
        self.status_update(  # type: ignore[attr-defined]  # #77
            ticket,
            "escalated" if step.trigger == "escalation" else "attempt_started",
            attempt=ordinal,
            tier=endpoint.tier,
            model=endpoint.name,
            started_at=att.started_at,
        )
        if split_pick is not None:
            log.info("ticket %d: attempt %d: %s", ticket.id, att.id, split_pick.reason)
        self._run_and_finish(ticket, att, wt, endpoint, cmd, cancel, template=template)

    def _split_pick(self, ticket: Ticket, step: esc.Retry, endpoint: Any) -> Any:
        """The attempt's model/prompt override: #16's pair pin (``experiments.pair.pick``)
        first, else #34's split (``experiments.split.pick``); None when neither applies.
        Never raises: a broken pin or split leaves the attempt as escalation chose it."""
        if getattr(ticket, "pair_side", None) is not None:
            try:
                return pair_mod.pick(
                    self.store,
                    self.config,
                    ticket,
                    step,
                    endpoint,
                    self.history(ticket).attempts,  # type: ignore[attr-defined]
                    local_only=not self.store.repo_allows_cloud(ticket.repo),
                )
            except Exception:
                log.exception("ticket %d: pair opponent check failed; no pin", ticket.id)
                return None  # paired tickets never take part in a split
        ex = getattr(self.config, "experiments", None)
        try:
            return split_mod.pick(
                self.store,
                self.config,
                ticket,
                step,
                endpoint,
                self.history(ticket).attempts,  # type: ignore[attr-defined]
                min_cases=int(getattr(ex, "min_cases", 10)),
            )
        except Exception:
            log.exception("ticket %d: traffic split check failed; no split", ticket.id)
            return None

    def _run_and_finish(
        self,
        ticket: Ticket,
        att: Attempt,
        wt: Worktree,
        endpoint: Any,
        cmd: verify_mod.VerifyCommand,
        cancel: threading.Event,
        *,
        conflicted: Sequence[str] = (),
        template: PromptRef | None = None,
        base_check: str | None = None,
    ) -> bool | None:
        """Run a started attempt (``_run_attempt``), then what follows it: a spend pause,
        file locks, ``ChecksFailed``, or the publish. Returns whether the checks passed
        (None: cancelled, set aside or refused). ``template``: the writer prompt (#34's
        split challenger); None is the champion's. ``base_check``: a failed re-check's
        output (#194), for a rebase attempt's prompt."""
        try:
            att, passed, vr, diff = self._run_attempt(
                ticket, att, wt, endpoint, cmd, cancel, conflicted=conflicted, template=template,
                base_check=base_check,
            )  # fmt: skip
        except _SetAside as exc:
            log.warning("ticket %d: attempt %d set aside, not counted: %s", ticket.id, att.id,
                        exc.why)  # fmt: skip
            return None
        except _Stalled:
            log.warning(
                "ticket %d: attempt %d ended on a %s reply that stalled (no output); set "
                "aside, to re-run on the same model",
                ticket.id,
                att.id,
                att.model,
            )
            return None
        except _Cancelled:
            log.info("ticket %d: attempt %d cancelled; marked superseded", ticket.id, att.id)
            return None
        except sandbox.SandboxUnavailable as exc:
            # Fail closed (#40): nothing ran; the attempt is not counted, and the flag
            # stops the ticket until the user acts.
            self.set_aside(ticket, att, "the sandbox could not start")  # type: ignore[attr-defined]
            self._event(  # type: ignore[attr-defined]
                ticket.id, lifecycle.HandedToUser(ticket.id, f"{FLAG_SANDBOX}: {exc}")
            )
            return None
        except SetupFailed as exc:
            # #53: the attempt could not run; no model is to blame, so nothing escalates.
            self.flag_setup_failed(ticket, att, exc)
            return None
        except Exception:
            if self.store.get_attempt(att.id).ended_at is None:
                self.store.finish_attempt(att.id, "superseded")
            raise
        if self._after_run(ticket, att, wt, passed, vr, diff, cancel):
            return passed
        return None

    def _after_run(
        self,
        ticket: Ticket,
        att: Attempt,
        wt: Worktree,
        passed: bool,
        vr: Any,
        diff: Any,
        cancel: threading.Event,
    ) -> bool:
        """False when the attempt was set aside or paused (spend, lock yield)."""
        stop = _budget_stop(self.spend, att.id) if not passed else None
        if stop is not None:
            # #58: the attempt reached its own budget. Not a pause (nobody is asked) and
            # not a plain check failure: it keeps ``failed_checks`` (the outcome set has
            # no "budget") and records why; escalation then hands the ticket over.
            detail = _budget_detail(stop, self.store.get_attempt(att.id))
            self.store.set_attempt_end_reason(att.id, "budget", detail)
            log.info("ticket %d: attempt %d stopped at its budget (%s)", ticket.id, att.id, detail)
        refusal = None if stop is not None else self.spend_refusal(att.id)  # type: ignore[attr-defined]
        if refusal is not None:
            self.set_aside(ticket, att, "a cloud call was refused at the spend cap")  # type: ignore[attr-defined]
            self.pause_for_spend(ticket, refusal)  # type: ignore[attr-defined]
            return False
        if self.optimistic_locks():  # type: ignore[attr-defined]  # #196
            widened = self.locks.widen(ticket, wt.changed_files(), optimistic=True)
        else:
            widened = self.locks.widen(ticket, wt.changed_files())
        if not passed:
            self._event(ticket.id, ChecksFailed(ticket.id))  # type: ignore[attr-defined]
            return True
        if ticket.id in widened.yielded:
            self.set_aside(ticket, att, "it yielded its file locks to break a deadlock")  # type: ignore[attr-defined]
            return False
        if not widened.ok and not self.allow_overlap(ticket, widened):  # type: ignore[attr-defined]
            self.set_lock_wait(ticket, att, widened.blockers)  # type: ignore[attr-defined]
            log.info(
                "ticket %d: attempt %d passed but changed files held by %s; "
                "publishing when they are free",
                ticket.id,
                att.id,
                holders_text(widened.blockers, widened.chats),
            )
            return True
        self.publish_job_for(ticket.id, att, verify=vr, diff=diff, cancel=cancel)  # type: ignore[attr-defined]
        return True

    def flag_setup_failed(self, ticket: Ticket, att: Attempt | None, exc: SetupFailed) -> None:
        """#53: set the attempt aside (stored ``superseded``, uncounted: out of
        ``Worker.history`` and the per-model metrics) and flag the ticket once with what
        failed. A flagged ticket gets no job until the user acts."""
        if att is not None:
            self.set_aside(ticket, att, f"it could not run ({exc.reason})")  # type: ignore[attr-defined]
        log.warning("ticket %d: the attempt could not run (%s); flagged for you", ticket.id, exc)
        self._event(  # type: ignore[attr-defined]
            ticket.id, lifecycle.HandedToUser(ticket.id, exc.flag_reason)
        )

    def _sandbox_refused(self, ticket: Ticket, wt: Worktree) -> bool:
        """#40 fail closed, before an attempt row exists: flag the ticket, count nothing."""
        why = self.sandbox_ready(wt.path)  # type: ignore[attr-defined]
        if why is None:
            return False
        wt.remove()
        log.warning("ticket %d: sandbox unavailable; not running the attempt", ticket.id)
        self._event(  # type: ignore[attr-defined]
            ticket.id, lifecycle.HandedToUser(ticket.id, f"{FLAG_SANDBOX}: {why}")
        )
        return True

    def _run_attempt(
        self,
        ticket: Ticket,
        att: Attempt,
        wt: Worktree,
        endpoint: Any,
        cmd: verify_mod.VerifyCommand,
        cancel: threading.Event,
        *,
        conflicted: Sequence[str] = (),
        template: PromptRef | None = None,
        base_check: str | None = None,
    ) -> tuple[Attempt, bool, Any, Any]:
        if template is None:
            template = self.writer_template()
        # #38, #40: global rules, the repo's rules_file, AGENTS.md + CLAUDE.md, nested files.
        conv = conventions_mod.gather(
            wt.path, ticket.owned_files, rules_file=_rules_file(self.config, ticket.repo)
        )
        qa = self.store.get_cursor(ticket.repo, clarify_qa_cursor(ticket.id))
        history = load_history(self.store, ticket.id, before=att.id)
        prompt = build_writer_prompt(  # ``writer_prompt_for`` with the champion's template
            ticket,
            att,
            history,
            verify_command=cmd.display,
            conventions=conv,
            template=template,
            conflicted_files=conflicted,
            base_check_output=base_check,
            clarification=qa,
            issue_comments=fetch_issue_comments(  # #25: allowed users' comments, not the Q&A
                self.api, ticket, is_allowed=self.config.is_allowed_user, clarification=qa
            ),
            images=self.ticket_images(ticket),  # #78: described attachments
            earlier_change=_earlier_change(wt, att) if history else None,
        )
        variant = variants.register(self.store, "writer", endpoint.name, template).id
        att = self.store.update_attempt(att.id, variant_id=variant)
        out_path = self.traces_dir / str(ticket.id) / f"attempt-{att.id}-verify.log"
        vr = None
        # #206: the effort this attempt runs with, from the endpoint in hand when it starts
        # (``models`` does not change on a config reload); the call spans say if it was dropped.
        effort = getattr(endpoint, "reasoning_effort", None)
        with (
            self._trace(ticket),  # type: ignore[attr-defined]
            tracing.attempt_span(
                att.id,
                variant_id=variant,
                model=endpoint.name,
                tier=att.tier,
                trigger=att.trigger,
                branch=wt.branch,
                base_commit=wt.base_sha,
                reasoning_effort=effort,
            ) as span,
            tracing.Recorder(
                self.recordings_dir,
                ticket.id,
                att.id,
                trace_id=ticket.trace_id,
                base_commit=wt.base_sha,
                model=endpoint.name,
                variant_id=variant,
                tier=att.tier,
                reasoning_effort=effort,
            ) as rec,
            memory.attempt_snapshots(  # #59: memory + Ollama state at start and end
                span,
                memory.local_ollama_host(endpoint, getattr(self.config, "models", ())),
                snap=self.resource_snapshot,
            ),
        ):
            span.set_attribute("conventions.sha256", conv.sha256)  # #38: which rules
            try:
                refusal = instruction_file_refusal(ticket.owned_files, self.config.sandbox)
                if refusal is not None:
                    raise refusal
                self.prepare_worktree(ticket, att, wt)
                result = self._launch_writer_once_more(
                    ticket=ticket,
                    attempt_id=att.id,
                    worktree=wt,
                    prompt=prompt.text,
                    writer_rules=prompt.rules,  # kept through a compaction (any template)
                    endpoint=endpoint,
                    proxy_base_url=self.proxy.base_url(att.id),
                    timeout=self.attempt_timeout,
                    cancel=cancel,
                    budget_stop=lambda: self._budget_spent(att.id),
                    # once with compaction off after OpenCode's summary failed (#2.5)
                    compaction=not self._take_no_compaction(ticket.id),
                )
            except SetupFailed as exc:
                span.set_attribute("attempt.outcome", "setup_failed")
                rec.close("superseded", stopped_reason="setup_failed", error=str(exc))
                raise
            if cancel.is_set() or getattr(result, "cancelled", False):
                self._supersede(att, rec)
            self._check_compactions(att.id, result)
            set_aside = None
            if getattr(result, "wrong_version", False):
                # The OpenCode that ran is not 2.5.x (changed under the running worker):
                # pause all work until it is, without counting this or flagging the ticket.
                self.pause_for_opencode(result.error or "OpenCode is not 2.5.x")  # type: ignore[attr-defined]
                set_aside = ("opencode_version", result.error or "OpenCode is not 2.5.x")
            elif getattr(result, "compaction_failed", False):
                # OpenCode 2.5 fails the session when its context summary misses the
                # template twice: not the model failing the task. Re-run once, on the
                # same model, with compaction off (a second summary would likely fail the
                # same way and pay the whole context again).
                self._no_compaction().add(ticket.id)
                set_aside = (
                    "compaction_failed",
                    "OpenCode's context summary failed; re-run with compaction off",
                )
            elif getattr(result, "forbidden_tool", None):
                set_aside = (
                    "forbidden_tool",
                    f"the model called {result.forbidden_tool}, "
                    "which the worker does not allow; the session was stopped",
                )
            if set_aside is not None:
                self.store.finish_attempt(att.id, "superseded")
                span.set_attribute("attempt.outcome", "superseded")
                span.set_attribute("attempt.stopped_reason", set_aside[0])
                rec.close("superseded", stopped_reason=set_aside[0])
                raise _SetAside(set_aside[1])
            # A stalled reply ends the session two ways: OpenCode gives up quietly (the run
            # "finishes"; only the proxy saw the stall), or, on 2.5, fails the session with
            # a provider timeout (``AttemptResult.provider_stalled``).
            if (result.finished and self._stalled(att.id)) or getattr(
                result, "provider_stalled", False
            ):
                self.store.finish_attempt(att.id, "superseded")
                span.set_attribute("attempt.outcome", "superseded")
                span.set_attribute("attempt.stopped_reason", "model_stalled")
                rec.close("superseded", stopped_reason="model_stalled")
                raise _Stalled
            # Under the sandbox the writer cannot read nested instruction files, and a
            # ticket that owns one never gets here: any change to one is undone, not
            # committed (it would reach later writers through the repo's conventions).
            undone = wt.restore_instruction_files() if self.config.sandbox != "off" else []
            undone_note = sandbox.instruction_note(undone)
            if undone_note:
                span.set_attribute("attempt.instruction_files_undone", len(undone))
            head = wt.commit_all(
                f"foreman-inator: issue #{ticket.issue_number}, attempt {att.id}\n\n"
                f"Model {endpoint.name} (tier {att.tier}). Refs #{ticket.issue_number}."
                + (f"\n\n{undone_note}" if undone_note else "")
            )
            diff = wt.diff_stats()
            unfinished = None
            if not result.finished:
                unfinished = f"The coding agent did not finish: {result.error or result.status}"
            cut = self._cut_off(ticket, att, result) if unfinished and diff.diff_files else None
            if unfinished and cut is None:
                _write(out_path, unfinished)
                passed = False
            elif diff.diff_files == 0:
                _write(out_path, "The attempt changed no files.")
                passed = False
            elif left := leftover_markers(wt.path, conflicted):
                _write(
                    out_path,
                    _after(
                        unfinished,
                        "Git conflict markers (<<<<<<< or >>>>>>>) are still in: "
                        + ", ".join(left)
                        + ". Resolve every conflict and remove all markers.",
                    ),
                )
                passed = False
            else:
                self.status_update(  # type: ignore[attr-defined]  # #77
                    ticket,
                    "verifying",
                    attempt=len(self.store.list_attempts(ticket.id)),
                    tier=att.tier,
                    model=att.model,
                    started_at=att.started_at,
                )
                with tracing.verify_span(cmd.display) as vspan:
                    vr = self._launch_verify(
                        cmd, wt.path, ticket=ticket, attempt_id=att.id,
                        timeout=self.verify_timeout, output_path=out_path, cancel=cancel,
                    )  # fmt: skip
                    tracing.set_verify_result(
                        vspan,
                        passed=vr.passed,
                        tests_run=vr.tests_run,
                        tests_failed=vr.tests_failed,
                        output=None if vr.passed else vr.output_tail(4000),
                    )
                    if not vr.passed and not cancel.is_set():
                        vr = self._judge_failures(ticket, att, wt, cmd, vr, cancel)
                        if vr.set_aside:
                            vspan.set_attribute("verify.set_aside", len(vr.set_aside))
                            vspan.set_attribute("verify.passed", vr.passed)
                if cancel.is_set():
                    self._supersede(att, rec)
                passed = vr.passed
                if unfinished and not passed:  # the reason first, then the test output
                    _write(out_path, _after(unfinished, _read(out_path)))
            if undone_note:  # said first in the attempt's output (and kept on a pass)
                _write(out_path, _after(undone_note, _read(out_path)))
            outcome = None if passed else "failed_checks"
            att = self.store.finish_attempt(
                att.id,
                outcome,
                tests_passed=passed,
                diff_files=diff.diff_files,
                diff_lines=diff.diff_lines,
                # A pass with failures set aside keeps its output: it says which and why.
                verify_output_path=(
                    None if passed and not _set_aside(vr) and not undone_note else str(out_path)
                ),
            )
            span.set_attribute("attempt.outcome", outcome or "checks_passed")
            span.set_attribute("attempt.diff_lines", diff.diff_lines)
            # The driver ended the writer at the attempt's budget (#58): say so.
            stopped = "budget" if result.status == "budget_stopped" else "end_turn"
            if stopped != "end_turn":
                span.set_attribute("attempt.stopped_reason", stopped)
            rec.close(
                outcome or "checks_passed",
                stopped_reason=stopped,
                tests_passed=passed,
                diff_lines=diff.diff_lines,
                head_commit=head,
            )
        log.info(
            "ticket %d: attempt %d %s (%d files, %d lines)",
            ticket.id,
            att.id,
            "passed its checks" if passed else "failed its checks",
            diff.diff_files,
            diff.diff_lines,
        )
        return att, passed, vr, diff

    def ticket_images(self, ticket: Ticket) -> str | None:
        """#78: the images allowed users attached to the issue body, their needs-info
        answers and comments, fetched here in the worker (never in the sandbox) from
        GitHub's attachment hosts only, stored under the ticket's trace dir, and
        described by a vision model (local first; cloud only when the repo allows it,
        through the proxy and its spend caps). None when there are none. Never raises:
        a failure costs the attempt its image descriptions, nothing else."""
        try:
            comments = list(self.api.list_issue_comments(ticket.repo, ticket.issue_number))
            if not images_mod.image_urls(ticket.request) and not any(
                images_mod.image_urls(c.body or "") for c in comments
            ):
                return None  # the common case: no GitHub attachment links, no more calls
            issue = self.api.get_issue(ticket.repo, ticket.issue_number)
            srcs = images_mod.sources(
                body=ticket.request,
                body_author=issue.author,
                comments=comments,
                is_allowed=self.config.is_allowed_user,
                bot_login=self.api.bot_login(),
            )
            return images_mod.images_text(
                srcs,
                images_mod.images_dir(self.traces_dir, ticket.id),
                models=getattr(self.config, "models", ()),
                allow_cloud=self.store.repo_allows_cloud(ticket.repo),
                proxy=self.proxy,
                token=self._token(ticket.repo),
                transport=self.image_transport,
            )
        except Exception as exc:  # noqa: BLE001 - images are optional context
            log.warning(
                "ticket %d: could not gather the issue's images (%s); going on without them",
                ticket.id,
                exc,
            )
            return None

    def _cut_off(self, ticket: Ticket, att: Attempt, result: Any) -> str | None:
        """An unfinished writer that left a change was cut off by the per-attempt budget
        (``Spend.budget_stop``, cap ``attempt``) or the writer timeout (status
        ``timed_out``): record that as the attempt's ``end_reason`` and return it, so the
        change still goes through the checks. None for any other unfinished run (an API
        or model error, a cancel): that attempt fails as before."""
        stop = _budget_stop(self.spend, att.id)
        if stop is not None:
            reason, detail = "budget", _budget_detail(stop, self.store.get_attempt(att.id))
        elif result.status == "timed_out":
            reason, detail = "timeout", result.error or "timed out"
        else:
            return None
        self.store.set_attempt_end_reason(att.id, reason, detail)  # type: ignore[arg-type]
        log.info(
            "ticket %d: attempt %d was stopped by its %s (%s); checking the change it left",
            ticket.id,
            att.id,
            reason,
            detail,
        )
        return reason

    def _budget_spent(self, attempt_id: int) -> str | None:
        """The driver's ``budget_stop`` (#58): once a writer call of the attempt was
        refused at its own budget, what it used (as ``end_detail`` says it); else None.
        OpenCode retries the refused call, so the driver ends the run on this."""
        stop = _budget_stop(self.spend, attempt_id)
        if stop is None:
            return None
        return _budget_detail(stop, self.store.get_attempt(attempt_id))

    def _launch_writer_once_more(self, **kw: Any) -> Any:
        """``_launch_writer``, with exactly one immediate re-run when the run could not
        start (``worker_setup.could_not_run``: no server, no session, the prompt not
        sent, and no model call). Raises ``SetupFailed`` when the last launch could not
        run either; returns the result otherwise (a cancelled run is returned as is)."""
        failure: SetupFailed | None = None
        for n in range(1, WRITER_SETUP_TRIES + 1):
            result = self._launch_writer(**kw)
            cancel = kw.get("cancel")
            if cancel is not None and cancel.is_set():
                return result
            if getattr(result, "wrong_version", False):
                return result  # not a setup failure of this ticket: the worker pauses
            failure = setup_failure(result, proxy_tokens=self._proxy_tokens(kw["attempt_id"]))
            if failure is None:
                return result
            if failure.reason not in RETRIED_ONCE:
                break
            if n < WRITER_SETUP_TRIES:
                log.warning(
                    "ticket %d: attempt %d could not start the coding agent (%s); "
                    "re-running it once",
                    kw["ticket"].id,
                    kw["attempt_id"],
                    failure,
                )
        assert failure is not None
        raise failure

    def _proxy_tokens(self, attempt_id: int) -> int:
        """Tokens the model proxy recorded for the attempt (any model call that returned
        usage adds to the row)."""
        a = self.store.get_attempt(attempt_id)
        return int(a.tokens_in or 0) + int(a.tokens_out or 0)

    def _no_compaction(self) -> set[int]:
        """Tickets whose NEXT attempt runs with compaction off (after a failed summary)."""
        if not hasattr(self, "_no_compaction_tickets"):
            self._no_compaction_tickets: set[int] = set()
        return self._no_compaction_tickets

    def _take_no_compaction(self, ticket_id: int) -> bool:
        """Whether this attempt runs with compaction off: once, for the one re-run after a
        failed summary; every later attempt (an escalation included) compacts again."""
        if ticket_id in self._no_compaction():
            self._no_compaction().discard(ticket_id)
            return True
        return False

    def _check_compactions(self, attempt_id: int, result: Any) -> None:
        """The driver's count of OpenCode compactions against the proxy's count of calls
        it recognised as compaction calls (``budget_notice.COMPACTION_PROMPTS``): a
        mismatch means OpenCode changed its summary prompt (or its events), so the budget
        notice and the stall rule no longer see the summary call."""
        count = getattr(self.proxy, "compaction_calls", None)
        if count is None:
            return
        seen, calls = int(getattr(result, "compactions", 0) or 0), int(count(attempt_id))
        if (seen > 0) != (calls > 0):
            log.warning(
                "attempt %d: OpenCode compacted %d time(s) but the proxy saw %d compaction "
                "call(s); check budget_notice.COMPACTION_PROMPTS against this OpenCode",
                attempt_id, seen, calls,
            )  # fmt: skip

    def _stalled(self, attempt_id: int) -> bool:
        """The proxy saw the attempt's last writer call stall (``_Stalled``)."""
        check = getattr(self.proxy, "last_call_stalled", None)
        return bool(check(attempt_id)) if check is not None else False

    def _supersede(self, att: Attempt, rec: Any) -> None:
        self.store.finish_attempt(att.id, "superseded")
        rec.close("superseded", stopped_reason="cancelled")
        raise _Cancelled

    # ------------------------------------------------------------------ helpers

    def writer_template(self) -> PromptRef:
        """#24: the writer champion's prompt, read from the file on disk (what runs is the
        file; an edited file is a new, unpromoted variant, and ``fman status`` says so).
        No champion, or its file gone: the packaged default."""
        champ = variants.champion(self.store, "writer")
        name = champ.prompt_name if champ is not None else WRITER_PROMPT_NAME
        try:
            return prompts.load(name)
        except (FileNotFoundError, ValueError):
            log.warning("writer champion's prompt %s is missing; using %s", name,
                        WRITER_PROMPT_NAME)  # fmt: skip
            return prompts.load(WRITER_PROMPT_NAME)

    def _token(self, repo: str) -> str:
        token_for = getattr(self.api, "token_for", None)
        return token_for(repo) if token_for is not None else self.api.token()


# --------------------------------------------------------------------------- helpers


def leftover_markers(root: Path, files: Sequence[str]) -> list[str]:
    """The ``files`` (from a rebase replay, #43) that still hold a conflict marker line."""
    left = []
    for name in files:
        try:
            text = (Path(root) / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue  # deleted while resolving: no markers
        if any(ln.startswith(("<<<<<<<", ">>>>>>>")) for ln in text.splitlines()):
            left.append(name)
    return left


def _budget_stop(spend: Any, attempt_id: int) -> Any:
    """``Spend.budget_stop`` (#58); None for a spend stand-in without it."""
    fn = getattr(spend, "budget_stop", None)
    return fn(attempt_id) if fn is not None else None


def _budget_detail(stop: Any, row: Attempt) -> str:
    """What a budget-stopped attempt used: the row's final totals, not the refused call's."""
    return replace(stop, spent_usd=row.cost_usd, tokens_in=row.tokens_in).detail


def _set_aside(vr: Any) -> bool:
    """The Verify result passed only because failures were set aside (``runner.blame``)."""
    return bool(getattr(vr, "set_aside", ()))


def _after(first: str | None, text: str) -> str:
    """``text``, after ``first`` (the "did not finish" reason) when there is one."""
    return f"{first}\n\n{text}" if first else text


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").rstrip("\n")
    except OSError:
        return ""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")


def _rules_file(config: Any, repo: str) -> Any:
    """#38: the repo's configured ``rules_file`` (None when unset or no such config)."""
    getter = getattr(config, "rules_file_for", None)
    return getter(repo) if getter is not None else None


def _write_excludes(mirror: RepoMirror) -> None:
    info = mirror.mirror_path / "info"
    info.mkdir(exist_ok=True)
    f = info / "exclude"
    have = f.read_text().splitlines() if f.exists() else []
    missing = [e for e in EXCLUDES if e not in have]
    if missing:
        f.write_text("\n".join([*have, "# foreman-inator", *missing]) + "\n")


def _branch_exists(mirror: RepoMirror, ref: str) -> bool:
    try:
        mirror.resolve(ref)
    except WorktreeError:
        return False
    return True


def _earlier_change(wt: Worktree, att: Attempt) -> EarlierChange | None:
    """What the worktree holds before the writer runs: the earlier attempts' committed
    work that ``_start_point`` built on, as a diff against the base commit. A rebase
    attempt gets its own conflict prompt instead. None when git cannot say."""
    if att.trigger == "rebase":
        return None
    try:
        stats = wt.diff_stats()
        diff = wt.diff_text() if stats.files else ""
    except WorktreeError as exc:
        log.warning("attempt %d: could not read the change it starts with: %s", att.id, exc)
        return None
    return EarlierChange(
        base_commit=wt.base_sha,
        files=stats.files,
        insertions=stats.insertions,
        deletions=stats.deletions,
        diff=diff,
    )


def _start_point(mirror: RepoMirror, ticket: Ticket, attempts: list[Attempt]) -> str | None:
    """Build on the previous counted attempt's committed work (its local branch), else on
    the PR head on GitHub, else start fresh from the base branch."""
    prev = start_from(attempts)
    if prev is not None and prev.branch:
        ref = f"refs/heads/{prev.branch}"
        if _branch_exists(mirror, ref):
            return ref
    if ticket.pr_number is not None:
        ref = f"refs/remotes/origin/{pr_head_branch(ticket)}"  # #16: side-aware
        if _branch_exists(mirror, ref):
            return ref
    return None


def _side(ticket: Ticket) -> str | None:
    """#16: ``"b"`` for a pair's side B (its own ``-b`` branch and worktree names), else
    None (side A keeps the unpaired names)."""
    return "b" if getattr(ticket, "pair_side", None) == "b" else None


def _remove_old_worktrees(mirror: RepoMirror, ticket: Ticket, ordinal: int) -> None:
    """Earlier attempts' checkouts are not needed once the next one exists; their local
    branches stay (the next attempt may build on them)."""
    side = _side(ticket)
    for k in range(1, ordinal):
        if mirror.attempt_path(ticket.issue_number, k, side=side).exists():
            try:
                mirror.open(ticket.issue_number, k, side=side).remove(delete_branch=False)
            except WorktreeError as exc:
                log.debug("could not remove attempt %d worktree: %s", k, exc)


__all__ = ["EXCLUDES", "AttemptSteps", "leftover_markers"]
