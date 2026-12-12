"""``runner.blame``: a failed check run is cleared only by a full run that exits 0.

Real pytest runs where it is cheap (a base tree and a head tree under ``tmp_path``, the
same shape as a scratch worktree at the base and the attempt's worktree); faked runs for
errors, timeouts, cancels and the cache. ``tests/test_worker_verify_blame.py`` runs it
through a whole worker, ``tests/test_reviewer.py`` through the reviewer's check 1.
"""

from __future__ import annotations

import contextlib
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from foreman_inator.runner import blame, verify
from foreman_inator.runner.verify import SetAside, VerifyCommand, VerifyResult, parse_counts

BASE = "b" * 40
PY = sys.executable
SANDBOX = "def test_ps():\n    raise PermissionError('ps')\n"
ENV_ID = "tests/test_env.py::test_ps"


@pytest.fixture(autouse=True)
def _fresh_cache():
    blame.BASE_RUNS.clear()
    yield
    blame.BASE_RUNS.clear()


# --------------------------------------------------------------------------- real pytest


def _tree(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True)
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))
    return root


class Real:
    """Head and base trees, a real Verify at head, and ``judge`` with real runs."""

    def __init__(
        self,
        tmp: Path,
        base: dict[str, str],
        head: dict[str, str],
        *extra: str,
        cache: bool = False,
    ):
        """``cache``: keep pytest's cache plugin (``--ff`` / ``--lf`` need it)."""
        self.tmp = tmp
        self.base = _tree(tmp / "base", base)
        self.head = _tree(tmp / "head", head)
        own = [] if cache else ["-pno:cacheprovider"]
        self.cmd = VerifyCommand.of([PY, "-m", "pytest", *own, *extra], "python")
        self.labels: list[str] = []
        self.vr = verify.run(self.cmd, self.head, output_path=tmp / "head.log", timeout=120)

    def run(self, cmd: VerifyCommand, cwd: Path, label: str) -> VerifyResult:
        self.labels.append(label)
        return verify.run(cmd, cwd, output_path=self.tmp / f"{label}.log", timeout=120)

    @contextlib.contextmanager
    def base_tree(self) -> Iterator[Path]:
        yield self.base

    def judge(self, changed: tuple[str, ...] = ("src/app.py",)) -> blame.Verdict | None:
        """``changed``: the change's files (by default a source file no test lives in)."""
        return blame.judge(
            self.vr,
            self.cmd,
            worktree=self.head,
            base_sha=BASE,
            repo="acme/widgets",
            run=self.run,
            base_tree=self.base_tree,
            changed_files=changed,
        )


OK_A = {"tests/test_a.py": "def test_a():\n    assert True\n"}


def test_base_only_failure_is_cleared_by_a_confirmation_run(tmp_path):
    env = {"tests/test_env.py": SANDBOX}
    r = Real(tmp_path, {**env, **OK_A}, {**env, **OK_A, "tests/test_b.py": "def test_b(): pass\n"})
    v = r.judge()
    assert v.cleared
    assert v.set_aside == (SetAside(ENV_ID, blame.AT_BASE),)
    assert r.labels == ["base", "confirm"]
    confirm = (tmp_path / "confirm.log").read_text()
    assert f"--deselect={ENV_ID}" in confirm.splitlines()[0]
    assert f"{ENV_ID}: {blame.AT_BASE}" in v.report()


# An existing test that fails once at the change (while a marker file is there), then
# passes; at the base it passes.
ONCE_TEST = {
    "tests/test_once.py": (
        "from pathlib import Path\n"
        "def test_once():\n"
        "    p = Path(__file__).with_name('.flake')\n"
        "    if p.exists():\n"
        "        p.unlink()\n"
        "        raise AssertionError('first time')\n"
    )
}
ONCE_ID = "tests/test_once.py::test_once"


def test_failure_that_does_not_recur_is_cleared_by_the_full_rerun(tmp_path):
    r = Real(tmp_path, {**OK_A, **ONCE_TEST}, {**OK_A, **ONCE_TEST, "tests/.flake": "x"})
    assert r.vr.exit_code == 1
    v = r.judge()
    assert v.cleared
    assert v.set_aside == (SetAside(ONCE_ID, blame.ONCE),)
    assert r.labels == ["base", "confirm"]


