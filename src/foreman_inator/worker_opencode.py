"""The worker pauses while the configured OpenCode is not 2.5.x: ``OpenCodeVersionSteps``
is mixed into ``Worker``.

A wrong version found at any time (at start in ``worker_run.wait_for_opencode``, by the
warm-up, by an attempt whose server turned out to be another version, or after
config.toml's ``opencode_bin`` changed) pauses the worker the same way: one log line, no
new jobs, the attempt that found it set aside (not counted against a model, no ticket
flagged), and a re-check every ``OPENCODE_RECHECK_SECONDS`` of the binary the config
names now. Work starts again as soon as it is 2.5.x.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("foreman_inator.worker")

#: How often a worker waiting for the right OpenCode looks again.
OPENCODE_RECHECK_SECONDS = 300.0


def opencode_problem(cfg: Any) -> str | None:
    """Why ``cfg``'s OpenCode (``opencode_bin``) cannot run attempts, or None."""
    from foreman_inator.runner.opencode import default_opencode_bin, version_problem

    return version_problem(default_opencode_bin(cfg))


class OpenCodeVersionSteps:
    config: Any
    driver: Any
    clock: Any
    _opencode_pause: str | None = None
    _opencode_recheck_at: float = 0.0

    def pause_for_opencode(self, problem: str) -> None:
        """Hold every new job until the OpenCode is right; said once per problem."""
        if problem != self._opencode_pause:
            log.error("worker paused, no attempts will start: %s", problem)
        self._opencode_pause = problem
        self._opencode_recheck_at = self.clock() + OPENCODE_RECHECK_SECONDS

    def opencode_paused(self) -> bool:
        """True while paused; re-checks the binary the config names now when it is time."""
        if self._opencode_pause is None:
            return False
        if self.clock() < self._opencode_recheck_at:
            return True
        problem = opencode_problem(self.config)
        if problem is not None:
            self.pause_for_opencode(problem)
            return True
        log.info("OpenCode is now right (%s): starting work", self._opencode_bin_now())
        self._opencode_pause = None
        return False

    def opencode_config_changed(self) -> None:
        """config.toml's ``opencode_bin`` changed: the next attempt runs the new binary,
        checked now (a wrong one pauses the worker, a right one ends a pause)."""
        self._use_configured_opencode()
        problem = opencode_problem(self.config)
        if problem is not None:
            self.pause_for_opencode(problem)
        elif self._opencode_pause is not None:
            self._opencode_recheck_at = 0.0  # the next dispatch resumes

    def _opencode_bin_now(self) -> str:
        from foreman_inator.runner.opencode import default_opencode_bin

        return default_opencode_bin(self.config)

    def _use_configured_opencode(self) -> None:
        driver = getattr(self, "driver", None)
        if driver is not None and hasattr(driver, "opencode_bin"):
            driver.opencode_bin = self._opencode_bin_now()
