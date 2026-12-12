"""Does a failed Verify belong to the change? (the worker's Verify and the reviewer's check 1)

A failing test is not always the change's fault: a flaky test fails now and then, and a
test the sandbox or the base branch already breaks fails at every attempt on every model.
Charging those to the change sent attempts up the escalation ladder for nothing. GitHub
CI already gets this treatment (``ci_status = 'base_red'``); this module gives it to the
worker's Verify step and to the reviewer's test check (check 1).

Clearing a failure is always proven by a full run of the check command that exits 0,
never inferred from test names alone. ``judge``:

A. Judges only a plain pytest call (``PytestAdapter.extend``: no shell, no positional
   arguments, nothing that stops a run early or changes its order or subset: ``-x``,
   ``--exitfirst``, ``--maxfail``, ``--ff``, ``--lf``, ``--nf``, ``--sw`` and long forms,
   in the command or in any ``addopts`` the repo's pytest config files set; no
   ``PYTEST_ADDOPTS`` in the environment) whose run exited with code 1 exactly, named
   every failure with an unambiguous node id (as many ``FAILED`` / ``ERROR`` lines as the
   summary counts), printed a summary line, did not stop early (``stopping after``,
   ``Interrupted:``, ``INTERNALERROR``), and has at most ``MAX_FAILURES`` failing tests.
   Anything else: None, nothing runs, the failure stands as it always did.
B. Every test id's file must be relative, without ``..``, not start with ``-``, and lie
   inside the tree; otherwise None.
C. **Base run.** The failing tests' files that exist at the base commit run there, in a
   scratch worktree (cached per repo, base commit, command and files). A test counts as
   "also fails at the base" only when it is named failing there with the same failure:
   the text after `` - `` on its summary line (exception type and first message line)
   with numbers, addresses and paths normalised. A test the change added never
   qualifies.
D. **Confirmation run.** The full check command once more in the attempt's tree, with
   ``--deselect`` for each test that also fails at the base and nothing else changed
   (pytest-randomly's seed is passed on, so the order is the same). The failures are set
   aside if and only if it exits 0 AND its counts add up: the tests it ran are the first
   run's minus the deselected ones, its deselected count grew by exactly that many, and
   its skipped count is the same (``--deselect`` matches node-id prefixes, so
   ``test_ps`` would also drop ``test_ps_tree``; xdist prints no deselected count, so
   there only the tests run are compared). Then the deselected tests are set aside as
   "also fails at the base commit" and the rest as "failed once, passed when the full
   checks were run again", the latter never when the change touched ``conftest.py`` or
   a pytest config file or that test's own file, or when the change's files are unknown.
   A full run catches a test that only fails after another one left state behind, a
   collection error, an early stop and a non-test exit status.
E. At most one base run and one confirmation run per call, each through the caller's
   ``run`` (the caller's sandbox and timeout). An error, timeout, cancel or sandbox
   failure in either means the failure stands (``Verdict.timed_out`` says when it was
   for lack of time). Nothing here loops.

Other test runners can be added as another adapter with the same methods.
"""

from __future__ import annotations

import configparser
import logging
import os
import re
import shlex
import threading
import tomllib
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from foreman_inator.runner import sandbox as sandbox_mod
from foreman_inator.runner.verify import (
    _ANSI,
    _PYTEST,
    PARSE_TAIL_BYTES,
    SetAside,
    VerifyCommand,
    VerifyResult,
    _named_counts,
    _read_tail,
)

log = logging.getLogger("foreman_inator.worker")

AT_BASE = "it also fails at the base commit"
ONCE = "it failed once, and passed when the full checks were run again"

MAX_FAILURES = 50
"""More failing tests than this are not judged (a change that broke many tests is the
change's; and the confirmation command line must stay short)."""

MAX_LISTED = 30
"""Failures listed per group in the note appended to the saved output."""

Runner = Callable[[VerifyCommand, Path, str], VerifyResult]
"""``run(command, cwd, label)``: one sandboxed run with the caller's timeout; ``label``
(``base`` / ``confirm``) names its log file. It may raise: that is "could not tell"."""