@pytest.mark.parametrize(
    "changed", [("conftest.py",), ("pyproject.toml",), ("sub/pytest.ini",), ("tests/test_once.py",)]
)
def test_failure_that_does_not_recur_is_charged_when_the_change_touched_config(tmp_path, changed):
    r = Real(tmp_path, {**OK_A, **ONCE_TEST}, {**OK_A, **ONCE_TEST, "tests/.flake": "x"})
    v = r.judge(changed)
    assert not v.cleared
    assert r.labels == ["base"]  # no confirmation run could clear it
    assert v.charged[0].startswith(ONCE_ID)


def test_failure_that_does_not_recur_is_charged_when_the_files_are_unknown(tmp_path):
    r = Real(tmp_path, {**OK_A, **ONCE_TEST}, {**OK_A, **ONCE_TEST, "tests/.flake": "x"})
    v = blame.judge(
        r.vr, r.cmd, worktree=r.head, base_sha=BASE, repo="r", run=r.run, base_tree=r.base_tree
    )
    assert not v.cleared and "not known" in v.notes[0]


def test_xdist_output_parses(tmp_path):
    pytest.importorskip("xdist")
    env = {"tests/test_env.py": SANDBOX}
    r = Real(tmp_path, {**env, **OK_A}, {**env, **OK_A}, "-n", "2")
    assert "gw" in r.vr.output_tail()  # really ran under xdist workers
    named = blame.PYTEST.failures(r.vr.output_tail(), r.vr.tests_failed)
    assert named == [(ENV_ID, "PermissionError: ps")]
    assert r.judge() is None  # "-n 2": a separate option value, so not extendable
    r2 = Real(tmp_path / "x", {**env, **OK_A}, {**env, **OK_A}, "-n2")
    assert r2.judge().cleared


def test_collection_error_is_not_judged(tmp_path):
    # finding 1: exit 2, "1 error", no node id
    env = {"tests/test_env.py": SANDBOX}
    head = {**env, "tests/test_a.py": "import nonexistent_module\ndef test_a(): pass\n"}
    r = Real(tmp_path, {**env, **OK_A}, head)
    assert r.judge() is None
    assert r.labels == []


@pytest.mark.parametrize(
    "extra", [("-x",), ("-qx",), ("--maxfail=1",), ("--exitfirst",), ("--maxfail=5",)]
)
def test_commands_that_stop_early_are_not_judged(tmp_path, extra):
    # finding 3: the change's own broken test may never have run
    env = {"tests/test_0env.py": SANDBOX}
    base = {**env, "tests/test_b.py": "def test_b():\n    assert True\n"}
    head = {**env, "tests/test_b.py": "def test_b():\n    assert False\n"}
    r = Real(tmp_path, base, head, *extra)
    assert r.judge() is None
    assert r.labels == []


@pytest.mark.parametrize(
    "ini",
    [
        {"pytest.ini": "[pytest]\naddopts = -q -x\n"},
        # one failure under --maxfail=5 prints no "stopping after": only the config says
        {"pytest.ini": "[pytest]\naddopts = --maxfail=5\n"},
        {"pyproject.toml": '[tool.pytest.ini_options]\naddopts = ["-q", "--maxfail=5"]\n'},
        {"setup.cfg": "[tool:pytest]\naddopts = --maxfail 5\n"},
        # order-changing options: the confirmation would be a different run
        {"pytest.ini": "[pytest]\naddopts = --ff\n"},
        {"pytest.ini": "[pytest]\naddopts = --lf\n"},
        {"tox.ini": "[pytest]\naddopts = --stepwise\n"},
        {"pyproject.toml": '[tool.pytest]\naddopts = ["--new-first"]\n'},
        {"pytest.toml": '[pytest]\naddopts = ["--failed-first"]\n'},
        {".pytest.toml": '[pytest]\naddopts = ["--last-failed"]\n'},
    ],
)
def test_addopts_that_stop_early_are_not_judged(tmp_path, ini):
    env = {"tests/test_0env.py": SANDBOX}
    base = {**env, **ini, "tests/test_b.py": "def test_b():\n    assert True\n"}
    head = {**env, **ini, "tests/test_b.py": "def test_b():\n    assert False\n"}
    r = Real(tmp_path, base, head, cache=True)
    if "stepwise" not in str(ini):  # --stepwise interrupts the run itself
        assert r.vr.exit_code == 1  # a plain test failure: only the config stops judging
    assert r.judge() is None
    assert r.labels == []


