"""OpenCode 2.5.x only: ``fman setup`` reports any other version as MISSING with the
install command, and the driver refuses it at start with the same advice."""

from __future__ import annotations

import pytest

from foreman_inator.runner import opencode as oc
from foreman_inator.setup.deps import check_opencode, format_report


def _check(version_out: str, **kw):
    return check_opencode(run=lambda argv: version_out, which=lambda name: f"/opt/bin/{name}", **kw)


def test_the_supported_line_passes():
    assert oc.OPENCODE_LINE == "2.5"
    for out in ("opencode v2.5.0\n", "v2.5.1\n", "2.5.9\n"):
        c = _check(out)
        assert c.ok, out
        assert "[ok ] opencode" in format_report([c])


def test_any_other_version_is_missing_with_the_install_command():
    for out in ("1.18.7\n", "1.19.6\n", "opencode v2.4.6\n", "v2.6.0\n", "dev build\n"):
        c = _check(out)
        assert not c.ok, out
        assert "2.5.x" in c.detail and "opencode-v2" in (c.fix or "")
        report = format_report([c])
        assert "[MISSING] opencode" in report and "run: brew install" in report


def test_missing_opencode_is_missing():
    c = check_opencode(run=lambda argv: "", which=lambda name: None)
    assert not c.ok and "not found" in c.detail


def test_one_configured_binary_for_setup_the_worker_chats_and_status():
    """``opencode_bin`` in config.toml is the one source: ``fman setup``'s check, the
    driver, the chat server and ``fman status`` all run it (launchd's worker reads the
    same config, so it cannot disagree with a shell)."""
    from types import SimpleNamespace

    from foreman_inator import config as config_mod

    cfg = SimpleNamespace(opencode_bin="/side/by/side/opencode")
    asked: list[str] = []
    c = check_opencode(
        run=lambda argv: asked.append(argv[0]) or "v2.5.0", which=lambda name: name, cfg=cfg
    )
    assert c.ok and asked == ["/side/by/side/opencode"] and "/side/by/side/opencode" in c.detail
    assert oc.default_opencode_bin(cfg) == "/side/by/side/opencode"
    assert oc.default_opencode_bin(None) == "opencode"
    loaded = config_mod.from_dict({**config_mod.to_dict(config_mod.Config()),
                                   "opencode_bin": "/x/opencode"})  # fmt: skip
    assert loaded.opencode_bin == "/x/opencode"
    assert config_mod.to_dict(loaded)["opencode_bin"] == "/x/opencode"


def test_a_wrong_opencode_pauses_the_worker_with_one_message(caplog):
    """No attempt starts (and no ticket is flagged) while the configured OpenCode is not
    2.5.x: one clear log line, then a re-check every few minutes until it is."""
    from types import SimpleNamespace

    from foreman_inator.worker_run import wait_for_opencode

    answers = iter(["opencode: OpenCode 1.18.7 found, 2.5.x needed."] * 3 + [None])
    slept: list[float] = []
    with caplog.at_level("INFO", logger="foreman_inator.worker_run"):
        ok = wait_for_opencode(
            SimpleNamespace(opencode_bin=None), sleep=slept.append,
            problem_of=lambda exe: next(answers),
        )  # fmt: skip
    assert ok is not None and len(slept) == 3
    paused = [r for r in caplog.records if "worker paused" in r.getMessage()]
    assert len(paused) == 1 and "1.18.7" in paused[0].getMessage()
    once = wait_for_opencode(
        SimpleNamespace(opencode_bin=None), once=True, sleep=slept.append,
        problem_of=lambda exe: "wrong",
    )  # fmt: skip
    assert once is None and len(slept) == 3


def test_a_paused_worker_rereads_opencode_bin_from_the_config():
    """A config.toml edit pointing ``opencode_bin`` at a 2.5.x binary ends the pause
    without a restart, and that config is the one the worker then runs with."""
    from types import SimpleNamespace

    from foreman_inator.worker_run import wait_for_opencode

    configs = iter([RuntimeError("half-written"), SimpleNamespace(opencode_bin="/new/oc")])

    def reload():
        c = next(configs)
        if isinstance(c, Exception):
            raise c
        return c

    good = {"/new/oc"}
    got = wait_for_opencode(
        SimpleNamespace(opencode_bin="/old/oc"), sleep=lambda s: None, reload=reload,
        problem_of=lambda exe: None if exe in good else f"{exe}: OpenCode 1.18.7 found",
    )  # fmt: skip
    assert got is not None and got.opencode_bin == "/new/oc"


def test_the_driver_refuses_another_version_at_start():
    oc.require_version("2.5.0")
    oc.require_version("v2.5.1")
    for bad in ("1.18.7", "2.4.6", "2.6.0", None):
        with pytest.raises(oc.OpenCodeError, match=r"found, 2\.5\.x needed.*opencode-v2"):
            oc.require_version(bad)


def test_opencode_bin_is_validated(tmp_path):
    """Absolute, an existing regular file, executable; a path with spaces works (no shell)."""
    import pytest

    from foreman_inator import config as config_mod

    with pytest.raises(config_mod.ConfigError, match="absolute"):
        config_mod.from_dict({**config_mod.to_dict(config_mod.Config()), "opencode_bin": "oc"})
    assert "absolute" in oc.version_problem("bin/opencode")
    assert "not an existing file" in oc.version_problem(str(tmp_path / "missing"))
    assert "not an existing file" in oc.version_problem(str(tmp_path))  # a directory
    plain = tmp_path / "plain"
    plain.write_text("x")
    assert "not executable" in oc.version_problem(str(plain))
    spaced = tmp_path / "with space" / "opencode"
    spaced.parent.mkdir()
    spaced.write_text("#!/bin/sh\necho 'opencode v2.5.0'\n")
    spaced.chmod(0o755)
    assert oc.version_problem(str(spaced)) is None
    old = tmp_path / "old-opencode"
    old.write_text("#!/bin/sh\necho 1.18.7\n")
    old.chmod(0o755)
    assert "OpenCode 1.18.7 found, 2.5.x needed" in oc.version_problem(str(old))


def test_fman_status_shows_the_binary_and_says_when_it_is_wrong(tmp_path):
    from types import SimpleNamespace

    from foreman_inator.cli import opencode_line

    good = tmp_path / "opencode"
    good.write_text("#!/bin/sh\necho 'opencode v2.5.0'\n")
    good.chmod(0o755)
    assert opencode_line(SimpleNamespace(opencode_bin=str(good))) == f"OpenCode: {good} 2.5.0"
    good.write_text("#!/bin/sh\necho 1.18.7\n")
    line = opencode_line(SimpleNamespace(opencode_bin=str(good)))
    assert line.startswith("!!! OpenCode:") and "OpenCode 1.18.7 found, 2.5.x needed" in line
    assert "worker paused" in line


def test_an_experiment_run_refuses_a_wrong_opencode(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import pytest

    from foreman_inator import worker_experiments as wx

    old = tmp_path / "opencode"
    old.write_text("#!/bin/sh\necho 1.18.7\n")
    old.chmod(0o755)
    with pytest.raises(wx.ExperimentError, match="not running: .*1.18.7 found, 2.5.x needed"):
        wx._require_opencode(SimpleNamespace(opencode_bin=str(old)))
