"""``fman run``: build the worker's real collaborators from config and paths (#14, #21).

GitHub clients (one per App installation; several are routed by repo), the store, the
local traces, the spend caps (#18) and the model proxy on 127.0.0.1 (a free port) with
the caps as its spend hook (same store, same ``Spend`` instance the worker asks), the
OpenCode driver and the worktree manager. Before the first tick, one ``opencode serve``
is started and stopped (``warm_up_opencode``) so parallel attempts never race on
OpenCode's first plugin install in the shared state directory. SIGINT and SIGTERM stop
the worker cleanly (exit 0). Logs go to stdout, which the launchd agent writes to
``~/.foreman-inator/logs/``; one line per state change, never tokens, keys or file
contents.
"""

from __future__ import annotations

import logging
import signal
import sys
import time
from pathlib import Path
from typing import Any

from foreman_inator import tracing
from foreman_inator.config import Config
from foreman_inator.db.store import Store
from foreman_inator.runner.worktree import WorktreeManager
from foreman_inator.spend import Spend
from foreman_inator.worker import Worker
from foreman_inator.worker_opencode import OPENCODE_RECHECK_SECONDS

log = logging.getLogger("foreman_inator.worker")


class _RoutedGitHub:
    """Several App installations: send each call to the client of the repo's installation."""

    def __init__(self, clients: dict[str, Any], default: Any) -> None:
        self._clients = clients
        self._default = default

    def token_for(self, repo: str) -> str:
        return self._clients.get(repo, self._default).token()

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            repo = args[0] if args else kwargs.get("repo")
            return getattr(self._clients.get(repo, self._default), name)(*args, **kwargs)

        return call


def build_github(cfg: Config, key_path: Path) -> Any:
    from foreman_inator.github.client import GitHubClient
    from foreman_inator.setup import manifest

    bot = f"{cfg.app_slug}[bot]" if cfg.app_slug else None
    clients = [
        GitHubClient.for_installation(cfg.app_id, key_path, i, bot_login=bot)  # type: ignore[arg-type]
        for i in cfg.installation_ids
    ]
    if len(clients) == 1:
        return clients[0]
    by_repo: dict[str, Any] = {}
    for inst, client in zip(cfg.installation_ids, clients, strict=True):
        for repo in manifest.installation_repos(client.auth.app, inst):
            by_repo[repo] = client
    return _RoutedGitHub(by_repo, clients[0])


