"""Check 2 (changed-line coverage) against real target environments.

The target environment is this project's own (pytest, coverage and pytest-xdist are dev
dependencies); a target repo turns xdist on with ``addopts = "-n 2"``. The "no coverage"
target is a venv with pytest only, from uv's cache (offline). The target repos are plain
folders; ``check_coverage`` runs pytest in them with ``python=`` that interpreter.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from foreman_inator.review import checks as C
from test_reviewer import pytest_only_python

PYPROJECT = '[project]\nname = "calc"\nversion = "0.1.0"\n\n[tool.pytest.ini_options]\n'
OPS = "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"
TESTS = (
    "from calc.ops import add, mul\n\n\n"
    "def test_add():\n    assert add(1, 2) == 3\n\n\n"
    "def test_mul():\n    assert mul(2, 3) == 6\n"
)
# The change: mul (lines 5-6 of calc/ops.py) and its test (lines 8-9).
DIFF = (
    "diff --git a/calc/ops.py b/calc/ops.py\n--- a/calc/ops.py\n+++ b/calc/ops.py\n"
    "@@ -2,0 +3,4 @@\n+\n+\n+def mul(a, b):\n+    return a * b\n"
    "diff --git a/tests/test_ops.py b/tests/test_ops.py\n"
    "--- a/tests/test_ops.py\n+++ b/tests/test_ops.py\n"
    "@@ -5,0 +6,4 @@\n+\n+\n+def test_mul():\n+    assert mul(2, 3) == 6\n"
)


@pytest.fixture(scope="module")
def target_python() -> str:
    """This project's own environment as the target's: pytest, coverage (a dev
    dependency) and pytest-xdist. Without ``-n`` in the target's pytest config xdist is
    inactive and the tests run in one process."""
    return sys.executable


@pytest.fixture(scope="module")
def nocov_python(tmp_path_factory) -> str:
    py = pytest_only_python(tmp_path_factory.mktemp("nocov-env"))
    if py is None:
        pytest.skip("no Python with pytest available offline")
    return py


def _repo(root: Path, addopts: str = "") -> Path:
    repo = root / "repo"
    files = {
        "pyproject.toml": PYPROJECT
        + 'pythonpath = ["."]\n'
        + (f'addopts = "{addopts}"\n' if addopts else ""),
        "calc/__init__.py": "",
        "calc/ops.py": OPS,
        "tests/test_ops.py": TESTS,
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    return repo


def _check(repo: Path, python: str, work: Path, diff: str = DIFF, **kw) -> C.CoverageCheck:
    return C.check_coverage(repo, diff, timeout=120, work_dir=work, python=python, **kw)


def _tree(repo: Path) -> set[str]:
    return {p.relative_to(repo).as_posix() for p in repo.rglob("*") if p.is_file()}


def test_coverage_without_xdist(tmp_path, target_python):
    repo = _repo(tmp_path)
    res = _check(repo, target_python, tmp_path / "work")
    assert res.percent == 100.0 and res.uncovered_functions == (), res


def test_coverage_measures_xdist_workers(tmp_path, target_python):
    """Under pytest-xdist the tests run in worker processes; a plain ``coverage run``
    measured only the controller, so ``mul`` looked untested (a hard finding)."""
    repo = _repo(tmp_path, addopts="-n 2")
    before = _tree(repo)
    res = _check(repo, target_python, tmp_path / "work")
    assert res.percent == 100.0 and res.uncovered_functions == (), res
    assert res.status == "passed"
    # Nothing written into the target outside pytest's own cache.
    caches = (".pytest_cache/", "calc/__pycache__/", "tests/__pycache__/")
    assert {p for p in _tree(repo) - before if not p.startswith(caches)} == set()
    assert any((tmp_path / "work").glob(".coverage"))


def test_xdist_without_subprocess_measurement_is_unknown(tmp_path, target_python, monkeypatch):
    """With no way to measure the workers (an old coverage), the controller's data shows
    ``mul`` never ran: that must be unknown, never an "untested function" finding."""
    monkeypatch.setattr(C, "MIN_SUBPROCESS_COVERAGE", (999, 0))
    repo = _repo(tmp_path, addopts="-n 2")
    res = _check(repo, target_python, tmp_path / "work")
    assert res.percent is None and res.uncovered_functions == (), res
    assert "not measured" in res.reason


def test_genuinely_untested_function_is_still_flagged_under_xdist(tmp_path, target_python):
    repo = _repo(tmp_path, addopts="-n 2")
    ops = OPS + "\n\ndef div(a, b):\n    q = a / b\n    return q\n"
    (repo / "calc/ops.py").write_text(ops)
    diff = DIFF + (
        "diff --git a/calc/ops.py b/calc/ops.py\n--- a/calc/ops.py\n+++ b/calc/ops.py\n"
        "@@ -6,0 +7,5 @@\n+\n+\n+def div(a, b):\n+    q = a / b\n+    return q\n"
    )
    res = _check(repo, target_python, tmp_path / "work", diff)
    assert res.uncovered_functions == ("calc/ops.py:div",), res
    assert res.percent is not None and res.percent < 100


def test_failing_tests_under_coverage_are_unknown(tmp_path, target_python):
    repo = _repo(tmp_path)
    (repo / "tests/test_ops.py").write_text(TESTS + "\n\ndef test_bad():\n    assert False\n")
    res = _check(repo, target_python, tmp_path / "work")
    assert res.percent is None and "did not pass under coverage" in res.reason


def test_unknown_when_target_env_lacks_coverage(tmp_path, nocov_python):
    repo = _repo(tmp_path)
    res = _check(repo, nocov_python, tmp_path / "work")
    assert res.percent is None and "not available" in res.reason


def test_target_coverage_config_cannot_redirect_the_run(tmp_path, target_python):
    """The target's own ``[tool.coverage.run]`` (another data file, no parallel) does not
    steer the run; its report exclusions still apply."""
    repo = _repo(tmp_path, addopts="-n 2")
    (repo / "pyproject.toml").write_text(
        (repo / "pyproject.toml").read_text()
        + '\n[tool.coverage.run]\nparallel = false\ndata_file = "target-data"\n'
        "\n[tool.coverage.report]\nexclude_also = ['return a \\* b']\n"
    )
    res = _check(repo, target_python, tmp_path / "work")
    assert not (repo / "target-data").exists()
    # The body of mul is excluded by the target's report config: only its def is measured.
    assert (res.percent, res.measured_lines) == (100.0, 1), res


# --------------------------------------------------------------------------- trust rule


def test_untrusted_when_no_test_body_ran(tmp_path):
    repo = _repo(tmp_path)
    # Controller-only data: module-level lines of the test file ran (collection), no body.
    report = {"files": {"tests/test_ops.py": {"executed_lines": [1, 4, 8]}}}
    assert "not measured" in C._untrusted(report, repo, [])
    report = {"files": {"tests/test_ops.py": {"executed_lines": [1, 4, 5, 8]}}}
    assert C._untrusted(report, repo, []) == ""


def test_untrusted_when_a_changed_test_did_not_run(tmp_path):
    repo = _repo(tmp_path)
    (repo / "tests/test_other.py").write_text("def test_x():\n    assert True\n")
    report = {
        "files": {
            "tests/test_other.py": {"executed_lines": [1, 2]},
            "tests/test_ops.py": {"executed_lines": [1, 4, 8]},
        }
    }
    assert C._untrusted(report, repo, []) == ""
    assert "tests/test_ops.py" in C._untrusted(report, repo, ["tests/test_ops.py"])


# --------------------------------------------------------------------------- review fixes


def _add(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text)


def test_set_aside_failures_are_deselected(tmp_path, target_python):
    """A test check 1 set aside (it fails at the base too) would make the coverage run
    exit 1 and the figure unknown on every review; it is deselected instead."""
    repo = _repo(tmp_path)
    _add(repo, "tests/test_env.py", "def test_ps():\n    raise PermissionError('ps')\n")
    assert "did not pass" in _check(repo, target_python, tmp_path / "w1").reason
    res = _check(repo, target_python, tmp_path / "w2", set_aside=("tests/test_env.py::test_ps",))
    assert res.percent == 100.0, res


MP_OPS = OPS + "\n\ndef double(x):\n    return 2 * x\n"
MP_DIFF = DIFF + (
    "diff --git a/calc/ops.py b/calc/ops.py\n--- a/calc/ops.py\n+++ b/calc/ops.py\n"
    "@@ -6,0 +7,4 @@\n+\n+\n+def double(x):\n+    return 2 * x\n"
)


@pytest.mark.parametrize("method", ["spawn", "fork"])
def test_multiprocessing_pool_workers_are_measured(tmp_path, target_python, method):
    """``Pool.__exit__`` stops its workers with SIGTERM: without ``sigterm`` in the run's
    config they never save their data and ``double`` looked unexecuted."""
    repo = _repo(tmp_path, addopts="-n 2")
    _add(repo, "calc/ops.py", MP_OPS)
    _add(
        repo,
        "tests/test_pool.py",
        "import multiprocessing as mp\n\nfrom calc import ops\n\n\n"
        "def test_pool():\n"
        f"    with mp.get_context({method!r}).Pool(1) as p:\n"
        "        assert p.map(ops.double, [1]) == [2]\n",
    )
    res = _check(repo, target_python, tmp_path / "work", MP_DIFF)
    # Never a hard finding. A pool worker can still be stopped before it saves its data
    # (a race ``sigterm`` narrows but does not close: seen with spawn on macOS and with
    # fork on Linux CI); the test names the function on an executed line, so it is then
    # reported as unconfirmed, not as untested.
    assert res.uncovered_functions == (), res
    if res.percent == 100.0:
        assert res.unconfirmed_functions == (), res
    else:
        assert res.unconfirmed_functions == ("calc/ops.py:double",), res


def test_function_lost_with_a_killed_child_is_advisory_not_hard(tmp_path, target_python):
    """A child killed with SIGKILL never saves its data; the test that started it names
    the function, so it is reported as unconfirmed, never as a hard finding."""
    repo = _repo(tmp_path)
    ops = OPS + "\n\ndef boom():\n    import os, signal\n    os.kill(os.getpid(), signal.SIGKILL)\n"
    _add(repo, "calc/ops.py", ops)
    _add(
        repo,
        "tests/test_boom.py",
        "import multiprocessing as mp\n\nfrom calc.ops import boom\n\n\n"
        "def test_boom():\n"
        "    p = mp.get_context('spawn').Process(target=boom)\n"
        "    p.start()\n    p.join()\n    assert p.exitcode == -9\n",
    )
    diff = DIFF + (
        "diff --git a/calc/ops.py b/calc/ops.py\n--- a/calc/ops.py\n+++ b/calc/ops.py\n"
        "@@ -6,0 +7,5 @@\n+\n+\n+def boom():\n+    import os, signal\n"
        "+    os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    res = _check(repo, target_python, tmp_path / "work", diff)
    assert res.uncovered_functions == () and res.unconfirmed_functions == ("calc/ops.py:boom",)
    assert C.hard_findings(None, res, None, None) == []
    assert "Not seen running" in res.summary()


def test_tests_using_another_copy_of_the_package_is_unknown(tmp_path, target_python):
    """Tests that import an installed (non-editable) copy never import the worktree's
    file: it must not read as 0% with an untested function."""
    repo = _repo(tmp_path)
    (repo / "pyproject.toml").write_text(PYPROJECT + 'pythonpath = ["vendor"]\n')
    _add(repo, "vendor/calc/__init__.py", "")
    _add(repo, "vendor/calc/ops.py", OPS)
    res = _check(repo, target_python, tmp_path / "work")
    assert res.percent is None and "no lines measured" in res.reason, res
    assert res.not_measured == ("calc/ops.py",)


def test_target_run_omit_is_honoured(tmp_path, target_python):
    repo = _repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        (repo / "pyproject.toml").read_text() + '\n[tool.coverage.run]\nomit = ["calc/ops.py"]\n'
    )
    res = _check(repo, target_python, tmp_path / "work")
    assert res.percent is None and "no changed executable" in res.reason, res


def test_new_functions_skip_abstract_overload_and_placeholders():
    src = (
        "import abc\nfrom typing import overload\n\n\n"
        "class A(abc.ABC):\n"
        "    @abc.abstractmethod\n    def n(self):\n        return 1\n\n"
        "    def todo(self):\n        raise NotImplementedError\n\n"
        '    def doc(self):\n        """Docs."""\n        ...\n\n'
        "@overload\ndef f(x: int) -> int: ...\n"
        "def f(x):\n    return x\n"
    )
    found = [name for name, _ in C.new_functions(src, set(range(1, 30)))]
    assert found == ["f"]


def _pytest_cov_python(root: Path) -> str | None:
    venv = root / "venv"
    py = venv / "bin" / "python"
    try:
        subprocess.run(["uv", "venv", "-q", str(venv)], check=True, capture_output=True)
        subprocess.run(
            ["uv", "pip", "install", "-q", "--offline", "--python", str(py)]
            + ["pytest", "coverage", "pytest-cov"],
            check=True,
            capture_output=True,
            timeout=50,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return str(py)


def test_pytest_cov_in_addopts_is_turned_off(tmp_path):
    """``--cov`` in the target's addopts: pytest-cov would take over measurement (the
    figure was always unknown); the run passes ``--no-cov``."""
    py = _pytest_cov_python(tmp_path)
    if py is None:
        pytest.skip("no Python with pytest-cov available offline")
    repo = _repo(tmp_path, addopts="--cov=calc")
    res = _check(repo, py, tmp_path / "work")
    assert res.percent == 100.0, res
    assert not list(repo.glob(".coverage*"))


# --------------------------------------------------------------------------- second review

DIV_OPS = OPS + "\n\ndef div(a, b):\n    q = a / b\n    return q\n"
DIV_DIFF = DIFF + (
    "diff --git a/calc/ops.py b/calc/ops.py\n--- a/calc/ops.py\n+++ b/calc/ops.py\n"
    "@@ -6,0 +7,5 @@\n+\n+\n+def div(a, b):\n+    q = a / b\n+    return q\n"
)


@pytest.mark.parametrize(
    "tests",
    [
        # imported, never called
        "from calc.ops import add, div, mul\n\n\n"
        "def test_add():\n    assert add(1, 2) == 3\n\n\n"
        "def test_mul():\n    assert mul(2, 3) == 6\n",
        # named in a comment only
        TESTS + "\n\ndef test_todo():\n    # TODO test div\n    assert True\n",
        # named in a string only
        TESTS + "\n\ndef test_todo():\n    assert 'div' != 'mul'\n",
        # ``x.div`` on something that is not the module
        TESTS + "\n\ndef test_other():\n    import operator\n"
        "    assert operator.truediv(4, 2) == 2 and hasattr(operator, 'mod')\n"
        "    class X:\n        div = 1\n    assert X.div == 1\n",
    ],
    ids=["import-only", "comment-only", "string-only", "other-attribute"],
)
def test_backstop_does_not_hide_a_genuinely_untested_function(tmp_path, target_python, tests):
    repo = _repo(tmp_path)
    _add(repo, "calc/ops.py", DIV_OPS)
    _add(repo, "tests/test_ops.py", tests)
    res = _check(repo, target_python, tmp_path / "work", DIV_DIFF)
    assert res.uncovered_functions == ("calc/ops.py:div",), res
    assert res.unconfirmed_functions == ()


def test_backstop_ignores_a_common_name_called_on_another_module(tmp_path, target_python):
    """A new ``run`` while another test file calls ``subprocess.run``."""
    repo = _repo(tmp_path)
    _add(repo, "calc/ops.py", OPS + "\n\ndef run(cmd):\n    out = cmd.strip()\n    return out\n")
    _add(
        repo,
        "tests/test_other.py",
        "import subprocess\nimport sys\n\n\ndef test_sp():\n"
        "    subprocess.run([sys.executable, '-c', 'pass'], check=True)\n",
    )
    diff = DIFF + (
        "diff --git a/calc/ops.py b/calc/ops.py\n--- a/calc/ops.py\n+++ b/calc/ops.py\n"
        "@@ -6,0 +7,5 @@\n+\n+\n+def run(cmd):\n+    out = cmd.strip()\n+    return out\n"
    )
    res = _check(repo, target_python, tmp_path / "work", diff)
    assert res.uncovered_functions == ("calc/ops.py:run",), res


def test_named_in_accepts_only_executed_references_to_the_module(tmp_path):
    repo = tmp_path
    _add(
        repo,
        "tests/test_x.py",
        "from calc import ops\nfrom calc.ops import Box, f as g\n\n\n"
        "def test_a():\n    ops.double(1)\n    g(1)\n    Box.size()\n    ops.never(1)\n",
    )
    report = {"files": {"tests/test_x.py": {"executed_lines": [1, 2, 6, 7, 8]}}}
    named = C._named_in(report, repo)
    assert named("calc/ops.py", "double")  # attribute of the module, executed line
    assert named("calc/ops.py", "f")  # imported as g, g(1) executed
    assert named("calc/ops.py", "Box.size")  # attribute of a class from the module
    assert not named("calc/ops.py", "never")  # line 9 not executed
    assert not named("calc/more.py", "double")  # another module
    assert not named("calc/ops.py", "size")  # a top-level size is not Box.size


def test_unimported_existing_file_is_left_out_and_findings_elsewhere_stand(tmp_path, target_python):
    """``docs/conf.py`` (no test imports it) changes beside a real untested function."""
    repo = _repo(tmp_path)
    _add(repo, "calc/ops.py", DIV_OPS)
    _add(repo, "docs/conf.py", "project = 'calc'\nrelease = '0.2'\n")
    diff = DIV_DIFF + (
        "diff --git a/docs/conf.py b/docs/conf.py\n--- a/docs/conf.py\n+++ b/docs/conf.py\n"
        "@@ -2 +2 @@\n-release = '0.1'\n+release = '0.2'\n"
    )
    res = _check(repo, target_python, tmp_path / "work", diff)
    assert res.uncovered_functions == ("calc/ops.py:div",), res
    assert res.not_measured == ("docs/conf.py",)
    assert "docs/conf.py" in res.summary()


def test_added_file_imported_from_another_copy_is_unknown(tmp_path, target_python):
    """The change adds the module, but the tests import an installed copy: not 0%."""
    repo = _repo(tmp_path)
    (repo / "pyproject.toml").write_text(PYPROJECT + 'pythonpath = ["vendor"]\n')
    _add(repo, "vendor/calc/__init__.py", "")
    _add(repo, "vendor/calc/ops.py", OPS)
    lines = OPS.splitlines()
    diff = (
        "diff --git a/calc/ops.py b/calc/ops.py\n--- /dev/null\n+++ b/calc/ops.py\n"
        f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{x}\n" for x in lines)
    )
    res = _check(repo, target_python, tmp_path / "work", diff)
    assert res.percent is None and "no lines measured" in res.reason, res


def test_added_module_no_test_imports_is_still_flagged(tmp_path, target_python):
    repo = _repo(tmp_path)
    _add(repo, "calc/extra.py", "def lonely(x):\n    return x\n")
    diff = DIFF + (
        "diff --git a/calc/extra.py b/calc/extra.py\n--- /dev/null\n+++ b/calc/extra.py\n"
        "@@ -0,0 +1,2 @@\n+def lonely(x):\n+    return x\n"
    )
    res = _check(repo, target_python, tmp_path / "work", diff)
    assert res.uncovered_functions == ("calc/extra.py:lonely",), res


PS_TESTS = (
    "from calc.ops import div\n\n\ndef test_ps():\n    raise PermissionError('ps')\n\n\n"
    "def test_ps_tree():\n    assert div(4, 2) == 2\n"
)


def test_deselect_prefix_dropping_the_only_caller_is_not_a_hard_finding(tmp_path, target_python):
    """``--deselect tests/test_ps.py::test_ps`` also drops ``test_ps_tree``, the only
    caller of ``div``. Fewer tests ran than check 1's count less the set-aside one."""
    repo = _repo(tmp_path)
    _add(repo, "calc/ops.py", DIV_OPS)
    _add(repo, "tests/test_ps.py", PS_TESTS)
    ids = ("tests/test_ps.py::test_ps",)
    # check 1 ran test_add, test_mul, test_ps (failed) and test_ps_tree: 4.
    res = _check(repo, target_python, tmp_path / "w", DIV_DIFF, set_aside=ids, expected_tests=4)
    assert res.uncovered_functions == () and res.unconfirmed_functions == ("calc/ops.py:div",)
    assert "fewer than check 1" in res.summary()


