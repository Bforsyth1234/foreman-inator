"""The AI reviewer's checks 1-4 (todo #17): plain code, no model calls.

SPEC "AI review", cheapest and most objective first:

1. ``check_tests``: rerun the repo's verify command in a scratch worktree at the change.
   A failure may be judged by ``runner.blame`` (``judge=``): failures that also happen at
   the base commit, or that do not recur when the full checks run again, are set aside
   only when that full run exits 0 (``TestsCheck.set_aside`` names them).
2. ``check_coverage``: changed-line coverage for Python via the TARGET repo's ``coverage``
   (never this project's), measuring the processes the tests start too (pytest-xdist
   workers); ``percent=None`` (unknown) when it is not available or the measurement
   cannot be trusted (``_untrusted``). New functions none of whose lines any test
   executes are listed in ``uncovered_functions``.
3. ``check_revert``: in a scratch worktree at the change, restore every non-test file to
   the base version, run only the tests the change added or modified
   (``verify.detect_subset``), and expect them to fail. Still passing means the tests are
   vacuous (``nonvacuous=False``). No changed tests, nothing to revert, or no way to run a
   subset in this ecosystem gives ``nonvacuous=None`` (unknown).
4. ``check_run_app``: run the change on its own when a safe, detectable entry point exists
   (a Python ``[project.scripts]`` entry or ``python -m <pkg>`` with ``--help``; an npm
   ``start`` script as a smoke test), with a short timeout; otherwise ``not_runnable``.
   A failure is compared with the same command at the base, so pre-existing breakage is
   not charged to the change.

Each check returns a small frozen result with ``status`` (``passed`` / ``failed`` /
``unknown`` / ``skipped`` / ``timed_out``) and ``summary()`` (one or two lines for the
model input, the PR comment and the span). The pure helpers (``is_test_path``,
``changed_lines``, ``coverage_from_report``, ``hard_findings``) work on recorded data, so
#28's regression tests can replay the decisions without running anything.

``hard_findings`` is the verdict policy for checks 1-4; see its docstring. The model in
check 5 cannot overrule a hard finding.

Sandbox (#40): each check takes ``sandbox=`` (a ``runner.sandbox.Policy``); with none
given it uses ``sandbox.current()`` (set by the worker with ``sandbox.active(policy)``
around ``review_change``), and with neither it runs as before. The policy is bound to the
scratch worktree each command runs in, plus the check's own work dir (coverage data);
network stays as the policy says (none unless the repo has ``sandbox_network = "allow"``).
The reviewer's own git calls (``revert_sources``) are not model-written code and run
outside it.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import re
import shutil
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Literal

from foreman_inator.runner import sandbox as sandbox_mod
from foreman_inator.runner import verify
from foreman_inator.runner.blame import Verdict
from foreman_inator.runner.sandbox import Policy
from foreman_inator.runner.verify import SetAside, VerifyCommand, VerifyResult
from foreman_inator.runner.worktree import _git

Status = Literal["passed", "failed", "unknown", "skipped", "timed_out"]
RanApp = Literal["yes", "no", "not_runnable"]

MAX_SET_ASIDE = 10
"""Set-aside failures named in check 1's summary."""

OUTPUT_TAIL_CHARS = 1_500
"""Characters of command output kept in a check result (the end says what failed)."""

RUN_APP_TIMEOUT_S = 30.0
"""``--help`` style runs must finish within this; ``npm start`` counts as up after it."""

START_SMOKE_S = 8.0
"""An ``npm start`` still running after this many seconds counts as started."""

_TEST_DIRS = ("tests", "test", "__tests__", "spec", "testing")
_TEST_FILE = re.compile(
    r"(^test_.*\.py$|.*_test\.py$|^conftest\.py$|.*\.(test|spec)\.[cm]?[jt]sx?$|.*Tests?\.swift$)"
)
_RUNNABLE_TEST = re.compile(r"(^test_.*\.py$|.*_test\.py$|.*\.(test|spec)\.[cm]?[jt]sx?$)")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


# --------------------------------------------------------------------------- results


@dataclass(frozen=True)
class TestsCheck:
    """Check 1. ``passed`` is None when no verify command exists or the run timed out."""

    status: Status
    passed: bool | None
    command: str | None = None
    tests_run: int | None = None
    tests_failed: int | None = None
    output_tail: str = ""
    reason: str = ""
    set_aside: tuple[SetAside, ...] = ()  # failures not charged to the change (blame)
    seconds: float | None = None  # the first run's own time (not blame's extra runs)

    def summary(self) -> str:
        if self.status == "passed":
            counts = f" ({self.tests_run} tests)" if self.tests_run is not None else ""
            text = f"Tests and build: passed{counts} with `{self.command}`."
            if self.set_aside:
                shown = [f"`{s.name}` ({s.reason})" for s in self.set_aside[:MAX_SET_ASIDE]]
                more = len(self.set_aside) - len(shown)
                text += (
                    " Failures set aside, not caused by this change: "
                    + ", ".join(shown)
                    + (f", and {more} more" if more > 0 else "")
                    + "."
                )
            return text
        if self.status == "failed":
            n = f" ({self.tests_failed} failing)" if self.tests_failed else ""
            return f"Tests and build: FAILED{n} with `{self.command}`."
        return f"Tests and build: {self.status} ({self.reason})."


@dataclass(frozen=True)
class CoverageCheck:
    """Check 2. ``percent`` of changed executable lines run by tests, None = unknown."""

    status: Status
    percent: float | None
    measured_lines: int = 0
    covered_lines: int = 0
    uncovered: Mapping[str, tuple[int, ...]] = field(default_factory=dict)  # path -> lines
    uncovered_functions: tuple[str, ...] = ()  # "path:function", new and never executed
    reason: str = ""
    # New functions coverage did not see run, where the run cannot rule out that they did
    # (``unconfirmed_why`` says why): advisory, never a hard finding.
    unconfirmed_functions: tuple[str, ...] = ()
    unconfirmed_why: str = ""
    # Changed files left out of the figure: never imported from the worktree.
    not_measured: tuple[str, ...] = ()

    def summary(self) -> str:
        if self.percent is None:
            return f"Changed-line coverage: unknown ({self.reason})."
        text = (
            f"Changed-line coverage: {self.percent:.0f}% "
            f"({self.covered_lines} of {self.measured_lines} changed executable lines run)."
        )
        if self.uncovered_functions:
            text += " New code no test executes: " + ", ".join(self.uncovered_functions) + "."
        if self.unconfirmed_functions:
            text += (
                f" Not seen running, but not a finding ({self.unconfirmed_why}): "
                + ", ".join(self.unconfirmed_functions)
                + "."
            )
        if self.not_measured:
            text += (
                " Not measured (no test imported them from the worktree): "
                + ", ".join(self.not_measured)
                + "."
            )
        if not self.uncovered_functions and self.uncovered:
            spots = [f"{p}:{_ranges(ls)}" for p, ls in sorted(self.uncovered.items())]
            text += " Unexecuted changed lines: " + "; ".join(spots[:10]) + "."
        return text