BaseTree = Callable[[], AbstractContextManager[Path]]
"""A scratch worktree at the base commit for the length of the ``with`` (removed after,
also when the body raises)."""

Cancelled = Callable[[], bool]


# --------------------------------------------------------------------------- adapters


_RESULT = re.compile(r"^(FAILED|ERROR) (.*?)[ \t]*$", re.MULTILINE)
_STOPPED = re.compile(r"stopping after \d+ failures|^Interrupted:|INTERNALERROR", re.MULTILINE)
_SHELL = set(";&|<>`$(){}*?~!#\\\n")
_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_RUNNER_PREFIXES: tuple[tuple[str, ...], ...] = ((), ("uv", "run"), ("poetry", "run"))


_RUN_CHANGING = (
    "--exitfirst",
    "--maxfail",
    "--ff",
    "--failed-first",
    "--lf",
    "--last-failed",
    "--nf",
    "--new-first",
    "--sw",
    "--stepwise",
)
_VALUE_SHORT = set("rpkmocnW")  # short options whose value follows in the same token


def _stops_early(args: Iterable[str]) -> bool:
    """An option that makes a run stop early (``-x``, ``--exitfirst``, ``--maxfail``) or
    run in a different order or subset than the run before it (``--ff``, ``--lf``,
    ``--nf``, ``--sw`` and their long forms): a confirmation run with one of them is not
    the same run. ``-x`` counts bundled (``-qx``), but not inside an option's value
    (``-rxXs``, ``-pno:xdist``)."""
    for a in args:
        if a.startswith("--"):
            name = a.split("=", 1)[0]
            if any(name == o or name.startswith(o + "-") for o in _RUN_CHANGING):
                return True
            continue
        if a.startswith("-"):
            for ch in a[1:]:
                if ch in _VALUE_SHORT:
                    break
                if ch == "x":
                    return True
    return False


class PytestAdapter:
    """pytest: which failures the output names, and how to run some or all of them."""

    name = "pytest"

    def extend(self, cmd: VerifyCommand) -> list[str] | None:
        """The command as an argv that files or ``--deselect`` options can be added to,
        or None.

        Only a plain pytest call (optionally behind ``uv run`` / ``poetry run``, or as
        ``python -m pytest``) whose own arguments are all options, none of which stops
        the run early. A saved override counts only when it has no shell syntax; it
        then runs without the shell."""
        if cmd.source == "override":
            if any(ch in _SHELL for ch in cmd.display):
                return None
            try:
                argv = shlex.split(cmd.display)
            except ValueError:
                return None
            if any(_ASSIGN.match(a) for a in argv):
                return None
        else:
            argv = list(cmd.argv)
        at = _pytest_at(argv)
        if at is None:
            return None
        own = argv[at + 1 :]
        if any(not a.startswith("-") for a in own) or _stops_early(own):
            return None
        return argv

    def config_stops_early(self, tree: Path) -> bool:
        """The repo's pytest ``addopts`` (or one we cannot read) may stop the run early."""
        for opts in _addopts(tree):
            if opts is None:
                return True
            try:
                parts = shlex.split(opts)
            except ValueError:
                return True
            if _stops_early(parts):
                return True
        return False

    def failures(self, output: str, tests_failed: int | None) -> list[tuple[str, str]] | None:
        """``(node id, reason)`` for each failure line, or None when they cannot all be
        named unambiguously: a line without a ``::`` node id (a file that did not
        collect), an id with unbalanced brackets, or fewer or more lines than the
        summary's failed + error count."""
        found: list[tuple[str, str]] = []
        for rest in _failure_lines(output):
            split = _split_id(rest)
            if split is None:
                return None
            found.append(split)
        if not found or tests_failed is None or len(found) != tests_failed:
            return None
        return found

    def stopped_early(self, output: str) -> bool:
        return bool(_STOPPED.search(_ANSI.sub("", output)))

    def files(self, argv: Sequence[str], files: Iterable[str]) -> VerifyCommand:
        """``argv`` limited to ``files``, with every failure in the summary."""
        return VerifyCommand.of([*argv, "-rfE", *files], "python")

    def deselect(
        self, argv: Sequence[str], ids: Iterable[str], *, seed: str | None = None
    ) -> VerifyCommand:
        """The full command, with ``ids`` left out and nothing else changed except
        ``-rA`` (every passed test named in the summary, so a test cleared as "failed once"
        can be seen to pass) and pytest-randomly's ``seed`` from the first run (the same
        order)."""
        extra = ["-rA", *([f"--randomly-seed={seed}"] if seed is not None else [])]
        return VerifyCommand.of([*argv, *extra, *(f"--deselect={i}" for i in ids)], "python")