def test_a_larger_check_1_count_without_a_deselect_keeps_the_hard_finding(tmp_path, target_python):
    """Check 1's command may run more than pytest (pytest then jest: its count is jest's).
    With nothing deselected the counts are not compared, so the finding stays hard."""
    repo = _repo(tmp_path)
    _add(repo, "calc/ops.py", DIV_OPS)
    res = _check(repo, target_python, tmp_path / "w", DIV_DIFF, set_aside=(), expected_tests=500)
    assert res.uncovered_functions == ("calc/ops.py:div",), res
    assert res.unconfirmed_functions == ()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@e", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_target_omit_hides_no_new_function(tmp_path, target_python):
    """A file the target's omit leaves out: its untested new function is advisory."""
    repo = _repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        (repo / "pyproject.toml").read_text() + '\n[tool.coverage.run]\nomit = ["calc/extra.py"]\n'
    )
    _add(repo, "calc/extra.py", "def lonely(x):\n    return x\n")
    diff = DIFF + (
        "diff --git a/calc/extra.py b/calc/extra.py\n--- a/calc/extra.py\n"
        "+++ b/calc/extra.py\n@@ -0,0 +1,2 @@\n+def lonely(x):\n+    return x\n"
    )
    _add(
        repo, "tests/test_extra.py", "import calc.extra\n\n\ndef test_x():\n    assert calc.extra\n"
    )
    res = _check(repo, target_python, tmp_path / "work", diff)
    assert res.percent == 100.0 and res.uncovered_functions == (), res
    assert res.unconfirmed_functions == ("calc/extra.py:lonely",)
    assert "omit/include" in res.summary()