@pytest.mark.parametrize("extra", [("--ff",), ("--lf",), ("--sw",), ("--new-first",)])
def test_order_changing_commands_are_not_judged(tmp_path, extra):
    env = {"tests/test_env.py": SANDBOX}
    r = Real(tmp_path, {**env, **OK_A}, {**env, **OK_A}, *extra, cache=True)
    if extra != ("--sw",):  # --sw interrupts the run itself
        assert r.vr.exit_code == 1  # a plain test failure: only the option stops judging
    assert r.judge() is None and r.labels == []


def test_pytest_addopts_in_the_environment_is_not_judged(tmp_path, monkeypatch):
    env = {"tests/test_env.py": SANDBOX}
    r = Real(tmp_path, {**env, **OK_A}, {**env, **OK_A})
    monkeypatch.setenv("PYTEST_ADDOPTS", "-q")
    assert r.judge() is None and r.labels == []


def test_report_options_with_x_in_their_value_are_judged(tmp_path):
    env = {"tests/test_env.py": SANDBOX}
    r = Real(tmp_path, {**env, **OK_A}, {**env, **OK_A}, "-rfExXs", "-pno:xdist")
    assert r.judge().cleared


# --deselect matches node-id prefixes: leaving out the base's failing test must not also
# leave out the change's broken one.
OTHER = {"tests/test_other.py": "def test_ok():\n    assert True\n"}
PREFIX_CASES = {
    "same-prefix": (
        "def test_ps():\n    raise PermissionError('ps')\ndef test_ps_tree():\n    assert True\n",
        "def test_ps():\n    raise PermissionError('ps')\n"
        "def test_ps_tree():\n    assert False, 'broken'\n",
    ),
    "new-prefixed-test": (
        "def test_ps():\n    raise PermissionError('ps')\n",
        "def test_ps():\n    raise PermissionError('ps')\n"
        "def test_ps_new_feature():\n    assert False, 'new'\n",
    ),
    "class": (
        "class TestA:\n    def test_x(self):\n        raise PermissionError('ps')\n"
        "    def test_x2(self):\n        assert True\n",
        "class TestA:\n    def test_x(self):\n        raise PermissionError('ps')\n"
        "    def test_x2(self):\n        assert False\n",
    ),
}


@pytest.mark.parametrize("case", sorted(PREFIX_CASES))
def test_prefix_deselect_does_not_hide_the_change_failure(tmp_path, case):
    base, head = PREFIX_CASES[case]
    r = Real(tmp_path, {**OTHER, "tests/test_p.py": base}, {**OTHER, "tests/test_p.py": head})
    v = r.judge()
    assert r.labels == ["base"]  # refused before any confirmation run
    assert not v.cleared
    assert any("would also leave out" in n for n in v.notes)


def test_collection_that_grows_between_runs_cannot_offset_the_counts(tmp_path):
    # r3b: under xdist the confirmation's counts can add up by accident (a parametrized
    # test over files another test creates gains a case while the prefix drops one).
    pytest.importorskip("xdist")
    gen = (
        "import pathlib, pytest\nD = pathlib.Path(__file__).parent / 'cases'\n"
        "@pytest.mark.parametrize('f', sorted(p.name for p in D.iterdir()))\n"
        "def test_case(f):\n    assert True\n"
        "def test_writer():\n    (D / 'extra.txt').write_text('x')\n"
    )
    ps = "def test_ps():\n    raise PermissionError('ps')\n"

    def files(broken: bool) -> dict[str, str]:
        tree = "    assert False, 'broken'\n" if broken else "    assert True\n"
        return {
            **OTHER,
            "tests/test_gen.py": gen,
            "tests/cases/a.txt": "a",
            "tests/test_proc.py": ps + "def test_ps_tree():\n" + tree,
        }

    r = Real(tmp_path, files(False), files(True), "-n2")
    v = r.judge()
    assert not v.cleared
    assert any("test_proc.py::test_ps_tree" in c for c in v.charged)