PYTEST = PytestAdapter()
ADAPTERS: tuple[PytestAdapter, ...] = (PYTEST,)


def adapter_for(cmd: VerifyCommand) -> tuple[PytestAdapter, list[str]] | None:
    """The adapter that can judge ``cmd``'s failures, and the argv to extend."""
    for adapter in ADAPTERS:
        argv = adapter.extend(cmd)
        if argv is not None:
            return adapter, argv
    return None


def _pytest_at(argv: Sequence[str]) -> int | None:
    """Index of the ``pytest`` token when ``argv`` is a known way to call pytest."""
    for pre in _RUNNER_PREFIXES:
        n = len(pre)
        if tuple(argv[:n]) != pre:
            continue
        rest = list(argv[n:])
        if rest and Path(rest[0]).name in ("pytest", "py.test"):
            return n
        if (
            len(rest) >= 3
            and re.fullmatch(r"python[\d.]*", Path(rest[0]).name)
            and rest[1:3] == ["-m", "pytest"]
        ):
            return n + 2
    return None


def _toml_addopts(table: object) -> Iterable[str | None]:
    opts = table.get("addopts") if isinstance(table, dict) else None
    if isinstance(opts, list):
        yield shlex.join(str(o) for o in opts)
    elif isinstance(opts, str):
        yield opts
    elif opts is not None:
        yield None


def _addopts(tree: Path) -> Iterable[str | None]:
    """Every ``addopts`` value in the repo's pytest config files (None: unreadable):
    ``pyproject.toml`` (``[tool.pytest.ini_options]`` and pytest 9's ``[tool.pytest]``),
    ``pytest.toml`` / ``.pytest.toml`` (``[pytest]``), and the ini-style files."""
    for name in ("pyproject.toml", "pytest.toml", ".pytest.toml"):
        path = tree / name
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text(errors="replace"))
        except (OSError, ValueError):
            yield None
            continue
        if name == "pyproject.toml":
            tool = data.get("tool") or {}
            table = tool.get("pytest") if isinstance(tool, dict) else None
        else:
            table = data.get("pytest")
        if isinstance(table, dict):
            yield from _toml_addopts(table)
            yield from _toml_addopts(table.get("ini_options"))
    for name, section in (
        ("pytest.ini", "pytest"),
        ("tox.ini", "pytest"),
        ("setup.cfg", "tool:pytest"),
    ):
        path = tree / name
        if not path.is_file():
            continue
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string(path.read_text(errors="replace"))
        except (OSError, configparser.Error):
            yield None
            continue
        if parser.has_option(section, "addopts"):
            yield parser.get(section, "addopts")


def _failure_lines(output: str) -> Iterable[str]:
    for m in _RESULT.finditer(_ANSI.sub("", output)):
        yield m.group(2)


def _split_id(rest: str) -> tuple[str, str] | None:
    """``(node id, reason)`` from what follows ``FAILED `` / ``ERROR ``: the id ends at
    the first `` - `` outside brackets (a parametrize id may contain one). None when the
    id has no ``::`` or its brackets do not balance."""
    depth = 0
    cut = len(rest)
    for i, ch in enumerate(rest):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth < 0:
                return None
        elif depth == 0 and rest.startswith(" - ", i):
            cut = i
            break
    node, reason = rest[:cut], rest[cut + 3 :]
    if depth != 0 or "::" not in node or node.count("[") != node.count("]"):
        return None
    return node, reason.strip()


