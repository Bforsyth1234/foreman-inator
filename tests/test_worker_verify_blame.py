"""A whole worker (``fakes.worker_env``) whose Verify is real pytest: a failure that also
happens at the base commit is set aside once the full checks pass without it (the attempt
passes, its saved output and PR say which test and why); a failure the change brings is
still ``failed_checks``, listed before the set-aside one; and the scratch worktree at the
base is removed even when its run raises (``runner.blame`` via
``AttemptSteps._judge_failures``)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from fakes.opencode import Script, edit, say
from fakes.worker_env import Env, passing
from foreman_inator.runner import blame

OLD = "test_old.py::test_broken"
NEW = "test_new.py::test_added"
SEED = {
    "test_old.py": "def test_broken():\n    assert False, 'already broken'\n",
    "test_ok.py": "def test_ok():\n    assert True\n",
    # fails once while a .flake file is there (the change below adds one), then passes
    "test_once.py": "from pathlib import Path\n"
    "def test_once():\n"
    "    p = Path(__file__).with_name('.flake')\n"
    "    if p.exists():\n"
    "        p.unlink()\n"
    "        raise AssertionError('first time')\n",
}


@pytest.fixture(autouse=True)
def _fresh_cache():
    blame.BASE_RUNS.clear()
    yield
    blame.BASE_RUNS.clear()


@pytest.fixture
def env(tmp_path: Path):
    e = Env(tmp_path, verify=f'"{sys.executable}" -m pytest -q', seed_files=SEED)
    yield e
    e.close()


def _saved_output(env: Env, attempt) -> str:
    path = env.tmp / "traces" / str(attempt.ticket_id) / f"attempt-{attempt.id}-verify.log"
    return path.read_text()


def _no_scratch_left(env: Env) -> bool:
    return not list((env.tmp / "worktrees").rglob("scratch-verify-*"))


def test_failure_that_also_fails_at_the_base_passes_verify(env):
    env.label()
    env.once(passing(model_call=False))
    att = env.attempts()[0]
    assert att.tests_passed is True
    assert att.outcome != "failed_checks"
    out = _saved_output(env, att)
    assert f"{OLD}: {blame.AT_BASE}" in out
    assert "The full checks passed without them" in out
    assert att.verify_output_path  # kept: it says what was set aside
    body = env.gh.writes_named("create_draft_pr")[0].args["body"]
    assert "**Passed**" in body
    assert f"Failures set aside, not caused by this change: `{OLD}` ({blame.AT_BASE})" in body
    assert _no_scratch_left(env)


def test_failure_from_the_change_is_failed_checks_and_listed_first(env):
    env.label()
    script = Script(
        [
            edit("test_new.py", "def test_added():\n    assert False, 'new'\n"),
            edit("feature.py", "def feature():\n    return 1\n"),
            say("Done."),
        ]
    )
    env.once(script)
    att = env.attempts()[0]
    assert att.tests_passed is False
    assert att.outcome == "failed_checks"
    assert not env.gh.writes_named("create_draft_pr")
    out = _saved_output(env, att)
    note = out[out.index("foreman-inator: the failures above") :]
    assert note.index(NEW) < note.index(OLD)
    assert "Failures caused by this change (1)" in note
    assert "Not caused by this change (1)" in note
    assert f"{OLD}: {blame.AT_BASE}" in note
    assert _no_scratch_left(env)


def test_base_worktree_is_removed_when_its_run_raises(env):
    worker = env.worker
    real = worker._launch_verify

    def launch(cmd, cwd, **kw):
        if Path(cwd).name.startswith("scratch-verify-"):
            assert Path(cwd).is_dir()
            raise RuntimeError("sandbox-exec died")
        return real(cmd, cwd, **kw)

    worker._launch_verify = launch
    env.label()
    env.once(passing(model_call=False))
    att = env.attempts()[0]
    assert att.outcome == "failed_checks"  # could not tell: the failure stands
    assert "the base run failed: RuntimeError" in _saved_output(env, att)
    assert _no_scratch_left(env)


def test_failure_that_does_not_recur_is_set_aside_using_the_change_files(env):
    env.label()
    env.once(Script([edit(".flake", "x\n"), edit("feature.py", "def feature():\n    return 1\n"),
                     say("Done.")]))  # fmt: skip
    att = env.attempts()[0]
    out = _saved_output(env, att)
    assert att.tests_passed is True, out
    assert f"test_once.py::test_once: {blame.ONCE}" in out
    assert f"{OLD}: {blame.AT_BASE}" in out