@dataclass(frozen=True)
class RevertCheck:
    """Check 3. ``nonvacuous`` True = the changed tests fail without the source change."""

    status: Status
    nonvacuous: bool | None
    tests: tuple[str, ...] = ()
    reverted: tuple[str, ...] = ()
    command: str | None = None
    output_tail: str = ""
    reason: str = ""

    def summary(self) -> str:
        if self.nonvacuous is True:
            return "Revert check: the changed tests fail when the source change is reverted (good)."
        if self.nonvacuous is False:
            return (
                "Revert check: FAILED. The changed tests still pass with the source change "
                f"reverted, so they do not test it ({', '.join(self.tests)})."
            )
        return f"Revert check: unknown ({self.reason})."


@dataclass(frozen=True)
class RunAppCheck:
    """Check 4. ``regression`` True = it fails at the change but works at the base."""

    status: Status
    ran_app: RanApp
    command: str | None = None
    regression: bool = False
    output_tail: str = ""
    reason: str = ""

    def summary(self) -> str:
        if self.ran_app == "not_runnable":
            return f"Run the change: not runnable ({self.reason})."
        if self.ran_app == "yes":
            return f"Run the change: `{self.command}` ran fine."
        if self.regression:
            return f"Run the change: FAILED. `{self.command}` fails, and works at the base."
        return (
            f"Run the change: `{self.command}` fails, but it fails at the base too ({self.reason})."
        )


@dataclass(frozen=True)
class HardFinding:
    """A check result that forces ``request_changes`` with ``tag``; the model can't overrule it."""

    check: str  # tracing.REVIEW_CHECKS name
    tag: str  # store TAGS
    note: str


# --------------------------------------------------------------------------- pure helpers


def is_test_path(path: str) -> bool:
    """Test code or test support (kept at the change by the revert check)."""
    parts = Path(path).parts
    if any(p in _TEST_DIRS for p in parts[:-1]):
        return True
    return bool(_TEST_FILE.match(parts[-1])) if parts else False


def is_runnable_test(path: str) -> bool:
    """A test file worth passing to the test runner (not a helper or conftest)."""
    return bool(_RUNNABLE_TEST.match(Path(path).name))


def changed_lines(diff_text: str) -> dict[str, set[int]]:
    """Added or modified line numbers (in the new file) per path, from a unified diff."""
    out: dict[str, set[int]] = {}
    path: str | None = None
    line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            path = None if target == "/dev/null" else target.removeprefix("b/")
            if path is not None:
                out.setdefault(path, set())
            continue
        if raw.startswith("--- ") or raw.startswith("diff --git"):
            continue
        m = _HUNK.match(raw)
        if m:
            line = int(m.group(1))
            continue
        if path is None or not raw:
            continue
        if raw[0] == "+":
            out[path].add(line)
            line += 1
        elif raw[0] == " ":
            line += 1
    return {p: ls for p, ls in out.items() if ls}