_HEX = re.compile(r"0x[0-9a-fA-F]+")
_PATH = re.compile(r"(?:[\w.~-]*/)+[\w.-]*")
_DIGITS = re.compile(r"\d+")


def _kind(reason: str) -> str | None:
    """The kind of a failure: its summary text (exception type and the first line of the
    message) with addresses, paths and numbers normalised, so the same failure compares
    equal at the base and at the change and a different message does not."""
    text = reason.strip()
    if not text:
        return None
    text = _HEX.sub("0x?", text)
    text = _PATH.sub("<path>", text)
    return _DIGITS.sub("N", text)


def safe_file(test_id: str, tree: Path) -> str | None:
    """The test id's file, when it is safe to run: relative, no ``..``, not an option,
    inside ``tree``. None otherwise."""
    file = test_id.split("::", 1)[0]
    p = PurePosixPath(file)
    if not file or file.startswith("-") or p.is_absolute() or ".." in p.parts:
        return None
    root = tree.resolve()
    try:
        (tree / file).resolve().relative_to(root)
    except (OSError, ValueError):
        return None
    return file


# --------------------------------------------------------------------------- base cache


@dataclass(frozen=True)
class BaseRun:
    """One base run, as cached: ``failures`` maps each test named failing there to its
    reason. ``decided`` False: it timed out, so a retry would only wait as long again."""

    decided: bool
    failures: tuple[tuple[str, str], ...] = ()
    note: str = ""