def test_same_exception_with_a_different_message_is_charged(tmp_path):
    base = {"tests/test_env.py": "def test_ps():\n    raise PermissionError('ps')\n", **OK_A}
    head = {"tests/test_env.py": "def test_ps():\n    raise PermissionError('lsof')\n", **OK_A}
    r = Real(tmp_path, base, head)
    v = r.judge()
    assert not v.cleared and v.set_aside == ()


def test_same_failure_with_other_numbers_and_paths_is_at_base():
    a = "PermissionError: [Errno 1] Operation not permitted: '/tmp/x1/ps' at 0x7f00aa"
    b = "PermissionError: [Errno 1] Operation not permitted: '/var/y22/ps' at 0x10bb"
    assert blame._kind(a) == blame._kind(b)
    assert blame._kind(a) != blame._kind("PermissionError: [Errno 1] Other: '/tmp/ps'")


def test_state_left_by_a_new_test_is_not_called_flaky(tmp_path):
    # finding 5: test_z fails only after the change's test_new ran
    common = {
        "pkg/__init__.py": "",
        "pkg/state.py": "FLAG = False\n",
        "tests/test_z.py": "from pkg import state\ndef test_z():\n    assert state.FLAG is False\n",
    }
    new = "from pkg import state\ndef test_new():\n    state.FLAG = True\n"
    r = Real(tmp_path, common, {**common, "tests/test_n.py": new})
    v = r.judge(("tests/test_n.py",))  # the new test; test_z's own file is untouched
    assert not v.cleared
    assert r.labels == ["base", "confirm"]  # the full checks ran again, and failed again
    assert any("tests/test_z.py::test_z" in c for c in v.charged)


def test_parametrize_ids_with_dashes_are_not_cut(tmp_path):
    # finding 6: "a - b" and "a - c" must stay two ids
    params = "import pytest\n@pytest.mark.parametrize('x', ['a - b', 'a - c'])\ndef test_p(x):\n"
    bad_c = "    if x == 'a - c':\n        raise ValueError('bad c')\n"
    bad_b = "    if x == 'a - b':\n        raise ValueError('bad b')\n"
    base = {"tests/test_p.py": params + bad_c, **OK_A}
    head = {"tests/test_p.py": params + bad_c + bad_b, **OK_A}
    r = Real(tmp_path, base, head)
    v = r.judge()
    assert not v.cleared
    assert v.set_aside == (SetAside("tests/test_p.py::test_p[a - c]", blame.AT_BASE),)
    assert v.charged[0].startswith("tests/test_p.py::test_p[a - b] - ")


def test_non_test_exit_status_is_not_cleared(tmp_path):
    # finding 4: a hook sets the exit status (like a coverage threshold)
    env = {"tests/test_env.py": SANDBOX}
    hook = (
        "def pytest_sessionfinish(session, exitstatus):\n"
        "    session.exitstatus = 1\n"
        "    print('COVERAGE FAIL')\n"
    )
    r = Real(tmp_path, {**env, **OK_A}, {**env, **OK_A, "conftest.py": hook})
    v = r.judge()
    assert not v.cleared
    assert v.charged  # the failure stands, said plainly
    assert "the full checks failed again" in " ".join(v.notes)


def test_failure_of_a_different_kind_at_the_base_is_charged(tmp_path):
    base = {"tests/test_env.py": "def test_ps():\n    assert False\n"}
    head = {"tests/test_env.py": SANDBOX}
    r = Real(tmp_path, base, head)
    v = r.judge()
    assert not v.cleared
    assert v.set_aside == ()
    assert v.charged[0].startswith(f"{ENV_ID} - PermissionError")