def test_omit_added_by_the_change_itself_is_read_from_the_base(tmp_path, target_python):
    """The writer adds ``omit`` for its own untested file in the same change: the base
    commit's config is used, so the finding stands."""
    repo = _repo(tmp_path)
    _add(repo, "calc/extra.py", "X = 1\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    _add(repo, "calc/extra.py", "X = 1\n\n\ndef lonely(x):\n    return x\n")
    _add(
        repo,
        "tests/test_extra.py",
        "import calc.extra\n\n\ndef test_x():\n    assert calc.extra.X\n",
    )
    (repo / "pyproject.toml").write_text(
        (repo / "pyproject.toml").read_text() + '\n[tool.coverage.run]\nomit = ["calc/extra.py"]\n'
    )
    diff = DIFF + (
        "diff --git a/calc/extra.py b/calc/extra.py\n--- a/calc/extra.py\n"
        "+++ b/calc/extra.py\n@@ -1,0 +2,4 @@\n+\n+\n+def lonely(x):\n+    return x\n"
        "diff --git a/pyproject.toml b/pyproject.toml\n--- a/pyproject.toml\n"
        "+++ b/pyproject.toml\n@@ -7,0 +8,3 @@\n+\n+[tool.coverage.run]\n"
        '+omit = ["calc/extra.py"]\n'
    )
    res = _check(repo, target_python, tmp_path / "w1", diff, base_sha=base)
    assert res.uncovered_functions == ("calc/extra.py:lonely",), res
    # Without the base, the change's own omit would have made it advisory.
    res = _check(repo, target_python, tmp_path / "w2", diff)
    assert res.uncovered_functions == () and res.unconfirmed_functions, res


def test_pytest_cov_disabled_in_addopts_gets_no_no_cov(tmp_path):
    py = _pytest_cov_python(tmp_path)
    if py is None:
        pytest.skip("no Python with pytest-cov available offline")
    repo = _repo(tmp_path, addopts="-p no:pytest_cov")
    res = _check(repo, py, tmp_path / "work")
    assert res.percent == 100.0, res
