"""``ChatManager``: its constructor, paths and default collaborators. The methods live
in the part modules it inherits from (``hooks``, ``lifecycle``, ``turns``, ``commands``,
``closing``)."""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from foreman_inator.chat.closing import _ClosingMixin
from foreman_inator.chat.commands import _CommandsMixin
from foreman_inator.chat.data import (
    DEFAULT_MAX_SESSIONS,
    DEFAULT_START_TIER,
    DEFAULT_TURN_BUDGET_USD,
    ChatSession,
)
from foreman_inator.chat.helpers import EventBuffer
from foreman_inator.chat.hooks import _HooksMixin
from foreman_inator.chat.lifecycle import _LifecycleMixin
from foreman_inator.chat.live import (
    _HOSTED,
    _HOSTED_LOCK,
    HOST_FILE,
    STATE_DIR,
    TAIL_LIMIT,
    ChatServerLike,
    ServerFactory,
    VerifyOutcome,
    _Live,
)
from foreman_inator.chat.turns import _TurnsMixin
from foreman_inator.locks import Locks
from foreman_inator.runner import opencode as oc
from foreman_inator.spend import Spend


class ChatManager(_HooksMixin, _LifecycleMixin, _TurnsMixin, _CommandsMixin, _ClosingMixin):
    """Runs chat sessions for one host process (``fman chat`` or ``fman metrics``): its
    own ``ModelProxy`` and ``Spend``, one sandboxed ``opencode serve`` per session.
    See docs/chat-design.md sections 2-5 and the 2026-11-25 decisions.

    Every collaborator is injectable (tests pass fakes); the defaults are the real ones:

    * ``proxy``: a started ``ModelProxy`` whose ``spend_hook`` is ``spend.hook``. The
      manager takes over its ``fallback`` hook (decision 2) and chains its ``on_usage``
      (per-turn tokens, cost and which model answered). None: one is built and started
      on first use (``shared_local_slots``, ``chat_local_wait_seconds``) and stopped by
      ``shutdown``.
    * ``spend``: a ``Spend`` over ``store`` (option C sub-cap, turn budget, approvals).
    * ``worktrees``: a ``WorktreeManager``; ``clone_url(repo)`` gives the remote.
    * ``github``: ``token()``, ``get_default_branch``, ``create_draft_pr`` (7a) and, only
      on the user's ``/issue create`` (GH #192), ``create_issue``.
    * ``server_factory(session_id=, worktree_path=, config=, state_dir=, sandbox=,
      network=, extra_time=)``: a ``ChatServer``.
    * ``sandbox_ready() -> str | None``, ``writer_policy(id, path)``,
      ``verifier(session, worktree) -> VerifyOutcome``, ``push(worktree, token)``.
    * ``host_alive(session_id) -> bool``: does a live process host that row (recovery).

    Threads: ``send`` starts a turn on its own thread and returns at once; events go to
    the session's ``EventBuffer`` (``events``); ``wait_turn`` joins. An idle reaper thread
    (``reaper_interval`` seconds, None: off) calls ``end_idle``.
    """

    def __init__(
        self,
        config: Any,
        store: Any,
        *,
        proxy: Any = None,
        spend: Any = None,
        worktrees: Any = None,
        github: Any = None,
        locks: Any = None,
        server_factory: ServerFactory | None = None,
        sandbox_ready: Callable[[], str | None] | None = None,
        opencode_ready: Callable[[], str | None] | None = None,
        writer_policy: Callable[[int, Path], Any] | None = None,
        verifier: Callable[[ChatSession, Any], VerifyOutcome] | None = None,
        push: Callable[[Any, str | None], None] | None = None,
        clone_url: Callable[[str], str] | None = None,
        home: Path | str | None = None,
        max_sessions: int | None = None,
        idle_minutes: float | None = None,
        start_tier: int | None = None,
        turn_budget_usd: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        host_alive: Callable[[int], bool] | None = None,
        reaper_interval: float | None = 60.0,
        recover: bool = True,
    ) -> None:
        self.config = config
        self.store = store

        def cfg(name: str, default: Any) -> Any:
            value = getattr(config, name, None)
            return default if value is None else value

        self.max_sessions = int(max_sessions or cfg("chat_max_sessions", DEFAULT_MAX_SESSIONS))
        self.idle_minutes = float(
            idle_minutes if idle_minutes is not None else cfg("chat_idle_minutes", 30.0)
        )
        self.start_tier = int(start_tier or cfg("chat_start_tier", DEFAULT_START_TIER))
        if turn_budget_usd is None:
            turn_budget_usd = getattr(config, "chat_turn_budget", None) or DEFAULT_TURN_BUDGET_USD
        self.turn_budget_usd = float(turn_budget_usd)
        self._home = Path(home) if home is not None else None
        self.spend = (
            spend
            if spend is not None
            else Spend(store, config, chat_turn_budget_usd=self.turn_budget_usd)
        )
        self.worktrees = worktrees
        self.github = github
        self.locks = locks if locks is not None else Locks(store)
        self._server_factory = server_factory or self._default_server
        self._sandbox_ready = sandbox_ready or self._default_sandbox_ready
        # the installed OpenCode is checked only for the real server (a given factory
        # brings its own); a wrong version refuses the chat before anything is created
        self._opencode_ready = opencode_ready or (
            self._default_opencode_ready if server_factory is None else (lambda: None)
        )
        self._writer_policy = writer_policy or self._default_writer_policy
        self._verifier = verifier or self._default_verify
        self._push = push or (lambda wt, token: wt.push(token))
        self._clone_url = clone_url or (lambda repo: f"https://github.com/{repo}.git")
        self._clock = clock
        self._host_alive = host_alive or self._default_host_alive
        self._reaper_interval = reaper_interval
        self._lock = threading.RLock()
        self._live: dict[int, _Live] = {}
        self._starting: set[int] = set()
        self._buffers: dict[int, EventBuffer] = {}
        self._secrets: set[str] = set()
        self._owns_proxy = proxy is None
        self.proxy = proxy
        self._prev_on_usage: Callable[[Any], None] | None = None
        if proxy is not None:
            self._hook_proxy(proxy)
        self._stop = threading.Event()
        self._reaper: threading.Thread | None = None
        if recover:
            self.recover()

    # ------------------------------------------------------------------ paths and defaults

    @property
    def home(self) -> Path:
        if self._home is None:
            from foreman_inator import paths

            self._home = paths.home()
        return self._home

    def state_dir(self, session_id: int) -> Path:
        return self.home.joinpath(*STATE_DIR, str(int(session_id)))

    @property
    def recordings_dir(self) -> Path:
        return self.home / "recordings"

    def _db_key(self, session_id: int) -> tuple[str, int]:
        return (str(getattr(self.store, "path", id(self.store))), int(session_id))

    def _default_server(
        self,
        *,
        session_id: int,
        worktree_path: Path,
        config: dict[str, Any],
        state_dir: Path,
        sandbox: Any,
        network: bool,
        extra_time: Callable[[], float],
    ) -> ChatServerLike:
        return oc.ChatServer(
            worktree_path,
            chat_id=session_id,
            config=config,
            state_dir=state_dir,
            shared_dir=self.home / oc.STATE_DIR / "shared",
            opencode_bin=getattr(self.config, "opencode_bin", None),
            turn_timeout=float(getattr(self.config, "writer_timeout_seconds", oc.DEFAULT_TIMEOUT)),
            sandbox=sandbox,
            network=network,
            extra_time=extra_time,
        )

    def _default_opencode_ready(self) -> str | None:
        """Why the configured OpenCode cannot run a chat (not 2.5.x, missing), or None."""
        return oc.version_problem(oc.default_opencode_bin(self.config))

    def _default_sandbox_ready(self) -> str | None:
        """As ``worker_sandbox.sandbox_ready``: None when a launch may go ahead (7g)."""
        if getattr(self.config, "sandbox", "on") != "on":
            return None
        from foreman_inator.runner import sandbox as sb

        try:
            sb.ensure_available(sb.Policy(worktree=self.home, scratch=self.home))
        except sb.SandboxUnavailable as exc:
            return str(exc)
        return None

    def _scratch(self, session_id: int, role: str) -> Path:
        scratch = self.home / "sandbox" / f"chat-{int(session_id)}-{role}"
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
        return scratch

    def _default_writer_policy(self, session_id: int, wt_path: Path) -> Any:
        """The writer's policy (section 7): writes to the worktree and its own scratch,
        no network but the proxy port (``ChatServer`` fills it in from the proxy URL)."""
        from foreman_inator.runner import sandbox as sb

        scratch = self._scratch(session_id, "writer")
        if getattr(self.config, "sandbox", "on") == "off":
            return sb.Policy(worktree=Path(wt_path), scratch=scratch, mode="off")
        return sb.Policy.create(wt_path, scratch, mode="on", network="none")

    def _verify_policy(self, session_id: int, wt_path: Path, repo: str) -> Any:
        from foreman_inator.runner import sandbox as sb

        scratch = self._scratch(session_id, "verify")
        if getattr(self.config, "sandbox", "on") == "off":
            return sb.Policy(worktree=Path(wt_path), scratch=scratch, mode="off")
        network = self.config.sandbox_network_for(repo)
        return sb.Policy.create(wt_path, scratch, mode="on", network=network)

    def _default_verify(self, session: ChatSession, wt: Any) -> VerifyOutcome:
        """The repo's verify command under the verify policy (the repo's network)."""
        from foreman_inator.runner import sandbox as sb
        from foreman_inator.runner import verify as verify_mod

        settings = self.store.get_repo_settings(session.repo)
        cmd = verify_mod.detect(wt.path, override=settings.verify_command if settings else None)
        if cmd is None:
            return VerifyOutcome(None, "no verify command found for this repo")
        try:
            res = verify_mod.run(
                cmd,
                wt.path,
                output_path=self.state_dir(session.id) / "verify.log",
                sandbox=self._verify_policy(session.id, wt.path, session.repo),
            )
        except sb.SandboxUnavailable as exc:
            return VerifyOutcome(False, f"sandbox unavailable: {exc}")
        word = "passed" if res.passed else "FAILED"
        return VerifyOutcome(res.passed, f"{res.command}: {word}", res.output_tail(TAIL_LIMIT))

    def _default_host_alive(self, session_id: int) -> bool:
        """Is a live process hosting this session? Read from its ``host.json``."""
        try:
            info = json.loads((self.state_dir(session_id) / HOST_FILE).read_text())
            pid = int(info["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return False
        if pid == os.getpid():
            with _HOSTED_LOCK:
                return self._db_key(session_id) in _HOSTED
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