def test_non_pytest_command_runs_nothing_extra(tmp_path):
    # finding 2 and F: the whole-command fallback is gone
    head = _tree(tmp_path / "head", {"Makefile": "check:\n\t@false\n"})
    out = _fake_result(tmp_path, _summary([ENV_ID]))
    runs = FakeRuns(tmp_path, {})
    for cmd in (
        VerifyCommand.of(["make", "check"], "makefile"),
        VerifyCommand.from_override("uv run pytest && ruff check ."),
        VerifyCommand.of(["npm", "test"], "package.json"),
    ):
        assert _judge_with(out, cmd, head, runs, FakeBase(tmp_path, [])) is None
    assert runs.calls == []


# --------------------------------------------------------------------------- faked runs


def _summary(failed: list[str], passed: int = 10, reason: str = "AssertionError: x") -> str:
    lines = ["===== short test summary info ====="]
    lines += [f"FAILED {t} - {reason}" for t in failed]
    lines.append(f"===== {len(failed)} failed, {passed} passed in 1.00s =====")
    return "\n".join(lines) + "\n"


def _fake_result(
    tmp: Path, text: str, exit_code: int | None = 1, timed_out: bool = False, name="head"
) -> VerifyResult:
    path = tmp / f"{name}.log"
    path.write_text(text)
    run, failed = parse_counts(text)
    return VerifyResult(
        passed=exit_code == 0 and not timed_out,
        tests_run=run,
        tests_failed=failed,
        output_path=path,
        exit_code=exit_code,
        timed_out=timed_out,
        seconds=1.0,
        command="x",
    )


class FakeRuns:
    """``run(cmd, cwd, label)``: answers per label; records every call."""

    def __init__(self, tmp: Path, answers: dict[str, object]) -> None:
        self.tmp = tmp
        self.answers = answers
        self.calls: list[tuple[str, tuple[str, ...], Path]] = []

    def __call__(self, cmd: VerifyCommand, cwd: Path, label: str) -> VerifyResult:
        self.calls.append((label, cmd.argv, cwd))
        answer = self.answers[label]
        if isinstance(answer, Exception):
            raise answer
        exit_code, text, *rest = answer  # type: ignore[misc]
        return _fake_result(self.tmp, text, exit_code, *rest, name=f"{label}{len(self.calls)}")

    def labels(self) -> list[str]:
        return [c[0] for c in self.calls]


class FakeBase:
    """A base tree holding ``files``; counts how often one was made and left."""

    def __init__(self, tmp: Path, files: list[str]) -> None:
        self.root = tmp / "base"
        self.root.mkdir(exist_ok=True)
        self.made = self.removed = 0
        for f in files:
            (self.root / f).parent.mkdir(parents=True, exist_ok=True)
            (self.root / f).write_text("def test(): pass\n")

    @contextlib.contextmanager
    def __call__(self) -> Iterator[Path]:
        self.made += 1
        try:
            yield self.root
        finally:
            self.removed += 1


PYTEST_CMD = VerifyCommand.of(["uv", "run", "pytest"], "python")
OLD = "tests/test_old.py::test_broken"


def _head(tmp: Path) -> Path:
    head = tmp / "head"
    (head / "tests").mkdir(parents=True, exist_ok=True)
    (head / "tests" / "test_old.py").write_text("x")
    return head


def _judge_with(result, cmd, head, runs, base, cancelled=lambda: False, changed=("src/a.py",)):
    return blame.judge(
        result,
        cmd,
        worktree=head,
        base_sha=BASE,
        repo="acme/widgets",
        run=runs,
        base_tree=base,
        cancelled=cancelled,
        changed_files=changed,
    )


def _judge(tmp_path, runs, base, text=None, **kw):
    out = _fake_result(tmp_path, text or _summary([OLD]))
    return _judge_with(out, PYTEST_CMD, _head(tmp_path), runs, base, **kw)