def _setup_logging() -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=logging.INFO,
            stream=sys.stdout,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
    for noisy in ("httpx", "httpcore", "uvicorn", "uvicorn.error"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def install_signal_handlers(worker: Worker) -> dict[int, Any]:
    """SIGINT and SIGTERM stop the worker cleanly. Returns the previous handlers."""

    def handler(signum: int, _frame: Any) -> None:
        worker.request_stop(f"signal {signal.Signals(signum).name}")

    old = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        old[sig] = signal.signal(sig, handler)
    return old


def warm_up_opencode(driver: Any, cfg: Config, proxy: Any, *, wrong_version: Any = None) -> bool:
    """Start one ``opencode serve`` in a throwaway directory, open one session, stop it.
    OpenCode installs its plugins into the shared state directory on its first start;
    two first starts at once can race. Never raises: a failure is only logged (the
    first real attempt then reports the problem).

    The session matters: OpenCode writes into the shared config dir
    (``config/opencode/.gitignore``) on its first *session*, not on start. A sandboxed
    attempt (#40) has that dir read-only, so without this every attempt on a fresh
    install failed with ``POST /session: 500`` (seen live 2026-11-23, OpenCode 1.18.7)."""
    import secrets
    import shutil
    import tempfile

    from foreman_inator.runner.opencode import (
        OpenCodeServer,
        OpenCodeSession,
        build_config,
        require_version,
    )

    state = driver.state_root / "attempts" / f"warm-up-{secrets.token_hex(3)}"
    try:
        with tempfile.TemporaryDirectory(prefix="fman-warmup-") as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            server = OpenCodeServer(
                work,
                config=build_config(cfg.models[0], proxy.base_url(0)),
                attempt_dir=state,
                shared_dir=driver.state_root / "shared",
                opencode_bin=driver.opencode_bin,
                startup_timeout=driver.startup_timeout,
                base_env=driver.base_env,
            )
            try:
                url = server.start()
                api = OpenCodeSession(url, directory=work, auth=server.auth)
                try:
                    require_version(api.health().get("version"))  # the running server
                    api.create("foreman-inator warm-up")
                finally:
                    api.close()
            finally:
                server.stop()
        log.info("opencode warm-up done")
        return True
    except Exception as exc:
        log.warning("opencode warm-up failed: %s: %s", type(exc).__name__, exc)
        from foreman_inator.runner.opencode import WrongVersion

        if isinstance(exc, WrongVersion) and wrong_version is not None:
            wrong_version(str(exc))  # the caller pauses the worker (``worker_opencode``)
        return False
    finally:
        shutil.rmtree(state, ignore_errors=True)


def repo_count_warning(cfg: Config) -> str | None:
    """#56: one warning when ``repos`` is larger than ``REPOS_WARN_THRESHOLD`` (setup once
    wrote every repo of an "All repositories" installation), with the request estimate."""
    from foreman_inator import config as config_mod

    n = len(cfg.repos)
    if n <= config_mod.REPOS_WARN_THRESHOLD:
        return None
    per_hour = config_mod.listing_requests_per_hour(n, cfg.poll_interval_seconds)
    return (
        f"config.toml lists {n} repos (more than {config_mod.REPOS_WARN_THRESHOLD}): about"
        f" {per_hour:,} GitHub requests an hour for the issue listings alone (one per repo"
        f" every {cfg.poll_interval_seconds}s; an installation's limit starts at 5,000 an"
        " hour). Check the list with `fman repo list`, take repos out with `fman repo"
        " remove OWNER/NAME` (the running worker picks the change up on its next poll)"
    )


def build_proxy_and_driver(cfg: Config, store: Store, spend: Spend) -> tuple[Any, Any]:
    """The worker's started model proxy and its OpenCode driver. The embedding model
    (#23) is served next to the writers but is never a rung. #34: one process-wide cap
    (``max_local_inference``) on local-model calls, shared across processes (lock files
    under the foreman home); the driver adds the attempt's time
    queued for a slot to its writer timeout (``extra_time=proxy.queue_wait``)."""
    from foreman_inator.proxy.server import ModelProxy, shared_local_slots
    from foreman_inator.runner.opencode import OpenCodeDriver

    slots = shared_local_slots(cfg.max_local_inference)  # shared with `fman experiment run`
    proxy = ModelProxy(
        cfg.proxy_models(), store=store, spend_hook=spend.hook, local_slots=slots
    ).start()
    return proxy, OpenCodeDriver(opencode_bin=cfg.opencode_bin, extra_time=proxy.queue_wait)


def wait_for_opencode(
    cfg: Config,
    *,
    once: bool = False,
    sleep: Any = time.sleep,
    problem_of: Any = None,
    reload: Any = None,
) -> Config | None:
    """Hold the worker until the configured OpenCode is 2.5.x (``opencode_bin``), saying
    once, clearly, what is wrong, instead of starting attempts that would each fail the
    driver's version check and flag ticket after ticket. Looks again every
    ``OPENCODE_RECHECK_SECONDS``, re-reading config.toml first (``reload``: a changed
    ``opencode_bin`` applies without a restart; a config that cannot be read keeps the
    one in hand). Returns the config to run with, or None: ``once`` (``fman run
    --once``) reports and returns at once. A wrong version found later pauses the
    running worker the same way (``worker_opencode``)."""
    from foreman_inator.runner.opencode import default_opencode_bin, version_problem

    check = problem_of or version_problem
    said = None
    while True:
        exe = default_opencode_bin(cfg)
        problem = check(exe)
        if problem is None:
            if said is not None:
                log.info("OpenCode is now %s: starting work", exe)
            return cfg
        if problem != said:
            log.error("worker paused, no attempts will start: %s", problem)
            said = problem
        if once:
            return None
        sleep(OPENCODE_RECHECK_SECONDS)
        if reload is not None:
            try:
                cfg = reload()
            except Exception as exc:  # a half-written config.toml: keep the one in hand
                log.warning("config.toml not re-read while paused: %s", exc)


def run_worker(*, once: bool = False) -> int:
    """``fman run``: build the real collaborators and work until stopped. Exit code."""
    from foreman_inator import config as config_mod
    from foreman_inator import paths
    from foreman_inator import plugins as plugins_mod
    from foreman_inator.runner.worktree import GitIdentity
    from foreman_inator.worker import ollama_watch_for

    _setup_logging()
    cfg = config_mod.load()
    from foreman_inator.runner import check_slot

    check_slot.install_shared()  # one check run at a time, shared with experiment runs
    too_many = repo_count_warning(cfg)
    if too_many:
        log.warning(too_many)
    for line in plugins_mod.startup_lines(plugins_mod.load_plugins()):  # #45
        log.info("%s", line)
    key_path = paths.app_key_path()
    if cfg.app_id is None or not cfg.installation_ids or not key_path.exists():
        log.error("no GitHub App configured or installed: run `fman setup` first")
        return 1
    if not cfg.repos:
        log.warning("config.toml lists no repos; nothing to poll")
    if not cfg.allowed_users:
        log.warning("allowed_users is empty: no label will start work")
    store = Store(paths.db_path())
    tracing.init(traces_dir=paths.traces_dir())
    api = build_github(cfg, key_path)
    bot = f"{cfg.app_slug}[bot]" if cfg.app_slug else "foreman-inator[bot]"
    spend = Spend(
        store,
        cfg,
        attempt_budget_usd=cfg.attempt_budget_usd,
        attempt_max_input_tokens_cloud=cfg.attempt_max_input_tokens_cloud,
        attempt_max_input_tokens_local=cfg.attempt_max_input_tokens_local,
        chat_monthly_usd=cfg.spend_caps.chat_monthly_usd,
        chat_turn_budget_usd=cfg.chat_turn_budget,
    )
    ready = wait_for_opencode(cfg, once=once, reload=config_mod.load)
    if ready is None:
        return 1
    cfg = ready
    proxy, driver = build_proxy_and_driver(cfg, store, spend)
    wrong: list[str] = []
    if not once:
        warm_up_opencode(driver, cfg, proxy, wrong_version=wrong.append)
    worker = Worker(
        api=api,
        store=store,
        config=cfg,
        worktrees=WorktreeManager(
            paths.worktrees_dir(),
            identity=GitIdentity(bot, f"{bot}@users.noreply.github.com"),
        ),
        driver=driver,
        proxy=proxy,
        spend=spend,
        recordings_dir=paths.recordings_dir(),
        traces_dir=paths.traces_dir(),
        ollama_watch=ollama_watch_for(cfg),  # #52
    )
    worker.watch_config(paths.config_path())  # #73 (GH #62): reload on change
    for problem in wrong:  # the warm-up's server was not 2.5.x: hold work, re-check later
        worker.pause_for_opencode(problem)
    old = install_signal_handlers(worker)
    try:
        worker.recover()
        if once:
            worker.run_once()
            worker.drain_background(timeout=120.0)  # labels and shadows of this pass
        else:
            worker.serve_forever()
    finally:
        worker.shutdown()
        proxy.stop()
        store.close()
        for sig, h in old.items():
            signal.signal(sig, h)
        log.info("worker stopped")
    return 0


__all__ = [
    "build_github",
    "build_proxy_and_driver",
    "install_signal_handlers",
    "repo_count_warning",
    "run_worker",
    "warm_up_opencode",
]