class BaseRuns:
    """Base results for the life of the worker process (thread-safe)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[tuple[object, ...], BaseRun] = {}

    def get(self, key: tuple[object, ...]) -> BaseRun | None:
        with self._lock:
            return self._runs.get(key)

    def put(self, key: tuple[object, ...], run: BaseRun) -> None:
        with self._lock:
            self._runs[key] = run

    def clear(self) -> None:
        with self._lock:
            self._runs.clear()


BASE_RUNS = BaseRuns()


# --------------------------------------------------------------------------- the verdict


@dataclass(frozen=True)
class Verdict:
    """``charged``: the failures that belong to the change (summary lines);
    ``set_aside``: the failures not charged (when ``cleared``), or the ones that also fail
    at the base (when not); ``notes``: what could not be told and why."""

    charged: tuple[str, ...]
    set_aside: tuple[SetAside, ...]
    notes: tuple[str, ...] = ()
    base_sha: str = ""
    cleared: bool = False

    timed_out: bool = False
    """A run of this judgement did not finish for lack of time (or of the caller's
    budget), so it could not conclude: the failure stands, but nothing proved it is the
    change's. A judgement that concluded (the confirmation ran and failed, a rule refused
    clearing, or a cached base timeout) is never ``timed_out``."""

    def report(self) -> str:
        """The note appended to the saved output: the change's own failures first (the
        next attempt reads the end of the file), then the ones not caused by it."""
        base = f" ({self.base_sha[:12]})" if self.base_sha else ""
        lines = [
            "foreman-inator: the failures above were checked again (the failing tests at "
            f"the base commit{base}, then the full checks once more).",
        ]
        if self.charged:
            lines.append(f"Failures caused by this change ({len(self.charged)}), fix these:")
            lines += _capped([f"  {c}" for c in self.charged])
        if self.set_aside:
            lines.append(f"Not caused by this change ({len(self.set_aside)}):")
            lines += _capped([f"  {s.name}: {s.reason}" for s in self.set_aside])
        lines += [f"Could not tell: {n}" for n in self.notes]
        if self.cleared:
            lines.append("The full checks passed without them, so the checks pass.")
        return "\n".join(lines)


def _capped(lines: list[str]) -> list[str]:
    if len(lines) <= MAX_LISTED:
        return lines
    return [*lines[:MAX_LISTED], f"  ... and {len(lines) - MAX_LISTED} more"]


def judgeable(
    result: VerifyResult, cmd: VerifyCommand, worktree: Path
) -> tuple[PytestAdapter, list[str], list[tuple[str, str]]] | None:
    """Rules A and B: ``(adapter, argv, failures)`` when the failure may be judged."""
    if result.passed or result.timed_out or result.exit_code != 1:
        return None
    found = adapter_for(cmd)
    if found is None:
        return None
    adapter, argv = found
    if sandbox_mod.scrub_worker_env(os.environ).get("PYTEST_ADDOPTS"):
        return None  # options we cannot see reach every run
    output = _read_tail(result.output_path, PARSE_TAIL_BYTES)
    if adapter.stopped_early(output) or adapter.config_stops_early(worktree):
        return None
    if _summary_counts(output) is None:
        return None  # the confirmation's counts could not be checked against it
    named = adapter.failures(output, result.tests_failed)
    if named is None:
        return None
    ids = {i for i, _ in named}
    if len(ids) > MAX_FAILURES or any(safe_file(i, worktree) is None for i in ids):
        return None
    return adapter, argv, named


def judge(
    result: VerifyResult,
    cmd: VerifyCommand,
    *,
    worktree: Path,
    base_sha: str,
    repo: str,
    run: Runner,
    base_tree: BaseTree,
    cache: BaseRuns = BASE_RUNS,
    cancelled: Cancelled = lambda: False,
    changed_files: Sequence[str] | None = None,
) -> Verdict | None:
    """Sort a failed check run's failures into the change's and the rest (module
    docstring). None when it may not be judged (rules A and B): nothing ran.

    ``changed_files`` (the change's files, relative to the tree): a failure that does
    not recur is set aside only when the change touched no pytest config or
    ``conftest.py`` and not that test's own file; None (unknown) never allows it."""
    ok = judgeable(result, cmd, worktree)
    if ok is None:
        return None
    adapter, argv, named = ok
    head: dict[str, str] = {}
    lines: dict[str, str] = {}
    for test_id, reason in named:
        head.setdefault(test_id, reason)
        lines.setdefault(test_id, f"{test_id} - {reason}" if reason else test_id)
    ids = list(head)
    notes: list[str] = []
    head_text = _read_tail(result.output_path, PARSE_TAIL_BYTES)

    base = _base_run(adapter, argv, ids, cmd, base_sha, repo, run, base_tree, cache, cancelled)
    at_base: list[str] = []
    if not base.decided:
        notes.append(base.note)
    else:
        base_reasons = dict(base.failures)
        for test_id in ids:
            kind = _kind(base_reasons.get(test_id, ""))
            if kind is not None and kind == _kind(head[test_id]):
                at_base.append(test_id)

    aside_base = tuple(SetAside(i, AT_BASE) for i in at_base)
    rest = [i for i in ids if i not in at_base]
    confirm = None
    out_of_time = False
    hidden = sorted({r for r in rest for b in at_base if r.startswith(b)})
    if rest and (why := _once_refused(rest, changed_files)) is not None:
        notes.append(why)
    elif hidden:
        # --deselect matches node-id prefixes: leaving out a base failure would also
        # leave out these failures of the first run, so the confirmation proves nothing.
        notes.append("leaving out the base failures would also leave out " + ", ".join(hidden))
    elif cancelled():
        notes.append("cancelled before the confirmation run")
    else:
        confirm_cmd = adapter.deselect(argv, at_base, seed=_random_seed(head_text))
        confirm = _attempt(run, confirm_cmd, worktree, "confirm", notes)
        out_of_time = confirm is None and _for_time(notes[-1])
    if confirm is not None and confirm.passed and confirm.exit_code == 0:
        text = _read_tail(confirm.output_path, CONFIRM_BYTES)
        mismatch = _counts_mismatch(head_text, confirm, len(at_base))
        if mismatch is None:
            passed = _passed_ids(text)
            unseen = [i for i in rest if i not in passed]
            if unseen:
                mismatch = "not shown to pass in the full checks: " + ", ".join(unseen)
        if mismatch is None:
            once = tuple(SetAside(i, ONCE) for i in rest)
            return Verdict((), aside_base + once, tuple(notes), base_sha, cleared=True)
        notes.append(mismatch)
        confirm = None
    charged = _charged(lines, at_base)
    if confirm is not None:
        notes.append(f"the full checks failed again (exit code {confirm.exit_code})")
        again = adapter.failures(
            _read_tail(confirm.output_path, CONFIRM_BYTES), confirm.tests_failed
        )
        if again is not None:
            charged = tuple(f"{i} - {r}" if r else i for i, r in again if i not in at_base)
    if not charged:  # nothing named is left, but the full checks did not pass
        charged = (
            f"`{cmd.display}` was not shown to pass with the tests that also fail at the "
            "base left out (see below); the failure stands",
        )
    return Verdict(charged, aside_base, tuple(notes), base_sha, timed_out=out_of_time)


def _for_time(note: str) -> bool:
    """The note of an extra run that did not finish for lack of time."""
    return note.endswith("timed out") or "TimeoutError" in note


_PASSED = re.compile(r"^PASSED (.*?)[ \t]*$", re.MULTILINE)


def _passed_ids(output: str) -> set[str]:
    """Node ids ``-rA`` names as passed."""
    return set(_PASSED.findall(_ANSI.sub("", output)))


CONFIG_FILES = frozenset(
    {"pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg", "pytest.toml", ".pytest.toml"}
)


def _once_refused(ids: Sequence[str], changed: Sequence[str] | None) -> str | None:
    """Why a failure that does not recur may not be set aside for this change, or None."""
    if changed is None:
        return "the change's files are not known, so a failure is not set aside as flaky"
    names = {PurePosixPath(f).name for f in changed}
    if "conftest.py" in names or names & CONFIG_FILES:
        return "the change touched conftest.py or the pytest config"
    touched = sorted({i.split("::", 1)[0] for i in ids} & set(changed))
    if touched:
        return "the change touched the failing tests' own files: " + ", ".join(touched)
    return None


#: How much of the confirmation run's log is read. It runs with ``-rA``, which lists
#: every passing test, so its log is far longer than a normal run's: on this repo about
#: 450 KB for 3,100 tests, against ``PARSE_TAIL_BYTES`` of 256 KB. Reading only that tail
#: lost the xdist header at the top (so the counts "did not add up") and could lose the
#: ``PASSED`` line of a test that had to be shown passing (seen live 2026-12-12: three
#: failures that also failed at the base stood, twice).
CONFIRM_BYTES = 64 * 1024 * 1024
_XDIST = re.compile(r"^\d+ workers? \[\d+ items?\]", re.MULTILINE)
_SEED = re.compile(r"--randomly-seed=(\d+)")


def _random_seed(output: str) -> str | None:
    """pytest-randomly's seed for the first run: the confirmation runs in the same order."""
    found = _SEED.findall(_ANSI.sub("", output))
    return found[-1] if found else None


def _summary_counts(output: str) -> dict[str, int] | None:
    """The last pytest summary line's counts (``passed``, ``failed``, ``deselected``...)."""
    found = list(_PYTEST.finditer(_ANSI.sub("", output)))
    if not found:
        return None
    counts = _named_counts(found[-1].group(1))
    if "error" in counts:
        counts["errors"] = counts.pop("error") + counts.get("errors", 0)
    return counts


def _ran(c: dict[str, int]) -> int:
    return sum(c.get(k, 0) for k in ("passed", "failed", "errors", "xfailed", "xpassed"))


def _counts_mismatch(head_text: str, confirm: VerifyResult, left_out: int) -> str | None:
    """The confirmation must be the first run minus the left-out tests, exactly:
    ``--deselect`` matches node-id prefixes (``test_ps`` also drops ``test_ps_tree``),
    and nothing else may quietly run fewer tests. None when the counts add up."""
    head = _summary_counts(head_text)
    confirm_text = _read_tail(confirm.output_path, CONFIRM_BYTES)
    again = _summary_counts(confirm_text)
    if head is None or again is None:
        return "the full checks' test counts could not be read"
    want_ran = _ran(head) - left_out
    want_deselected = head.get("deselected", 0) + left_out
    got = (_ran(again), again.get("deselected", 0), again.get("skipped", 0))
    if _XDIST.search(_ANSI.sub("", confirm_text)):
        # pytest-xdist's summary never says "deselected"; the tests run must still add up
        got, want_deselected = (got[0], 0, got[2]), 0
    if got != (want_ran, want_deselected, head.get("skipped", 0)):
        return (
            f"the full checks ran {got[0]} tests ({got[1]} deselected, {got[2]} skipped), "
            f"not the {want_ran} expected ({want_deselected} deselected, "
            f"{head.get('skipped', 0)} skipped)"
        )
    return None


def _charged(lines: dict[str, str], at_base: Sequence[str]) -> tuple[str, ...]:
    return tuple(line for i, line in lines.items() if i not in at_base)


def _attempt(
    run: Runner, cmd: VerifyCommand, cwd: Path, label: str, notes: list[str]
) -> VerifyResult | None:
    """One extra run; None (with a note) when it errored, timed out or was cancelled."""
    try:
        res = run(cmd, cwd, label)
    except Exception as exc:  # noqa: BLE001 - "could not tell", never a crash
        log.warning("check %s run failed: %s", label, exc)
        notes.append(f"the {label} run failed: {type(exc).__name__}: {exc}")
        return None
    if res.timed_out:
        notes.append(f"the {label} run timed out")
        return None
    if res.exit_code is None:  # cancelled, or its dependency install failed
        notes.append(f"the {label} run did not finish")
        return None
    return res


def _base_run(
    adapter: PytestAdapter,
    argv: Sequence[str],
    ids: Sequence[str],
    cmd: VerifyCommand,
    base_sha: str,
    repo: str,
    run: Runner,
    base_tree: BaseTree,
    cache: BaseRuns,
    cancelled: Cancelled,
) -> BaseRun:
    """The failing tests' files at the base: which tests fail there, and how."""
    files = sorted({i.split("::", 1)[0] for i in ids})
    key = (repo, base_sha, cmd.display, frozenset(files))
    cached = cache.get(key)
    if cached is not None:
        return cached
    if cancelled():
        return BaseRun(decided=False, note="cancelled before the base run")
    notes: list[str] = []
    try:
        with base_tree() as tree:
            present = [f for f in files if safe_file(f, tree) and (tree / f).is_file()]
            if not present:  # every failing test is in a file the change added
                result = BaseRun(decided=True)
                cache.put(key, result)
                return result
            res = _attempt(run, adapter.files(argv, present), tree, "base", notes)
    except Exception as exc:  # noqa: BLE001 - the scratch worktree could not be made
        log.warning("check base worktree failed: %s", exc)
        return BaseRun(decided=False, note=f"the base run failed: {type(exc).__name__}: {exc}")
    if res is None:
        note = notes[0] if notes else "the base run did not finish"
        undecided = BaseRun(decided=False, note=note)
        if note.endswith("timed out"):
            cache.put(key, undecided)
        return undecided
    text = _read_tail(res.output_path, PARSE_TAIL_BYTES)
    found = []
    for rest in _failure_lines(text):
        split = _split_id(rest)
        if split is not None:  # a line we cannot read proves nothing; it is skipped
            found.append(split)
    result = BaseRun(decided=True, failures=tuple(found))
    cache.put(key, result)
    return result


__all__ = [
    "ADAPTERS",
    "AT_BASE",
    "BASE_RUNS",
    "MAX_FAILURES",
    "ONCE",
    "PYTEST",
    "BaseRun",
    "BaseRuns",
    "PytestAdapter",
    "Verdict",
    "adapter_for",
    "judge",
    "judgeable",
    "safe_file",
]
