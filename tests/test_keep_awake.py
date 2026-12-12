"""The Mac is kept awake while an attempt runs (``keep_awake``), and only then."""

from __future__ import annotations

import dataclasses
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from fakes.worker_env import Env, passing
from foreman_inator import keep_awake
from foreman_inator.config import Config, ConfigError, from_dict, to_dict
from foreman_inator.keep_awake import KeepAwake


@pytest.fixture
def env(tmp_path: Path):
    e = Env(tmp_path)
    yield e
    e.close()


class FakeProc:
    def __init__(self, cmd: list[str], **kw: object) -> None:
        self.cmd, self.kw, self.alive = cmd, kw, True

    def poll(self) -> int | None:
        return None if self.alive else 0

    def terminate(self) -> None:
        self.alive = False

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _fake() -> tuple[KeepAwake, list[FakeProc]]:
    started: list[FakeProc] = []

    def spawn(cmd: list[str], **kw: object) -> FakeProc:
        started.append(FakeProc(cmd, **kw))
        return started[-1]

    return KeepAwake(command=lambda: ["caffeinate", "-i"], spawn=spawn), started


def test_one_process_runs_while_anyone_holds_and_stops_with_the_last() -> None:
    ka, started = _fake()
    assert not ka.active and not started
    with ka.hold():
        assert ka.active and len(started) == 1
        with ka.hold():  # a second parallel attempt shares it
            assert len(started) == 1
        assert ka.active and started[0].alive  # the first attempt still runs
    assert not ka.active and not started[0].alive
    with ka.hold():  # started again for the next attempt
        assert len(started) == 2 and started[1].alive
    assert not started[1].alive


def test_it_is_released_when_the_body_raises() -> None:
    ka, started = _fake()
    with pytest.raises(RuntimeError), ka.hold():
        raise RuntimeError("attempt blew up")
    assert not ka.active and not started[0].alive


def test_disabled_or_unavailable_runs_the_body_and_starts_nothing() -> None:
    ka, started = _fake()
    with ka.hold(False):
        assert not ka.active
    assert not started
    none = KeepAwake(command=lambda: None, spawn=lambda *a, **k: pytest.fail("spawned"))
    with none.hold():
        assert not none.active

    def broken(*a: object, **k: object) -> None:
        raise OSError("no caffeinate")

    failing = KeepAwake(command=lambda: ["caffeinate"], spawn=broken)
    ran = []
    with failing.hold():  # the attempt still runs
        ran.append(1)
    assert ran and not failing.active


def test_a_process_that_died_is_started_again_by_the_next_holder() -> None:
    ka, started = _fake()
    with ka.hold():
        started[0].alive = False  # killed from outside
        with ka.hold():
            assert len(started) == 2 and ka.active


def test_parallel_holders_start_exactly_one_process() -> None:
    ka, started = _fake()
    inside, go = threading.Barrier(5), threading.Event()

    def attempt() -> None:
        with ka.hold():
            inside.wait(timeout=5)
            go.wait(timeout=5)

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    for t in threads:
        t.start()
    inside.wait(timeout=5)
    assert len(started) == 1 and ka.active
    go.set()
    for t in threads:
        t.join(timeout=5)
    assert not ka.active


def test_the_command_ties_caffeinate_to_this_process(monkeypatch) -> None:
    import os

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(keep_awake.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert keep_awake.caffeinate_command() == [
        "/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())
    ]  # fmt: skip
    monkeypatch.setattr(keep_awake.shutil, "which", lambda name: None)
    assert keep_awake.caffeinate_command() is None
    monkeypatch.setattr(keep_awake.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(sys, "platform", "linux")
    assert keep_awake.caffeinate_command() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="caffeinate is macOS only")
def test_the_real_caffeinate_accepts_the_command() -> None:
    cmd = keep_awake.caffeinate_command()
    if cmd is None:
        pytest.skip("no caffeinate on this Mac")
    # Under the worker's sandbox caffeinate cannot reach the power service and exits at
    # once, whatever its flags (seen in a ticket's checks, 2026-12-12): with the plainest
    # command failing too, this place cannot tell a bad flag from that.
    plain = subprocess.Popen([cmd[0], "-i"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        plain.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    else:
        pytest.skip("caffeinate cannot hold an assertion here (sandboxed)")
    finally:
        plain.kill()
        plain.wait(timeout=5)
    ka = KeepAwake()
    with ka.hold():
        assert ka.active  # it did not exit on a bad flag
        proc = ka._proc
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=0.5)
    assert proc.poll() is not None


def test_the_worker_holds_it_for_an_attempt_and_releases_it(env: Env, monkeypatch) -> None:
    ka, started = _fake()
    monkeypatch.setattr(keep_awake, "SHARED", ka)
    during: list[bool] = []
    real = type(env.worker)._attempt_job

    def spy(self, job, cancel):
        during.append(ka.active)
        return real(self, job, cancel)

    monkeypatch.setattr(type(env.worker), "_attempt_job", spy)
    n = env.label()
    env.once(passing(model_call=False))
    assert env.attempts(n) and during and all(during)
    assert len(started) >= 1 and not ka.active  # released once nothing runs


def test_keep_awake_false_in_the_config_turns_it_off(env: Env, monkeypatch) -> None:
    ka, started = _fake()
    monkeypatch.setattr(keep_awake, "SHARED", ka)
    env.worker.config = dataclasses.replace(env.worker.config, keep_awake=False)
    n = env.label()
    env.once(passing(model_call=False))
    assert env.attempts(n) and not started


def test_the_config_key() -> None:
    assert Config().keep_awake is True
    assert from_dict({"keep_awake": False}).keep_awake is False
    assert to_dict(from_dict({"keep_awake": False}))["keep_awake"] is False
    with pytest.raises(ConfigError):
        from_dict({"keep_awake": "no"})