@pytest.mark.parametrize(
    "answers",
    [
        {"base": (None, "", True), "confirm": (None, "", True)},  # both time out
        {"base": RuntimeError("sandbox-exec died"), "confirm": RuntimeError("boom")},
        {"base": (None, "cancelled"), "confirm": (None, "cancelled")},
    ],
    ids=["timeout", "error", "cancelled"],
)
def test_extra_runs_that_fail_leave_the_failure_standing(tmp_path, answers):
    runs = FakeRuns(tmp_path, answers)
    v = _judge(tmp_path, runs, FakeBase(tmp_path, ["tests/test_old.py"]))
    assert not v.cleared
    assert v.charged == (f"{OLD} - AssertionError: x",)
    assert v.notes
    assert runs.labels() == ["base", "confirm"]  # one of each, no retry


def test_confirmation_that_fails_keeps_the_change_failures_first(tmp_path):
    new = "tests/test_new.py::test_added"
    runs = FakeRuns(
        tmp_path,
        {
            "base": (1, _summary([OLD], 0)),
            "confirm": (1, _summary([new], 5)),
        },
    )
    v = _judge(tmp_path, runs, FakeBase(tmp_path, ["tests/test_old.py"]), _summary([OLD, new]))
    assert not v.cleared
    assert v.charged == (f"{new} - AssertionError: x",)
    assert v.set_aside == (SetAside(OLD, blame.AT_BASE),)
    report = v.report()
    assert report.index(new) < report.index(OLD)
    assert "Not caused by this change" in report and "so the checks pass" not in report
    _, argv, _ = runs.calls[0]
    assert "tests/test_new.py" not in argv  # not at the base: never asked for there


CONFIRMED = "===== 10 passed, 1 deselected in 1.00s =====\n"


def test_confirmation_is_the_full_command_with_only_deselects_added(tmp_path):
    runs = FakeRuns(tmp_path, {"base": (1, _summary([OLD], 0)), "confirm": (0, CONFIRMED)})
    v = _judge(tmp_path, runs, FakeBase(tmp_path, ["tests/test_old.py"]))
    assert v.cleared
    label, argv, cwd = runs.calls[1]
    assert (label, argv) == ("confirm", ("uv", "run", "pytest", "-rA", f"--deselect={OLD}"))
    assert cwd == tmp_path / "head"
    assert runs.calls[0][2] == tmp_path / "base"  # the base run never uses the head tree


@pytest.mark.parametrize(
    "confirm",
    [
        "all good\n",  # no summary line to count
        "===== 9 passed, 1 deselected in 1.00s =====\n",  # one test fewer than expected
        "===== 10 passed, 2 deselected in 1.00s =====\n",  # one more left out
        "===== 10 passed, 1 deselected, 1 skipped in 1.00s =====\n",  # one now skipped
    ],
)
def test_confirmation_counts_that_do_not_add_up_leave_the_failure(tmp_path, confirm):
    runs = FakeRuns(tmp_path, {"base": (1, _summary([OLD], 0)), "confirm": (0, confirm)})
    v = _judge(tmp_path, runs, FakeBase(tmp_path, ["tests/test_old.py"]))
    assert not v.cleared
    assert v.charged and v.notes


def _long_xdist_confirm(passed: int, first: str = "") -> str:
    """A confirmation log as the real one is: the xdist header at the top, then ``-rA``'s
    line per passing test (far more than ``PARSE_TAIL_BYTES``), then the summary, which
    under xdist never says "deselected"."""
    listing = "".join(f"PASSED tests/test_many.py::test_number_{i:05d}_{'x' * 80}\n"
                      for i in range(4000))  # fmt: skip
    assert len(listing) > 1.5 * blame.PARSE_TAIL_BYTES
    return (
        "created: 16/16 workers\n16 workers [3145 items]\n\n"
        "===== short test summary info =====\n"
        f"{first}{listing}===== {passed} passed in 186.19s =====\n"
    )