def new_functions(source: str, added: set[int]) -> list[tuple[str, set[int]]]:
    """``(qualified name, body lines)`` of functions whose ``def`` line was added."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: list[tuple[str, set[int]]] = []

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                name = f"{prefix}{child.name}"
                if child.lineno in added and child.body and not _no_code_to_test(child):
                    first = child.body[0].lineno
                    end = child.end_lineno or first
                    found.append((name, set(range(first, end + 1))))
                walk(child, name + ".")
            elif isinstance(child, ast.ClassDef):
                walk(child, f"{prefix}{child.name}.")

    walk(tree, "")
    return found


_SKIPPED_DECORATORS = {"abstractmethod", "overload"}


def _no_code_to_test(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """An ``@abstractmethod`` / ``@overload``, or a body that is only ``pass``, ``...``, a
    docstring or ``raise NotImplementedError``: nothing a test is expected to run."""
    for dec in fn.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = (
            target.attr
            if isinstance(target, ast.Attribute)
            else target.id
            if isinstance(target, ast.Name)
            else ""
        )
        if name in _SKIPPED_DECORATORS:
            return True
    return all(_is_placeholder(stmt) for stmt in fn.body)


def _is_placeholder(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
        return True  # a docstring or ``...``
    if isinstance(stmt, ast.Raise) and stmt.exc is not None:
        exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
        return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
    return False


def coverage_from_report(
    report: Mapping[str, object],
    changed: Mapping[str, set[int]],
    sources: Mapping[str, str],
    named_in_tests: Callable[[str, str], bool] | None = None,
) -> CoverageCheck:
    """Changed-line coverage from a ``coverage json`` report (paths relative to the repo).

    ``changed`` holds the changed lines of the non-test Python files; ``sources`` their text
    at the change, for finding new functions. Files the report does not list are skipped
    (their executable lines are unknown). ``named_in_tests(path, qualname)``: whether an
    executed test line refers to the function (``_named_in``); such an unexecuted new
    function is listed in ``unconfirmed_functions`` (advisory), not
    ``uncovered_functions``."""
    files = report.get("files")
    if not isinstance(files, Mapping):
        return CoverageCheck("unknown", None, reason="coverage report has no files")
    measured = covered = 0
    uncovered: dict[str, tuple[int, ...]] = {}
    functions: list[str] = []
    unconfirmed: list[str] = []
    for path, lines in sorted(changed.items()):
        data = files.get(path)
        if not isinstance(data, Mapping):
            continue
        executed = set(data.get("executed_lines") or ())
        missing = set(data.get("missing_lines") or ())
        executable = (executed | missing) & lines
        hit = executable & executed
        measured += len(executable)
        covered += len(hit)
        if executable - hit:
            uncovered[path] = tuple(sorted(executable - hit))
        for name, body in new_functions(sources.get(path, ""), lines):
            body_exec = body & (executed | missing)
            if body_exec and not body_exec & executed:
                named = named_in_tests is not None and named_in_tests(path, name)
                (unconfirmed if named else functions).append(f"{path}:{name}")
    if measured == 0:
        return CoverageCheck("unknown", None, reason="no changed executable Python lines measured")
    pct = 100.0 * covered / measured
    status: Status = "failed" if functions else "passed"
    return CoverageCheck(
        status,
        round(pct, 1),
        measured_lines=measured,
        covered_lines=covered,
        uncovered=uncovered,
        uncovered_functions=tuple(functions),
        unconfirmed_functions=tuple(unconfirmed),
        unconfirmed_why=(
            "an executed test line calls or passes them, so they may have run in a child "
            "process that was killed before coverage saved its data"
            if unconfirmed
            else ""
        ),
    )


def hard_findings(
    tests: TestsCheck | None,
    coverage: CoverageCheck | None,
    revert: RevertCheck | None,
    run_app: RunAppCheck | None,
) -> list[HardFinding]:
    """The verdict policy for checks 1-4 (assistant decision for #17, 2026-11-23).

    Each of these forces ``request_changes`` and the model call is skipped:

    * check 1 failed (tests or build fail in the reviewer's own run) -> tag ``broke``;
    * check 2 found a new function none of whose lines any test executes -> ``incomplete``;
    * check 3 found the changed tests still pass with the source change reverted
      (``tests_nonvacuous=False``) -> ``incomplete``;
    * check 4 found the change fails to run where the base runs (a regression) -> ``broke``.

    Everything else is advisory and goes to the model in check 5: coverage below 100%,
    unknown results, an app that fails at the base too, ``not_runnable``. The first
    finding's tag is the review's tag; every finding goes into the note. A timed-out
    check 1 is not a finding: the review cannot complete and is handed to the user.
    """
    out: list[HardFinding] = []
    if tests is not None and tests.status == "failed":
        out.append(
            HardFinding(
                "tests",
                "broke",
                f"The tests or build fail in the reviewer's run of `{tests.command}`."
                + (f"\n{_last_lines(tests.output_tail, 15)}" if tests.output_tail else ""),
            )
        )
    if run_app is not None and run_app.regression:
        out.append(
            HardFinding(
                "run_app",
                "broke",
                f"`{run_app.command}` fails at this change but works at the base commit."
                + (f"\n{_last_lines(run_app.output_tail, 10)}" if run_app.output_tail else ""),
            )
        )
    if revert is not None and revert.nonvacuous is False:
        out.append(
            HardFinding(
                "test_revert",
                "incomplete",
                "The changed tests still pass when the source change is reverted, so they do "
                f"not test it: {', '.join(revert.tests)}. Add tests that fail without the fix.",
            )
        )
    if coverage is not None and coverage.uncovered_functions:
        out.append(
            HardFinding(
                "changed_line_coverage",
                "incomplete",
                "New code that no test executes: "
                + ", ".join(coverage.uncovered_functions)
                + ". Add tests that call it.",
            )
        )
    return out


# --------------------------------------------------------------------------- check 1


def check_tests(
    worktree: Path,
    command: VerifyCommand | None,
    *,
    timeout: float,
    output_path: Path,
    cancel: Event | None = None,
    sandbox: Policy | None = None,
    judge: Callable[[VerifyResult], Verdict | None] | None = None,
) -> TestsCheck:
    """Check 1: run ``command`` (from ``verify.detect``) in ``worktree``.

    ``judge`` (``runner.blame.judge`` bound to the change): called on a failure that did
    not time out. When it clears the failure (a full run without the set-aside tests
    exited 0), the check passes and ``set_aside`` names them. A cancel during it, or a
    judgement that ran out of time, is ``timed_out`` (the review is handed over, as for
    a run that did not finish); anything else, including an error in it, leaves the
    failure standing."""
    if command is None:
        return TestsCheck("unknown", None, reason="no verify command for this repo")
    res = verify.run(
        command,
        worktree,
        timeout=timeout,
        output_path=output_path,
        cancel=cancel,
        sandbox=_policy(sandbox, worktree),
    )
    tail = res.output_tail(OUTPUT_TAIL_CHARS)
    if res.timed_out or res.exit_code is None:
        why = f"timed out after {timeout:.0f}s" if res.timed_out else "cancelled"
        return TestsCheck("timed_out", None, res.command, output_tail=tail, reason=why)
    if not res.passed and judge is not None:
        try:
            verdict = judge(res)
        except Exception:  # noqa: BLE001 - never worse than before: the failure stands
            verdict = None
        if cancel is not None and cancel.is_set():  # as a cancelled run, before judging
            return TestsCheck("timed_out", None, res.command, output_tail=tail, reason="cancelled")
        if verdict is not None and not verdict.cleared and verdict.timed_out:
            return TestsCheck(
                "timed_out",
                None,
                res.command,
                output_tail=tail,
                reason="checking whether the failures are the change's ran out of time",
            )
        if verdict is not None and verdict.cleared:
            return TestsCheck(
                "passed",
                True,
                res.command,
                res.tests_run,
                res.tests_failed,
                tail,
                set_aside=verdict.set_aside,
                seconds=res.seconds,
            )
    return TestsCheck(
        "passed" if res.passed else "failed",
        res.passed,
        res.command,
        res.tests_run,
        res.tests_failed,
        tail,
        seconds=res.seconds,
    )


# --------------------------------------------------------------------------- check 2


def _python_prefix(repo: Path, python: str) -> list[str] | None:
    """How to run a module in the target repo's environment, or None if not Python."""
    names = set(_listdir(repo))
    tests = repo / "tests"
    is_python = (
        "pyproject.toml" in names
        or "pytest.ini" in names
        or "setup.py" in names
        or ("tests" in names and tests.is_dir() and any(tests.rglob("*.py")))
    )
    if not is_python:
        return None
    if "uv.lock" in names:
        return ["uv", "run", "python"]
    if "poetry.lock" in names:
        return ["poetry", "run", "python"]
    return [python]


MIN_SUBPROCESS_COVERAGE = (7, 10)
"""The first ``coverage`` with ``[run] patch = subprocess`` (measures pytest-xdist workers
and any other Python child process without a sitecustomize or pytest-cov)."""

COVERAGE_STEP_TIMEOUT_S = 120.0
"""Bound on each short ``coverage`` step (probe, combine, json)."""

COVERAGE_CONFIG_FILES = (".coveragerc", "setup.cfg", "tox.ini", "pyproject.toml")
"""Where ``coverage`` looks for its config, at the repo root."""

_PYTEST_CONFIG_FILES = ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")
_NO_PYTEST_COV = re.compile(r"-p\s*no:(?:pytest_)?cov\b")

_PROBE_MARK = "FMAN-COVERAGE-PROBE "
# Run in the target's environment: coverage's version and the parts of the target's own
# coverage config check 2 honours, as read by coverage itself (pyproject.toml,
# .coveragerc, setup.cfg or tox.ini). With an argument it reads the config in that
# folder instead (the base commit's, when the change edits the config).
_PROBE = f"""
import importlib.util, json, os, sys
import coverage
out = {{"version": list(coverage.version_info[:2]),
       "pytest_cov": importlib.util.find_spec("pytest_cov") is not None}}
try:
    if len(sys.argv) > 1:
        os.chdir(sys.argv[1])
    c = coverage.Coverage().config
    out["omit"] = list(c.run_omit or []) + list(c.report_omit or [])
    out["include"] = list(c.run_include or []) + list(c.report_include or [])
    out["concurrency"] = list(c.concurrency or [])
except Exception as exc:
    out["config_error"] = f"{{type(exc).__name__}}: {{exc}}"
print({_PROBE_MARK!r} + json.dumps(out))
"""


def check_coverage(
    worktree: Path,
    diff_text: str,
    *,
    timeout: float,
    work_dir: Path,
    python: str = "python3",
    cancel: Event | None = None,
    sandbox: Policy | None = None,
    set_aside: Sequence[str] = (),
    expected_tests: int | None = None,
    base_sha: str | None = None,
) -> CoverageCheck:
    """Check 2: run pytest under the target repo's ``coverage`` and measure changed lines.

    The run uses its own config file in ``work_dir`` (never the target's): ``parallel``
    with ``patch = subprocess, _exit`` and ``sigterm``, so tests that run in other
    processes (pytest-xdist workers, ``multiprocessing`` pools, any Python a test starts)
    are measured too, and every data file lands in ``work_dir``; then ``coverage combine``.
    The target's own ``concurrency`` is copied into it. The figure is reported under the
    target's own config (its exclusions apply), with its ``[run]`` and ``[report]``
    ``omit`` / ``include`` passed on the command line; when the change edits a coverage
    config file and ``base_sha`` is given, ``omit`` / ``include`` come from the base
    commit's config (the writer cannot hide its own code). A new function in a file those
    filters leave out is advisory, never silently dropped. pytest-cov, when installed and
    not disabled in the target's config, is turned off for the run (``--no-cov``).

    ``set_aside``: pytest node ids check 1 set aside as failing at the base; its
    confirmation run without them exited 0. They are deselected here, so the run must
    still exit 0. ``--deselect`` matches by prefix, so it can drop more tests than check 1
    did, and a function only those ran would look untested: with ``expected_tests``
    (check 1's count of tests run), a run that ran fewer than that minus the deselected
    ids makes every untested-function finding advisory.

    Unknown (never a guess) when the repo is not Python, no Python source changed,
    ``coverage`` is not installed in the target environment, or the measurement cannot be
    trusted (``_untrusted``): a low figure or an "untested function" finding must only
    come from a run that measured the processes the tests ran in. A changed file no test
    imported from the worktree (``_not_imported``) is left out of the figure and named.

    Known limits: a child process killed with SIGKILL (or ``os.abort``) still loses its
    data; ``_named_in`` keeps that from becoming a hard finding only when an executed test
    line calls or passes the function."""
    changed = {
        p: ls
        for p, ls in changed_lines(diff_text).items()
        if p.endswith(".py") and not is_test_path(p)
    }
    if not changed:
        return CoverageCheck("unknown", None, reason="no Python source lines changed")
    prefix = _python_prefix(worktree, python)
    if prefix is None:
        return CoverageCheck("unknown", None, reason="not a Python project")
    sources = {p: _read(worktree / p) for p in changed}
    all_changed = changed_lines(diff_text)
    changed_tests = sorted(
        p
        for p in all_changed
        if is_runnable_test(p) and p.endswith(".py") and (worktree / p).is_file()
    )
    added = added_files(diff_text)
    work_dir.mkdir(parents=True, exist_ok=True)
    policy = _policy(sandbox, worktree, writes=[work_dir])  # coverage writes its data there
    data_file = work_dir / ".coverage"
    env = {"COVERAGE_FILE": str(data_file)}
    deadline = time.monotonic() + timeout  # the whole check, short steps included

    def run(argv: list[str], log: str, budget: float = COVERAGE_STEP_TIMEOUT_S):
        return verify.run(
            VerifyCommand.of([*prefix, *argv], "coverage"),
            worktree,
            timeout=max(1.0, min(budget, deadline - time.monotonic())),
            output_path=work_dir / log,
            env=env,
            cancel=cancel,
            sandbox=policy,
        )

    def step(argv: list[str], log: str, budget: float = COVERAGE_STEP_TIMEOUT_S):
        return run(["-m", "coverage", *argv], log, budget)

    touched_config = sorted(set(COVERAGE_CONFIG_FILES) & set(_all_paths(diff_text)))
    config_dir = None
    if touched_config and base_sha:
        config_dir = _base_config_dir(worktree, base_sha, touched_config, work_dir)
    probe = _probe(run(["-c", _PROBE, *([str(config_dir)] if config_dir else [])], "probe.log"))
    if probe is None:
        return CoverageCheck(
            "unknown", None, reason="coverage is not available in the target repo's environment"
        )
    if "config_error" in probe:
        return CoverageCheck(
            "unknown", None, reason=f"the target's coverage config: {probe['config_error']}"
        )
    rcfile = work_dir / "coveragerc"
    measured_dirs = _measured_dirs(worktree, [*changed, *changed_tests])
    subprocesses = tuple(probe["version"]) >= MIN_SUBPROCESS_COVERAGE
    rcfile.write_text(
        _coverage_rc(measured_dirs, subprocesses=subprocesses, concurrency=probe["concurrency"])
    )

    pytest_args = ["-q", *(f"--deselect={t}" for t in set_aside)]
    if probe["pytest_cov"] and not _pytest_cov_disabled(worktree):
        pytest_args.append("--no-cov")
    res = step(
        ["run", f"--rcfile={rcfile}", "-m", "pytest", *pytest_args],
        "coverage-run.log",
        budget=timeout,
    )  # gets what the probe left of ``timeout``
    if res.timed_out:
        return CoverageCheck(
            "timed_out", None, reason=f"coverage run timed out after {timeout:.0f}s"
        )
    if res.exit_code is None:
        return CoverageCheck("unknown", None, reason="the coverage run was cancelled")
    if res.exit_code != 0:
        return CoverageCheck(
            "unknown",
            None,
            reason=f"the tests did not pass under coverage (exit {res.exit_code}), "
            "so unexecuted lines could be the failure's, not missing tests",
        )
    combined = step(["combine", f"--rcfile={rcfile}", "-q"], "coverage-combine.log")
    if not combined.passed or not data_file.exists():
        return CoverageCheck("unknown", None, reason="coverage could not combine its data files")
    # Raw report under our own config: proves the tests ran in measured processes.
    raw = _coverage_json(step, work_dir / "coverage-raw.json", ["--rcfile=" + str(rcfile)])
    if raw is None:
        return CoverageCheck("unknown", None, reason="coverage produced no readable report")
    raw = _relative_report(raw, worktree)
    doubt = _untrusted(raw, worktree, changed_tests)
    if doubt:
        return CoverageCheck("unknown", None, reason=doubt)
    dropped = _not_imported(raw, worktree, changed, added)
    measured = {p: ls for p, ls in changed.items() if p not in dropped}
    if not measured:
        return CoverageCheck(
            "unknown",
            None,
            reason="no lines measured: no test imported "
            + ", ".join(dropped)
            + " from the worktree (an installed copy, or not imported at all)",
            not_measured=tuple(dropped),
        )
    # The figure itself honours the target's own config (exclusions, omit, include).
    filters = [f"--omit={','.join(probe['omit'])}"] if probe["omit"] else []
    if probe["include"]:
        filters.append(f"--include={','.join(probe['include'])}")
    report = _coverage_json(step, work_dir / "coverage.json", filters)
    if report is None:
        return CoverageCheck("unknown", None, reason="coverage produced no readable report")
    report = _relative_report(report, worktree)
    named = _named_in(raw, worktree)
    result = coverage_from_report(report, measured, sources, named)
    # Files the target's omit/include leave out: their new functions are advisory.
    files = report.get("files")
    reported = set(files) if isinstance(files, Mapping) else set()
    filtered = {p: ls for p, ls in measured.items() if p not in reported}
    hidden = coverage_from_report(raw, filtered, sources).uncovered_functions if filtered else ()
    why: list[str] = [result.unconfirmed_why] if result.unconfirmed_why else []
    unconfirmed = list(result.unconfirmed_functions)
    if hidden:
        unconfirmed += hidden
        why.append("the target's coverage omit/include settings leave their files out")
    hard = result.uncovered_functions
    if (
        hard
        # Only a deselect can drop tests; without one the two counts need not be
        # comparable (check 1's command may run more than pytest).
        and set_aside
        and expected_tests is not None
        and res.tests_run is not None
        and res.tests_run < expected_tests - len(set_aside)
    ):
        unconfirmed = list(hard) + unconfirmed
        why.append(
            f"only {res.tests_run} tests ran under coverage, fewer than check 1's "
            f"{expected_tests} less the {len(set_aside)} set aside"
        )
        hard = ()
    if result.percent is None:
        reason = result.reason + (
            f"; not seen running ({'; '.join(why)}): {', '.join(unconfirmed)}"
            if unconfirmed
            else ""
        )
        return dataclasses.replace(result, reason=reason, not_measured=tuple(dropped))
    return dataclasses.replace(
        result,
        status="failed" if hard else "passed",
        uncovered_functions=tuple(hard),
        unconfirmed_functions=tuple(unconfirmed),
        unconfirmed_why="; ".join(why),
        not_measured=tuple(dropped),
    )


def _all_paths(diff_text: str) -> set[str]:
    """Every path the diff touches (old or new side)."""
    out: set[str] = set()
    for raw in diff_text.splitlines():
        if raw.startswith(("--- ", "+++ ")):
            target = raw[4:].strip()
            if target != "/dev/null":
                out.add(target.removeprefix("a/").removeprefix("b/"))
    return out


def _base_config_dir(worktree: Path, base_sha: str, touched: Sequence[str], work_dir: Path) -> Path:
    """A folder holding the coverage config as it was at ``base_sha``: the touched files
    from the base commit (left out when absent there), the others from the worktree."""
    out = work_dir / "base-config"
    out.mkdir(parents=True, exist_ok=True)
    for name in COVERAGE_CONFIG_FILES:
        if name in touched:
            got = _git(["show", f"{base_sha}:{name}"], cwd=worktree, check=False)
            if got.returncode == 0:
                (out / name).write_text(got.stdout)
        elif (worktree / name).is_file():
            shutil.copyfile(worktree / name, out / name)
    return out


def _pytest_cov_disabled(worktree: Path) -> bool:
    """The target's pytest config (or ``PYTEST_ADDOPTS``) turns pytest-cov off with
    ``-p no:pytest_cov`` / ``-p no:cov``: then ``--no-cov`` would be an unknown option."""
    texts = [os.environ.get("PYTEST_ADDOPTS", "")]
    texts += [_read(worktree / name) for name in _PYTEST_CONFIG_FILES]
    return any(_NO_PYTEST_COV.search(t) for t in texts)


def added_files(diff_text: str) -> set[str]:
    """Paths the diff creates (``--- /dev/null``)."""
    out: set[str] = set()
    new = False
    for raw in diff_text.splitlines():
        if raw.startswith("--- "):
            new = raw[4:].strip() == "/dev/null"
        elif raw.startswith("+++ ") and new:
            out.add(raw[4:].strip().removeprefix("b/"))
            new = False
    return out


def _probe(res: VerifyResult) -> dict | None:
    """The probe's answer, or None when coverage cannot be imported there."""
    if not res.passed:
        return None
    for line in reversed(res.output_tail(20_000).splitlines()):
        if line.startswith(_PROBE_MARK):
            try:
                data = json.loads(line[len(_PROBE_MARK) :])
            except ValueError:
                return None
            if not isinstance(data, dict) or not isinstance(data.get("version"), list):
                return None
            data.setdefault("omit", [])
            data.setdefault("include", [])
            data.setdefault("concurrency", [])
            return data
    return None


def _measured_dirs(worktree: Path, paths: Sequence[str]) -> list[str]:
    """Absolute dirs to measure: those of the changed files, plus the repo's top-level
    test dirs (the trust check needs to see test code run)."""
    dirs = {(worktree / p).parent.resolve() for p in paths}
    for name in _TEST_DIRS:
        if (worktree / name).is_dir():
            dirs.add((worktree / name).resolve())
    return sorted(str(d) for d in dirs)


def _coverage_rc(
    dirs: Sequence[str], *, subprocesses: bool, concurrency: Sequence[str] = ()
) -> str:
    """Check 2's own ``coverage`` config (written to its work dir, never the target)."""
    lines = ["[run]", "branch = False", "parallel = True", "source ="]
    lines += [f"    {d}" for d in dirs]
    if concurrency:
        lines += ["concurrency =", *(f"    {c}" for c in concurrency)]
    if subprocesses:
        # sigterm: a multiprocessing Pool stops its workers with SIGTERM on exit.
        lines += ["sigterm = True", "patch =", "    subprocess", "    _exit"]
    return "\n".join(lines) + "\n"


def _coverage_json(step: Callable[..., VerifyResult], out: Path, extra: Sequence[str]):
    """``coverage json`` of the combined data to ``out`` (``extra``: more options; no
    ``--rcfile`` reads the target's own config), parsed; None when it fails."""
    step(["json", "-q", "-i", "-o", str(out), *extra], f"{out.stem}.log")
    try:
        report = json.loads(out.read_text())
    except (OSError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def _untrusted(report: Mapping[str, object], worktree: Path, changed_tests: Sequence[str]) -> str:
    """Why the measurement cannot be trusted, or "" when it can.

    The rule: a test function's body must be seen executing, so the processes the tests
    ran in were measured (under pytest-xdist without subprocess measurement only the
    controller is, and it imports modules but runs no test). It must hold for every test
    file the change added or modified that defines a test, and, when the change has none,
    for at least one test file in the repo. Module-level lines (imports, ``def``) do not
    count: collection runs them in every process."""
    files = report.get("files")
    if not isinstance(files, Mapping):
        return "coverage report has no files"
    seen_any = False
    for path, data in files.items():
        if not is_runnable_test(path) or not isinstance(data, Mapping):
            continue
        if _test_body_ran(_read(worktree / path), set(data.get("executed_lines") or ())):
            seen_any = True
    for path in changed_tests:
        bodies = _test_bodies(_read(worktree / path))
        if not bodies:
            continue
        if not bodies & _executed(files, path):
            return (
                f"no test in {path} was seen running under coverage, so the processes the "
                "tests ran in were not measured"
            )
    if not seen_any:
        return (
            "no test was seen running under coverage, so the processes the tests ran in "
            "were not measured (pytest-xdist workers with an old coverage?)"
        )
    return ""


def _not_imported(
    report: Mapping[str, object],
    worktree: Path,
    changed: Mapping[str, set[int]],
    added: set[str],
) -> list[str]:
    """Changed files to leave out of the figure: not one line ran from the worktree's
    copy (not even module level), so no test imported it from there.

    A file that existed at the base (``docs/conf.py``, ``setup.py``, a script, or a module
    the tests import from an installed copy) is always left out. A file the change adds
    is left out only when an executed test file imports it by module name (the tests use
    another copy); otherwise nothing imports the new module and its 0% stands."""
    files = report.get("files")
    if not isinstance(files, Mapping):
        return []
    imported_by_tests: set[str] = set()
    for path in files:
        if is_runnable_test(path):
            text = _read(worktree / path)
            if _test_body_ran(text, _executed(files, path)):
                imported_by_tests |= _imported_modules(text)
    out = []
    for path in sorted(changed):
        if _executed(files, path):
            continue
        if path not in added or _module_names(path) & imported_by_tests:
            out.append(path)
    return out


def _module_names(path: str) -> set[str]:
    """Dotted module names ``path`` may be imported as (with and without ``src.``)."""
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    names = {".".join(parts)} if parts else set()
    if len(parts) > 1 and parts[0] in ("src", "lib"):
        names.add(".".join(parts[1:]))
    return names


def _imported_modules(source: str) -> set[str]:
    """Absolute module names a file imports (``from m import x`` also counts ``m.x``)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            out.add(node.module)
            out.update(f"{node.module}.{a.name}" for a in node.names)
    return out


def _executed(files: Mapping[str, object], path: str) -> set[int]:
    data = files.get(path)
    return set(data.get("executed_lines") or ()) if isinstance(data, Mapping) else set()


def _named_in(report: Mapping[str, object], worktree: Path) -> Callable[[str, str], bool]:
    """``named(path, qualname)``: whether a test line coverage recorded as executed refers
    to that function of the changed module ``path``, so it was called (or handed to a
    child process) and coverage lost the child's data.

    A reference counts only in an executed statement inside a ``test*`` function body, in
    a test file that imports from the module, and only as:

    * a name bound by ``from <module> import <function>`` (``as`` names followed), or
    * an attribute ``<function>`` of a name bound to the module (``import <module> as m``,
      ``from <package> import <module>``, or the dotted module path itself), or of a name
      bound by ``from <module> import <Class>`` to a class the module defines.

    Imports, comments, strings, and ``x.<name>`` on anything else do not count."""
    files = report.get("files")
    tests: list[tuple[ast.AST, set[int]]] = []
    if isinstance(files, Mapping):
        for path in files:
            if not is_runnable_test(path):
                continue
            executed = _executed(files, path)
            try:
                tree = ast.parse(_read(worktree / path))
            except SyntaxError:
                continue
            if executed:
                tests.append((tree, executed))

    def named(path: str, qualname: str) -> bool:
        modules = _module_names(path)
        func = qualname.rsplit(".", 1)[-1]
        classes = set(qualname.split(".")[:-1])
        for tree, executed in tests:
            direct, module_aliases, class_aliases = _bindings(tree, modules, func, classes)
            if not (direct or module_aliases or class_aliases):
                continue  # the file does not import from the module
            for line in _executed_test_refs(tree, executed):
                for node in line:
                    if isinstance(node, ast.Name) and node.id in direct:
                        return True
                    if isinstance(node, ast.Attribute) and node.attr == func:
                        base = _dotted(node.value)
                        if base in module_aliases or base in class_aliases:
                            return True
        return False

    return named


def _bindings(
    tree: ast.AST, modules: set[str], func: str, classes: set[str]
) -> tuple[set[str], set[str], set[str]]:
    """Names a test file binds to ``func``, to the module, and to its ``classes``."""
    direct: set[str] = set()
    module_aliases: set[str] = set(modules)
    class_aliases: set[str] = set()
    imports = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name in modules:
                    imports = True
                    if a.asname:
                        module_aliases.add(a.asname)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                bound = a.asname or a.name
                if node.module in modules:
                    imports = True
                    if a.name == func and not classes:
                        direct.add(bound)
                    elif a.name in classes:
                        class_aliases.add(bound)
                elif f"{node.module}.{a.name}" in modules:
                    imports = True
                    module_aliases.add(bound)
    if not imports:
        return set(), set(), set()
    return direct, module_aliases, class_aliases


def _executed_test_refs(tree: ast.AST, executed: set[int]) -> list[list[ast.AST]]:
    """For each statement inside a ``test*`` function whose line coverage recorded as
    executed: its expression nodes (not those of nested statements)."""
    out: list[list[ast.AST]] = []
    for fn in ast.walk(tree):
        if not (
            isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and fn.name.startswith("test")
        ):
            continue
        for stmt in ast.walk(fn):
            if stmt is fn or not isinstance(stmt, ast.stmt) or stmt.lineno not in executed:
                continue
            nodes: list[ast.AST] = []
            todo = list(ast.iter_child_nodes(stmt))
            while todo:
                node = todo.pop()
                if isinstance(node, ast.stmt):
                    continue
                nodes.append(node)
                todo.extend(ast.iter_child_nodes(node))
            out.append(nodes)
    return out


def _dotted(node: ast.AST) -> str:
    """``a.b.c`` for a chain of names and attributes, else ""."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else ""
    return ""


def _test_bodies(source: str) -> set[int]:
    """Body lines of the ``test*`` functions (and methods) in a test file."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "test"
        ):
            for stmt in node.body:
                lines.update(range(stmt.lineno, (stmt.end_lineno or stmt.lineno) + 1))
    return lines


def _test_body_ran(source: str, executed: set[int]) -> bool:
    return bool(_test_bodies(source) & executed)


def _relative_report(report: dict, worktree: Path) -> dict:
    files = report.get("files")
    if not isinstance(files, dict):
        return report
    root = worktree.resolve()
    out = {}
    for name, data in files.items():
        p = Path(name)
        if p.is_absolute():
            try:
                name = p.resolve().relative_to(root).as_posix()
            except ValueError:
                continue
        out[Path(name).as_posix()] = data
    return {**report, "files": out}


# --------------------------------------------------------------------------- check 3


def revert_sources(worktree: Path, base_sha: str, changed_files: Sequence[str]) -> list[str]:
    """Restore every non-test changed file in ``worktree`` to ``base_sha`` (delete the ones
    the change added). Returns the reverted paths. Only for scratch worktrees."""
    reverted: list[str] = []
    for path in changed_files:
        if is_test_path(path):
            continue
        exists = (
            _git(["cat-file", "-e", f"{base_sha}:{path}"], cwd=worktree, check=False).returncode
            == 0
        )
        if exists:
            _git(["checkout", base_sha, "--", path], cwd=worktree)
        else:
            target = worktree / path
            if target.is_file() or target.is_symlink():
                target.unlink()
        reverted.append(path)
    return reverted


def check_revert(
    worktree: Path,
    base_sha: str,
    changed_files: Sequence[str],
    *,
    timeout: float,
    output_path: Path,
    python: str = "python3",
    cancel: Event | None = None,
    sandbox: Policy | None = None,
) -> RevertCheck:
    """Check 3 in ``worktree``, a scratch worktree at the change (it is modified)."""
    tests = tuple(p for p in changed_files if is_runnable_test(p) and (worktree / p).is_file())
    if not tests:
        return RevertCheck("unknown", None, reason="the change adds or modifies no tests")
    if not any(not is_test_path(p) for p in changed_files):
        return RevertCheck("unknown", None, tests, reason="the change touches only tests")
    command = verify.detect_subset(worktree, tests, python=python)
    if command is None:
        return RevertCheck(
            "unknown", None, tests, reason="cannot run single test files in this ecosystem"
        )
    policy = _policy(sandbox, worktree)
    reverted = tuple(revert_sources(worktree, base_sha, changed_files))
    res = verify.run(
        command, worktree, timeout=timeout, output_path=output_path, cancel=cancel, sandbox=policy
    )
    tail = res.output_tail(OUTPUT_TAIL_CHARS)
    if res.timed_out or res.exit_code is None:
        return RevertCheck(
            "timed_out", None, tests, reverted, res.command, tail, reason="the test run timed out"
        )
    if res.passed:
        return RevertCheck("failed", False, tests, reverted, res.command, tail)
    return RevertCheck("passed", True, tests, reverted, res.command, tail)


# --------------------------------------------------------------------------- check 4


@dataclass(frozen=True)
class EntryPoint:
    """How to run the change on its own. ``smoke``: alive after the window counts as up."""

    argv: tuple[str, ...]
    display: str
    smoke: bool = False


def detect_entry_point(repo: Path, *, python: str = "python3") -> EntryPoint | None:
    """A safe, detectable way to run the repo, or None (``not_runnable``).

    Python: the first ``[project.scripts]`` entry, called in-process with ``--help`` (no
    install needed; ``src/`` and the root are on ``sys.path``), else ``python -m <pkg>
    --help`` for a top-level package with ``__main__.py``. Node: ``<npm|pnpm|yarn> run
    start`` as a smoke test. Nothing else is run."""
    names = set(_listdir(repo))
    prefix = _python_prefix(repo, python)
    if prefix is not None:
        script = _first_script(repo / "pyproject.toml") if "pyproject.toml" in names else None
        if script is not None:
            name, target = script
            module, _, func = target.partition(":")
            if re.fullmatch(r"[\w.]+", module) and re.fullmatch(r"[\w.]*", func):
                code = _python_launcher(name, module, func)
                return EntryPoint((*prefix, "-c", code), f"{name} --help")
        for base in (repo / "src", repo):
            for main in sorted(base.glob("*/__main__.py")):
                pkg = main.parent.name
                if re.fullmatch(r"[A-Za-z_]\w*", pkg):
                    code = _python_launcher(pkg, pkg, "")
                    return EntryPoint((*prefix, "-c", code), f"python -m {pkg} --help")
        return None
    if "package.json" in names:
        try:
            data = json.loads((repo / "package.json").read_text())
        except (OSError, ValueError):
            return None
        scripts = data.get("scripts") if isinstance(data, dict) else None
        if isinstance(scripts, dict) and isinstance(scripts.get("start"), str):
            runner = (
                "pnpm" if "pnpm-lock.yaml" in names else "yarn" if "yarn.lock" in names else "npm"
            )
            return EntryPoint((runner, "run", "start"), f"{runner} run start", smoke=True)
    return None


def _python_launcher(argv0: str, module: str, func: str) -> str:
    """``python -c`` code running ``module:func`` (or ``python -m module``) with ``--help``,
    with ``src/`` and the repo root importable, so nothing has to be installed."""
    head = f"import sys; sys.path[:0] = ['src', '.']; sys.argv = [{argv0!r}, '--help']; "
    if not func:
        return head + f"import runpy; runpy.run_module({module!r}, run_name='__main__')"
    first, *rest = func.split(".")
    attr = "".join(f".{a}" for a in rest)
    return head + f"from {module} import {first} as _f; sys.exit(_f{attr}())"


def _first_script(pyproject: Path) -> tuple[str, str] | None:
    try:
        data = tomllib.loads(pyproject.read_text())
    except (OSError, ValueError):
        return None
    scripts = (data.get("project") or {}).get("scripts")
    if isinstance(scripts, dict):
        for name, target in scripts.items():
            if isinstance(name, str) and isinstance(target, str):
                return name, target.strip()
    return None


def _run_entry(
    entry: EntryPoint,
    cwd: Path,
    timeout: float,
    out: Path,
    cancel: Event | None,
    sandbox: Policy | None = None,
):
    window = min(START_SMOKE_S, timeout) if entry.smoke else timeout
    cmd = VerifyCommand(entry.argv, "run_app", entry.display)
    res: VerifyResult = verify.run(
        cmd, cwd, timeout=window, output_path=out, cancel=cancel, sandbox=_policy(sandbox, cwd)
    )
    ok = res.passed or (entry.smoke and res.timed_out)
    return ok, res


def check_run_app(
    head: Path,
    base: Path | None,
    *,
    timeout: float = RUN_APP_TIMEOUT_S,
    work_dir: Path,
    python: str = "python3",
    cancel: Event | None = None,
    sandbox: Policy | None = None,
) -> RunAppCheck:
    """Check 4 at ``head``; on failure, the same entry point at ``base`` (a worktree with
    the base's source, or None when the change touched no source) decides regression."""
    entry = detect_entry_point(head, python=python)
    if entry is None:
        return RunAppCheck("skipped", "not_runnable", reason="no safe entry point detected")
    work_dir.mkdir(parents=True, exist_ok=True)
    ok, res = _run_entry(entry, head, timeout, work_dir / "run-app-head.log", cancel, sandbox)
    tail = res.output_tail(OUTPUT_TAIL_CHARS)
    if ok:
        return RunAppCheck("passed", "yes", entry.display, output_tail=tail)
    if base is None:
        return RunAppCheck(
            "unknown", "no", entry.display, output_tail=tail, reason="no source change to compare"
        )
    base_entry = detect_entry_point(base, python=python)
    base_ok = False
    if base_entry is not None:
        base_ok, _ = _run_entry(
            base_entry, base, timeout, work_dir / "run-app-base.log", cancel, sandbox
        )
    if base_ok:
        return RunAppCheck("failed", "no", entry.display, regression=True, output_tail=tail)
    return RunAppCheck(
        "unknown", "no", entry.display, output_tail=tail, reason="it also fails at the base"
    )


# --------------------------------------------------------------------------- utilities


def _policy(
    sandbox: Policy | None, worktree: Path, *, writes: Sequence[Path] = ()
) -> Policy | None:
    """The check's sandbox: the given one, else the active one (``sandbox.active``),
    bound to ``worktree`` with ``writes`` writable; None when there is neither."""
    policy = sandbox if sandbox is not None else sandbox_mod.current()
    if policy is None or policy.mode == "off":
        return policy
    return policy.bind(worktree, writes=writes)


def _listdir(path: Path) -> list[str]:
    try:
        return [p.name for p in path.iterdir()]
    except OSError:
        return []


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _ranges(lines: Sequence[int]) -> str:
    out: list[str] = []
    start = prev = None
    for n in lines:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = n
    if start is not None:
        out.append(f"{start}" if start == prev else f"{start}-{prev}")
    return ",".join(out)


def _last_lines(text: str, n: int) -> str:
    return "\n".join(text.strip().splitlines()[-n:])


def scratch_work_dir(prefix: str = "fman-review-") -> Path:
    """A private temp folder outside any worktree for logs and coverage data."""
    return Path(tempfile.mkdtemp(prefix=prefix))


def remove_work_dir(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
