"""``SerialMirror`` takes the repo lock before the mirror lock, on every path.

Seen live (2026-12-12): ``replay_onto_base`` had no override, so a rebase held the mirror
lock and waited for the repo lock while a starting attempt held the repo lock and waited
for the mirror lock. The worker did nothing until the mirror lock's 30-minute timeout.
"""

from __future__ import annotations

import inspect
import threading
from pathlib import Path

import pytest

from foreman_inator.runner.worktree import RepoMirror, _locked
from foreman_inator.worker_queue import SerialMirror

#: ``RepoMirror`` methods that run under the mirror lock (``worktree._locked``).
LOCKED = sorted(
    name
    for name, fn in vars(RepoMirror).items()
    if inspect.isfunction(fn) and fn.__code__ is _locked(lambda self: None).__code__
)


class _Reached(Exception):
    pass


def test_the_locked_methods_are_found() -> None:
    assert {"create", "replay_onto_base", "create_chat", "_remove_path"} <= set(LOCKED)


@pytest.mark.parametrize("name", LOCKED)
def test_the_repo_lock_is_held_when_the_mirror_lock_is_taken(name: str, tmp_path: Path) -> None:
    serial = threading.RLock()
    m = SerialMirror(tmp_path, "me/toy", "https://github.com/me/toy.git", serial=serial)
    owned: list[bool] = []

    class Probe:
        def held(self):
            owned.append(serial._is_owned())  # type: ignore[attr-defined]
            raise _Reached

    m.lock = Probe()  # type: ignore[assignment]
    method = getattr(m, name)
    required = [
        p
        for p in inspect.signature(method).parameters.values()
        if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    ]
    with pytest.raises(_Reached):
        method(*[None] * len(required))
    assert owned == [True], f"{name} takes the mirror lock without the repo lock"
    assert not serial._is_owned()  # type: ignore[attr-defined]  # and lets it go