def test_a_long_confirmation_log_under_xdist_still_clears_base_failures(tmp_path):
    """Seen live (2026-12-12, attempts 209 and 211): every failure also failed at the base,
    the confirmation passed, and the failure still stood ("0 deselected ... not the 3
    expected"), because the xdist header was beyond the part of the log that was read."""
    head = "16 workers [11 items]\n" + _summary([OLD], 10)
    runs = FakeRuns(tmp_path, {"base": (1, _summary([OLD], 0)),
                               "confirm": (0, _long_xdist_confirm(10))})  # fmt: skip
    v = _judge(tmp_path, runs, FakeBase(tmp_path, ["tests/test_old.py"]), text=head)
    assert v.cleared and not v.charged
    assert v.set_aside == (SetAside(OLD, blame.AT_BASE),)
    # the counts are still checked: one test too few is not cleared
    runs = FakeRuns(tmp_path, {"base": (1, _summary([OLD], 0)),
                               "confirm": (0, _long_xdist_confirm(9))})  # fmt: skip
    v = _judge(tmp_path, runs, FakeBase(tmp_path, ["tests/test_old.py"]), text=head)
    assert not v.cleared and "not the 10 expected" in v.notes[-1]


def test_a_passed_line_early_in_a_long_confirmation_log_is_seen(tmp_path):
    confirm = _long_xdist_confirm(11, first=f"PASSED {OLD}\n")
    runs = FakeRuns(
        tmp_path, {"base": (0, "===== 3 passed in 0.1s =====\n"), "confirm": (0, confirm)}
    )
    v = _judge(tmp_path, runs, FakeBase(tmp_path, ["tests/test_old.py"]))
    assert v.cleared and v.set_aside == (SetAside(OLD, blame.ONCE),)


@pytest.mark.parametrize("shown", [True, False])
def test_failed_once_must_be_shown_passing_in_the_confirmation(tmp_path, shown):
    passed = f"PASSED {OLD}\n" if shown else ""
    confirm = passed + "===== 11 passed in 1.00s =====\n"
    runs = FakeRuns(
        tmp_path, {"base": (0, "===== 3 passed in 0.1s =====\n"), "confirm": (0, confirm)}
    )
    v = _judge(tmp_path, runs, FakeBase(tmp_path, ["tests/test_old.py"]))
    assert v.cleared is shown
    if shown:
        assert v.set_aside == (SetAside(OLD, blame.ONCE),)
    else:
        assert "not shown to pass" in v.notes[-1]


@pytest.mark.parametrize("cached", [False, True])
def test_base_timeout_with_a_failing_confirmation_concluded_not_timed_out(tmp_path, cached):
    answers = {"base": (None, "", True), "confirm": (1, _summary([OLD]))}
    base = FakeBase(tmp_path, ["tests/test_old.py"])
    if cached:  # an earlier judgement's base run timed out, and that is cached
        _judge(tmp_path, FakeRuns(tmp_path, answers), base)
    runs = FakeRuns(tmp_path, answers)
    v = _judge(tmp_path, runs, base)
    assert runs.labels() == (["confirm"] if cached else ["base", "confirm"])
    assert not v.cleared and not v.timed_out
    assert v.charged == (f"{OLD} - AssertionError: x",)


@pytest.mark.parametrize("confirm", [(None, "", True), TimeoutError("budget used up")])
def test_confirmation_that_runs_out_of_time_is_timed_out(tmp_path, confirm):
    runs = FakeRuns(tmp_path, {"base": (1, _summary([OLD], 0)), "confirm": confirm})
    v = _judge(tmp_path, runs, FakeBase(tmp_path, ["tests/test_old.py"]))
    assert not v.cleared and v.timed_out


def test_random_order_seed_is_kept_for_the_confirmation(tmp_path):
    head = "Using --randomly-seed=4242\n" + _summary([OLD])
    runs = FakeRuns(tmp_path, {"base": (1, _summary([OLD], 0)), "confirm": (0, CONFIRMED)})
    assert _judge(tmp_path, runs, FakeBase(tmp_path, ["tests/test_old.py"]), head).cleared
    assert "--randomly-seed=4242" in runs.calls[1][1]


def test_cancel_makes_no_scratch_worktree(tmp_path):
    runs = FakeRuns(tmp_path, {})
    base = FakeBase(tmp_path, ["tests/test_old.py"])
    v = _judge(tmp_path, runs, base, cancelled=lambda: True)
    assert base.made == 0 and runs.calls == []
    assert not v.cleared


