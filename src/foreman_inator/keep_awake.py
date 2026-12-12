"""Keep the Mac awake while an attempt runs.

Seen live (2026-12-12): the Mac idle-slept with attempts running, so the worker only
ran in the short wakes macOS takes by itself. Attempts bounded at 45 minutes took 4 to 7
hours, and model replies cut off by the sleep failed sessions ("Timed out waiting for
response data").

``KeepAwake.hold()`` keeps one ``caffeinate -i -s -w <worker pid>`` alive while at least
one caller holds it: ``-i`` stops idle sleep, ``-s`` stops system sleep on AC power, and
``-w`` ends caffeinate with the worker, so a crashed worker never keeps the Mac awake.
(``man caffeinate``, macOS 15.) It cannot stop the sleep macOS forces when the lid is
closed on battery. Off macOS, or with no ``caffeinate``, it does nothing.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

log = logging.getLogger(__name__)


def caffeinate_command() -> list[str] | None:
    """The command that keeps this Mac awake for as long as this process lives; None
    where there is none (not macOS, or ``caffeinate`` missing)."""
    if sys.platform != "darwin":
        return None
    path = shutil.which("caffeinate")
    if path is None:
        return None
    return [path, "-i", "-s", "-w", str(os.getpid())]


class KeepAwake:
    """Counts holders; the keep-awake process runs while there is at least one."""

    def __init__(
        self,
        command: Callable[[], Sequence[str] | None] = caffeinate_command,
        spawn: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self._command = command
        self._spawn = spawn
        self._lock = threading.Lock()
        self._holders = 0
        self._proc: Any = None

    @property
    def active(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    @contextmanager
    def hold(self, enabled: bool = True) -> Iterator[None]:
        """Keep the machine awake for the body. Never raises for its own failures: an
        attempt runs whether or not the keep-awake could start."""
        if not enabled:
            yield
            return
        self._acquire()
        try:
            yield
        finally:
            self._release()

    def _acquire(self) -> None:
        with self._lock:
            self._holders += 1
            if self._proc is not None and self._proc.poll() is None:
                return
            try:
                cmd = self._command()
                if cmd is None:
                    return
                self._proc = self._spawn(
                    list(cmd),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                log.info("keeping the Mac awake while attempts run")
            except Exception as exc:
                self._proc = None
                log.warning("could not keep the Mac awake: %s", exc)

    def _release(self) -> None:
        with self._lock:
            self._holders = max(0, self._holders - 1)
            if self._holders or self._proc is None:
                return
            proc, self._proc = self._proc, None
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception as exc:
            log.warning("could not stop the keep-awake process: %s", exc)
        else:
            log.info("no attempt is running; the Mac may sleep again")


#: One for the process: the worker's parallel attempts share one caffeinate.
SHARED = KeepAwake()
