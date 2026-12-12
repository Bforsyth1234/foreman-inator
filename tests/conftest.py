"""Shared fixtures. Every test gets its own FOREMAN_INATOR_HOME under tmp_path."""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def foreman_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point FOREMAN_INATOR_HOME at a fresh dir so no test touches ~/.foreman-inator."""
    home = tmp_path / "foreman-inator-home"
    monkeypatch.setenv("FOREMAN_INATOR_HOME", str(home))
    return home


@pytest.fixture(autouse=True)
def no_check_gate():
    """A test that runs the worker or an experiment installs the shared check gate
    (``runner.check_slot``); drop it afterwards so it never throttles the next test."""
    from foreman_inator.runner import check_slot

    old = check_slot.set_gate(None)
    yield
    check_slot.set_gate(old)


@pytest.fixture(autouse=True)
def no_ollama_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker writes its resource snapshot once per poll (#37), which asks the local
    Ollama what it holds and runs vm_stat/sysctl. Tests never reach a real Ollama (it
    answers "unreachable") and spawn no probe per poll (memory reads "unknown"); tests of
    the snapshot itself pass their own readers."""
    from foreman_inator.resources.memory import MemoryState
    from foreman_inator.resources.ollama import Unreachable
    from foreman_inator.worker_resources import ResourceSteps

    monkeypatch.setattr(
        ResourceSteps, "resources_ollama", staticmethod(lambda host: Unreachable("test"))
    )
    monkeypatch.setattr(
        ResourceSteps,
        "resources_memory",
        staticmethod(lambda: MemoryState(None, None, None, "unknown")),
    )


def pytest_addoption(parser: pytest.Parser, pluginmanager: pytest.PytestPluginManager) -> None:
    """`addopts` in pyproject.toml passes `--numprocesses=auto` (pytest-xdist). With xdist
    disabled (`-p no:xdist`, a serial debugging run) that would be an unknown argument, so
    accept and ignore it here: the run is serial. (`-n 0` is the other serial run.)"""
    if not pluginmanager.has_plugin("xdist"):
        parser.addoption(
            "--numprocesses",
            default=None,
            help="ignored: pytest-xdist is disabled, so tests run serially",
        )


@pytest.fixture(autouse=True)
def no_real_keep_awake(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker attempt holds ``caffeinate`` on macOS (``keep_awake``); no test may keep
    the machine running the suite awake. Tests of it build their own ``KeepAwake``."""
    from foreman_inator import keep_awake

    monkeypatch.setattr(keep_awake, "SHARED", keep_awake.KeepAwake(command=lambda: None))
