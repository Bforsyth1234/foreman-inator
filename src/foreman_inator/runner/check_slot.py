"""One check run at a time across repos and processes.

Seen live (2026-11-30): foreman-inator's suite (16 xdist workers, one per core, a 60s
per-test timeout) passes in about 80s on an idle Mac, but took 15 minutes with 34 tests
timing out each time it overlapped a bot-inator attempt's checks. Parallel attempts in
different repos are fine; their heavy test runs at the same moment are not.

``verify.run`` holds the gate around the command it runs (not around the dependency
install), so the worker's verify, the reviewer's checks, chat verify and replays all
take turns. ``max_parallel_per_repo`` and the writers are unaffected.

The gate is an exclusive ``flock`` on ``<foreman home>/run/check-slot.lock``, so the
worker and ``fman experiment run`` share it, and the OS releases it when a process dies.
BSD ``flock`` locks belong to the open file, so two threads of one process also exclude
each other. A thread that already holds the gate may take it again (nested runs).

It is off until a process installs one (``set_gate``): the worker and experiment runs
do; tests and one-off commands run unthrottled.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path

POLL_S = 0.25  # how often a waiting run retries the lock (and checks for a cancel)
LOCK_NAME = "check-slot.lock"


class Cancelled(Exception):
    """The run was cancelled while it waited for the gate."""


class CheckSlot:
    def __init__(self, lock_path: Path | str):
        self.lock_path = Path(lock_path)
        self._local = threading.local()

    @contextlib.contextmanager
    def hold(self, cancel: threading.Event | None = None) -> Iterator[float]:
        """Hold the gate for the ``with`` body; yields the seconds spent waiting.
        Raises ``Cancelled`` if ``cancel`` is set before the gate is free."""
        depth = getattr(self._local, "depth", 0)
        if depth:
            self._local.depth = depth + 1
            try:
                yield 0.0
            finally:
                self._local.depth -= 1
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        start = time.monotonic()
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if cancel is not None and cancel.wait(POLL_S):
                        raise Cancelled from None
                    if cancel is None:
                        time.sleep(POLL_S)
            waited = time.monotonic() - start
            self._local.depth = 1
            try:
                yield waited
            finally:
                self._local.depth = 0
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


_gate: CheckSlot | None = None


def gate() -> CheckSlot | None:
    return _gate


def set_gate(g: CheckSlot | None) -> CheckSlot | None:
    """Install (or, with None, remove) this process's gate. Returns the previous one."""
    global _gate
    old, _gate = _gate, g
    return old


def shared() -> CheckSlot:
    """The gate every foreman-inator process shares (``<home>/run``)."""
    from foreman_inator import paths

    return CheckSlot(paths.run_dir() / LOCK_NAME)


def install_shared() -> CheckSlot:
    """Install the shared gate unless this process already has one."""
    if _gate is None:
        set_gate(shared())
    assert _gate is not None
    return _gate


__all__ = ["Cancelled", "CheckSlot", "gate", "install_shared", "set_gate", "shared"]
