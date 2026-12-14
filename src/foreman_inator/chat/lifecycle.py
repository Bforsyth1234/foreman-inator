"""``ChatManager`` part: start and resume (capacity, sandbox gate, worktree, proxy
context, OpenCode server, host claim, recorder) and the idle reaper thread."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import threading
from pathlib import Path
from typing import Any

from foreman_inator import tracing
from foreman_inator.chat.data import (
    RECORDER_ROLE,
    ChatError,
    ChatSession,
    Rung,
)
from foreman_inator.chat.helpers import (
    rung_for,
    start_rung,
    tier_ladder,
)
from foreman_inator.chat.live import (
    _HOSTED,
    _HOSTED_LOCK,
    CLAIMED_STATES,
    HOST_FILE,
    _Live,
)
from foreman_inator.db.store import StoreError
from foreman_inator.runner import opencode as oc
from foreman_inator.runner.worktree import (
    BranchRefused,
    WorktreeError,
    WorktreeManager,
    check_chat_base,
)
from foreman_inator.tracing import otel
from foreman_inator.tracing.recorder import chat_recorder, chat_recording_path

log = logging.getLogger("foreman_inator.chat")  # the name it had as one module


class _LifecycleMixin:
    """Start, resume and open of ``ChatManager``."""

    # ------------------------------------------------------------------ start / resume

    def _claimed_elsewhere(self) -> list[int]:
        """Rows that claim a live server in another live host."""
        out = []
        for row in self.store.list_chat_sessions(states=CLAIMED_STATES):
            if row.id in self._live or row.id in self._starting:
                continue
            if self._host_alive(row.id):
                out.append(row.id)
        return out

    def _reserve(self, session_id: int | None = None) -> None:
        """Decision 7: at most ``max_sessions`` open sessions (here and in other hosts)."""
        with self._lock:
            # The session being reserved is not counted: its own claim is already up.
            open_ = [
                i for i in (*self._live, *self._starting, *self._claimed_elsewhere())
                if i != session_id
            ]  # fmt: skip
            if len(open_) >= self.max_sessions:
                ids = ", ".join(str(i) for i in sorted(set(open_)))
                raise ChatError(
                    f"chat session {ids} is already open (at most {self.max_sessions}); "
                    "/pr, /discard or let it end first"
                )
            if session_id is not None:
                self._starting.add(session_id)

    def _token(self) -> str | None:
        if self.github is None:
            return None
        token = self.github.token()
        if token:
            self._secrets.add(token)
        return token

    def _mirror(self, repo: str) -> Any:
        if self.worktrees is None:
            self.worktrees = WorktreeManager(self.home / "worktrees")
        return self.worktrees.mirror(repo, self._clone_url(repo))

    def _rungs(self, repo: str) -> tuple[Rung, ...]:
        """The ladder, local models only for a local-only repo (#49, 7c)."""
        return tier_ladder(self.config.models, local_only=not self.store.repo_allows_cloud(repo))

    def start(
        self, repo: str, *, base_branch: str | None = None, tier: int | None = None
    ) -> ChatSession:
        """Section 2, Start: watched repo, capacity, base branch only (decision 5),
        ladder and tier, sandbox gate (7g, fail closed: nothing is created), session row,
        worktree on ``fman/chat/<id>``, spend registration, proxy context, OpenCode."""
        if repo not in tuple(getattr(self.config, "repos", ())):
            raise ChatError(f"{repo} is not a watched repo (config repos)")
        self._reserve()
        base = base_branch
        if base is None:
            base = self.github.get_default_branch(repo) if self.github is not None else "main"
        try:
            base = check_chat_base(base)
        except BranchRefused as exc:
            raise ChatError(str(exc)) from exc
        ladder = self._rungs(repo)
        rung = start_rung(ladder, tier, default_tier=self.start_tier)
        why = self._sandbox_ready()
        if why:
            raise ChatError(f"sandbox unavailable, so no chat can start (7g): {why}")
        why = self._opencode_ready()
        if why:
            raise ChatError(f"no chat can start: {why}")
        row = self.store.create_chat_session(
            repo, base_branch=base, tier=rung.tier, model=rung.endpoint.name
        )
        try:
            # host.json before anything else: another process's recover() must see this
            # ``starting`` row as hosted, or it fails it and removes its worktree.
            self._claim_host(row.id)
            self._reserve(row.id)
        except Exception as exc:  # another start won the race (or the state dir broke)
            self._unclaim_host(row.id)
            self.store.set_chat_state(
                row.id,
                "failed",
                end_reason="capacity" if isinstance(exc, ChatError) else "start: state dir",
            )
            raise
        wt = None
        try:
            wt = self._mirror(repo).create_chat(base, row.id, token=self._token())
            self.store.update_chat_session(row.id, worktree=str(wt.path), base_commit=wt.base_sha)
            self._open(self.store.get_chat_session(row.id), ladder, rung, wt, resume=None)
        except Exception as exc:
            self._fail_start(row.id, wt, exc)
            raise ChatError(f"chat session {row.id} could not start: {self.scrub(exc)}") from exc
        finally:
            with self._lock:
                self._starting.discard(row.id)
        return self.get(row.id)

    def resume(self, session_id: int) -> ChatSession:
        """An ``ended`` session again: a new server in the kept worktree, on the kept
        state dir, reopening the same OpenCode session id (section 2, Resume)."""
        row = self.store.get_chat_session(session_id)
        if row.state != "ended":
            raise ChatError(f"chat session {session_id} is {row.state}; only an ended one resumes")
        self._reserve(session_id)
        try:
            ladder = self._rungs(row.repo)
            try:
                rung = rung_for(ladder, row.tier)
            except ChatError:
                rung = start_rung(ladder, default_tier=self.start_tier)
            why = self._sandbox_ready()
            if why:
                raise ChatError(f"sandbox unavailable, so the chat cannot resume (7g): {why}")
            why = self._opencode_ready()
            if why:
                raise ChatError(f"the chat cannot resume: {why}")
            try:
                wt = self._mirror(row.repo).open_chat(session_id)
            except WorktreeError as exc:
                raise ChatError(f"chat session {session_id} cannot resume: {exc}") from exc
            if (rung.tier, rung.endpoint.name) != (row.tier, row.model):
                self.store.update_chat_session(session_id, tier=rung.tier, model=rung.endpoint.name)
            try:
                # Hosted and claimed (``starting``: a live, non-final state) while it opens,
                # so another process's _reserve counts it and its recover() leaves it be.
                self._claim_host(session_id)
                self.store.set_chat_state(session_id, "starting")
                self._open(row, ladder, rung, wt, resume=row.opencode_session_id)
            except Exception as exc:
                self._unclaim_host(session_id)
                self.spend.end_chat_session(session_id)
                with contextlib.suppress(StoreError):
                    self.store.set_chat_state(
                        session_id, "ended", end_reason=f"resume_failed: {self.scrub(exc)}"[:200]
                    )
                raise ChatError(
                    f"chat session {session_id} could not resume: {self.scrub(exc)}"
                ) from exc
        finally:
            with self._lock:
                self._starting.discard(session_id)
        return self.get(session_id)

    def _open(
        self, row: Any, ladder: tuple[Rung, ...], rung: Rung, wt: Any, *, resume: str | None
    ) -> _Live:
        sid = row.id
        proxy = self._ensure_proxy()
        self.spend.register_chat_session(
            sid, repo=row.repo, model=rung.endpoint.name, small_model=ladder[0].endpoint.name
        )
        state_dir = self.state_dir(sid)
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        ctx_cm = server = None
        try:
            # The proxy context is registered inside the chat span, so it captures it:
            # every llm.call of the session parents to the session's trace (section 9).
            with otel.chat_span(
                sid, trace_id=row.trace_id, repo=row.repo, base_branch=row.base_branch
            ) as tr:
                ctx_cm = proxy.context(chat_session_id=sid)
                ctx = ctx_cm.__enter__()
            self.store.update_chat_session(sid, trace_id=tr.trace_id)
            oc_config = oc.build_chat_config(ladder, ladder[0].endpoint, ctx.base_url)
            server = self._server_factory(
                session_id=sid,
                worktree_path=Path(wt.path),
                config=oc_config,
                state_dir=state_dir,
                sandbox=self._writer_policy(sid, Path(wt.path)),
                network=bool(self.store.repo_allows_chat_network(row.repo)),  # decision 4
                extra_time=lambda: proxy.chat_queue_wait(sid),
            )
            oc_sid = server.start(resume=resume, title=f"foreman-inator chat {sid}")
            self.store.update_chat_session(sid, opencode_session_id=oc_sid)
            recorder = self._open_recorder(row, tr.trace_id, ladder, rung, wt, resumed=bool(resume))
        except BaseException:
            if server is not None:
                with contextlib.suppress(Exception):
                    server.stop()
            if ctx_cm is not None:
                ctx_cm.__exit__(None, None, None)
            raise
        live = _Live(
            id=sid,
            repo=row.repo,
            base_branch=row.base_branch,
            branch=row.branch,
            ladder=ladder,
            rung=rung,
            worktree=wt,
            server=server,
            ctx_cm=ctx_cm,
            ctx=ctx,
            trace_id=tr.trace_id,
            recorder=recorder,
            state_dir=state_dir,
            last_activity=self._clock(),
            first_message=self._first_message(sid, None) if resume else None,
        )
        try:
            with self._lock:
                self._live[sid] = live
            self.store.set_chat_state(sid, "idle")
            resumed = bool(resume) and bool(getattr(server, "resumed", True))
            if resume and not resumed:
                # OpenCode 2.5 keeps its own sessions (``runner.opencode.STATE_DIR``): a chat
                # from before the switch, or one whose session is gone, cannot be resumed.
                self._emit(sid, "error", {"message": (
                    "The earlier conversation could not be reopened (it was made by an older "
                    "OpenCode, or its session is gone); a new session was started. The "
                    "chat's branch and its changes are kept.")})  # fmt: skip
            self._emit(sid, "status", {"state": "idle", "resumed": resumed})
            self._emit_tier(live)
            self._start_reaper()
        except BaseException:
            # Nothing may outlive a failed open: the live entry (and its max_sessions
            # slot), the server and the proxy context all go before the caller's cleanup.
            live.state = "ended"
            self._close_live(live, "ended", stopped_reason="error", end_reason="open_failed")
            raise
        return live

    def _claim_host(self, session_id: int) -> None:
        """Mark this process as the session's host (``host.json`` and ``_HOSTED``)."""
        state_dir = self.state_dir(session_id)
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (state_dir / HOST_FILE).write_text(json.dumps({"pid": os.getpid()}))
        with _HOSTED_LOCK:
            _HOSTED.add(self._db_key(session_id))

    def _unclaim_host(self, session_id: int) -> None:
        with _HOSTED_LOCK:
            _HOSTED.discard(self._db_key(session_id))
        with contextlib.suppress(OSError):
            (self.state_dir(session_id) / HOST_FILE).unlink()

    def _open_recorder(
        self,
        row: Any,
        trace_id: str,
        ladder: tuple[Rung, ...],
        rung: Rung,
        wt: Any,
        *,
        resumed: bool,
    ) -> Any:
        sid = row.id
        old = tracing.get_recorder(sid, RECORDER_ROLE)
        if old is not None:  # a crashed host's leftover in this process
            old.close(outcome="ended", stopped_reason="error", end_reason="host_restart")
        path = chat_recording_path(self.recordings_dir, sid)
        if resumed and path.exists():
            # The recorder starts a fresh file; keep the earlier part beside it (pruned
            # with it, as ``prune_chats`` removes the session's ``.files`` dir).
            side = path.parent / f"{sid}.files"
            side.mkdir(parents=True, exist_ok=True)
            n = len(list(side.glob("before-resume-*.jsonl.gz"))) + 1
            shutil.move(str(path), side / f"before-resume-{n}.jsonl.gz")
        from foreman_inator.runner import sandbox as sb

        return chat_recorder(
            self.recordings_dir,
            sid,
            trace_id=trace_id,
            base_commit=getattr(wt, "base_sha", None),
            model=rung.endpoint.name,
            tier=rung.tier,
            reasoning_effort=getattr(rung.endpoint, "reasoning_effort", None),  # #206
            repo=row.repo,
            ladder=[
                {"tier": r.tier, "model": r.endpoint.name, "kind": r.endpoint.kind} for r in ladder
            ],
            sandbox=sb.describe(
                getattr(self.config, "sandbox", "on"), dict(self.config.sandbox_network)
            ),
            resumed=resumed,
        )

    def _fail_start(self, session_id: int, wt: Any, exc: BaseException) -> None:
        """A start that broke: nothing of the user's exists yet, so the worktree goes."""
        log.warning("chat %s failed to start: %s", session_id, type(exc).__name__)
        self._unclaim_host(session_id)
        self.spend.end_chat_session(session_id)
        if wt is not None:
            with contextlib.suppress(Exception):
                wt.remove(delete_branch=True)
        self.locks.release_chat(session_id)
        with contextlib.suppress(StoreError):
            self.store.set_chat_state(
                session_id, "failed", end_reason=self.scrub(f"start: {exc}")[:200]
            )

    def _start_reaper(self) -> None:
        if self._reaper_interval is None or self._reaper is not None:
            return
        interval = float(self._reaper_interval)

        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    self.end_idle()
                except Exception as exc:
                    log.warning("chat: idle reaper failed: %s", type(exc).__name__)

        self._reaper = threading.Thread(target=loop, name="chat-idle-reaper", daemon=True)
        self._reaper.start()