def test_base_tree_is_left_when_the_run_raises(tmp_path):
    runs = FakeRuns(tmp_path, {"base": RuntimeError("boom"), "confirm": (1, _summary([OLD]))})
    base = FakeBase(tmp_path, ["tests/test_old.py"])
    v = _judge(tmp_path, runs, base)
    assert (base.made, base.removed) == (1, 1)
    assert not v.cleared


def test_base_result_is_cached_per_base_commit(tmp_path):
    answers = {"base": (1, _summary([OLD], 0)), "confirm": (0, CONFIRMED)}
    base = FakeBase(tmp_path, ["tests/test_old.py"])
    assert _judge(tmp_path, FakeRuns(tmp_path, answers), base).cleared
    second = FakeRuns(tmp_path, answers)
    assert _judge(tmp_path, second, base).cleared
    assert second.labels() == ["confirm"]  # no second base run
    assert base.made == 1


@pytest.mark.parametrize(
    "bad",
    ["/etc/tests/test_x.py::t", "../outside/test_x.py::t", "tests/../../x.py::t", "-p.py::t"],
)
def test_unsafe_ids_are_refused(tmp_path, bad):
    runs = FakeRuns(tmp_path, {})
    assert _judge(tmp_path, runs, FakeBase(tmp_path, []), _summary([bad])) is None
    assert runs.calls == []


def test_more_than_the_cap_is_not_judged(tmp_path):
    ids = [f"tests/test_old.py::test_{n}" for n in range(blame.MAX_FAILURES + 1)]
    runs = FakeRuns(tmp_path, {})
    assert _judge(tmp_path, runs, FakeBase(tmp_path, []), _summary(ids)) is None
    assert runs.calls == []


@pytest.mark.parametrize(
    "text, exit_code",
    [
        (_summary([OLD]) + "!!!!! stopping after 1 failures !!!!!\n", 1),
        (_summary([OLD]) + "Interrupted: 1 error during collection\n", 1),
        ("INTERNALERROR> boom\n" + _summary([OLD]), 1),
        (_summary([OLD]), 2),  # only exit code 1 is a plain test failure
        (_summary([OLD]).replace("1 failed", "2 failed"), 1),  # one failure not named
        ("FAILED tests/test_old.py::test_p[a - b\n===== 1 failed in 0.1s =====\n", 1),
    ],
)
def test_ambiguous_runs_are_not_judged(tmp_path, text, exit_code):
    runs = FakeRuns(tmp_path, {})
    out = _fake_result(tmp_path, text, exit_code)
    assert _judge_with(out, PYTEST_CMD, _head(tmp_path), runs, FakeBase(tmp_path, [])) is None
    assert runs.calls == []


@pytest.mark.parametrize(
    "cmd, extendable",
    [
        (VerifyCommand.of(["uv", "run", "pytest"], "python"), True),
        (VerifyCommand.of(["python3", "-m", "pytest"], "python"), True),
        (VerifyCommand.from_override("uv run pytest -q"), True),
        (VerifyCommand.from_override("/usr/bin/python3.12 -m pytest -q -n2"), True),
        (VerifyCommand.from_override("uv run pytest -q -x"), False),
        (VerifyCommand.from_override("pytest --maxfail 2"), False),
        (VerifyCommand.from_override("pytest tests/unit"), False),
        (VerifyCommand.from_override("pytest -m slow"), False),
        (VerifyCommand.from_override("uv run pytest && ruff check ."), False),
        (VerifyCommand.from_override("PYTHONPATH=src pytest"), False),
        (VerifyCommand.of(["make", "test"], "makefile"), False),
        (VerifyCommand.from_override("pytest -rxXs -pno:xdist"), True),
        (VerifyCommand.from_override("pytest -qrx"), True),
        (VerifyCommand.from_override("pytest --ff"), False),
        (VerifyCommand.from_override("pytest --sw-skip"), False),
    ],
)
def test_only_plain_pytest_commands_are_extended(cmd, extendable):
    assert (blame.adapter_for(cmd) is not None) is extendable
