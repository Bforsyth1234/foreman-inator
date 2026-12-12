"""#194: a PR whose base branch moved without a conflict gets its checks re-run on the
change replayed onto the new base, with no model call.

Scenario tests on ``fakes.worker_env`` (FakeGitHub linked to a real bare git repo, real
worktrees and pushes, the fake OpenCode behind the real driver). The base moves by a real
push to ``main`` on the "GitHub" remote; GitHub's ``mergeable`` is set to ``true`` by hand
("behind but clean"). Re-check verify runs are told apart from attempts' by their output
file (``recheck-...-verify.log``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fakes.opencode import Script, bash, say
from fakes.worker_env import REPO, VERIFY, Env, git, passing
from foreman_inator import config as config_mod
from foreman_inator.tickets import lifecycle
from foreman_inator.tickets.lifecycle import (
    REBASE_CAP,
    BaseMoved,
    IllegalTransition,
    RecheckFailed,
    Transition,
    apply,
    recheck_cursor,
)
from foreman_inator.tickets.lifecycle import Action as A
from foreman_inator.worker_queue import Job, _Running
from foreman_inator.worker_rebase import recheck_key
from foreman_inator.worker_status import render_status

#: Fails, with a marker line, once the base branch gains ``breaks.txt``.
VERIFY_BREAKS = VERIFY + '; test ! -e breaks.txt || { echo "BREAKS-FILE-ON-BASE"; exit 1; }'


@pytest.fixture
def env(tmp_path: Path):
    e = Env(tmp_path)
    yield e
    e.close()


def in_testing(env: Env) -> int:
    """One ticket whose first attempt passed, was published and AI-approved."""
    n = env.label()
    env.once(passing(model_call=False))
    t = env.ticket(n)
    assert t.column == "testing" and not t.flag_reason, t.flag_reason
    assert len(env.reviews(n)) == 1
    return n


def move_base(env: Env, name: str, text: str = "x\n", *, clean: bool = True) -> str:
    """Someone pushes to main; GitHub then says the PR merges cleanly (``clean``)."""
    seed = env.tmp / "seed"
    git("pull", "-q", str(env.remote), "main", cwd=seed)
    (seed / name).write_text(text)
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", f"base moved: {name}", cwd=seed)
    git("push", "-q", str(env.remote), "HEAD:main", cwd=seed)
    if clean:
        env.gh.set_conflict_state(REPO, env.ticket().pr_number, True)
    return git("rev-parse", "HEAD", cwd=seed)


def spy_rechecks(env: Env) -> list[Path]:
    """Record the output file of every re-check verify run (attempts' runs not)."""
    runs: list[Path] = []
    real = env.worker._launch_verify

    def spy(*args, **kw):
        out = Path(kw["output_path"])
        if out.name.startswith("recheck-"):
            runs.append(out)
        return real(*args, **kw)

    env.worker._launch_verify = spy  # type: ignore[method-assign]
    return runs


def pr_head(env: Env, n: int = 1) -> str:
    return env.gh.get_pr(REPO, env.ticket(n).pr_number).head_sha


# --------------------------------------------------------------------------- scenarios


def test_base_moved_and_checks_pass_updates_the_branch_and_counts_nothing(env: Env) -> None:
    n = in_testing(env)
    runs = spy_rechecks(env)
    (a1,) = env.attempts(n)
    old_head, prompts = pr_head(env, n), len(env.driver.prompts)
    main = move_base(env, "other.py")
    env.once()
    assert len(runs) == 1
    head = pr_head(env, n)
    assert head != old_head
    assert git("rev-parse", f"{head}~1", cwd=env.remote) == main  # on the new base
    files = git("ls-tree", "-r", "--name-only", head, cwd=env.remote).split()
    assert "other.py" in files and "feature.py" in files
    t = env.ticket(n)
    assert t.column == "testing" and not t.flag_reason
    assert env.attempts(n) == [a1]  # no attempt: not escalation's, not REBASE_CAP's
    assert env.worker.history(t).attempts == (a1,)
    assert len(env.driver.prompts) == prompts  # no model call
    assert env.store.get_cursor(REPO, recheck_cursor(t.id)) == f"{a1.id}:{main}"
    assert env.store.get_cursor(REPO, recheck_key(t.id)) == ""
    env.once()
    env.once()
    assert len(runs) == 1  # that base head is not re-checked again


def test_base_moved_and_checks_fail_starts_a_rebase_attempt_with_the_output(
    env: Env,
) -> None:
    env.store.set_verify_command(REPO, VERIFY_BREAKS)
    n = in_testing(env)
    runs = spy_rechecks(env)
    old_head = pr_head(env, n)
    main = move_base(env, "breaks.txt")
    env.once()
    assert len(runs) == 1 and "BREAKS-FILE-ON-BASE" in runs[0].read_text()
    t = env.ticket(n)
    assert t.column == "in_progress" and not t.flag_reason
    assert pr_head(env, n) == old_head  # nothing pushed on a failure
    assert "RE-CHECK FAILED: on main at " + main[:12] in render_status(env.store)
    env.once(Script([bash("rm breaks.txt"), bash("echo pass > status.txt"), say("Fixed.")]))
    a1, a2 = env.attempts(n)
    assert (a2.trigger, a2.model, a2.tier) == ("rebase", a1.model, a1.tier)
    prompt = env.driver.prompts[-1]
    assert "BREAKS-FILE-ON-BASE" in prompt and "CHECK OUTPUT" in prompt
    assert a2.tests_passed and env.ticket(n).column == "testing"
    assert lifecycle.count_rebase_attempts(env.attempts(n)) == 1
    assert "RE-CHECK FAILED" not in render_status(env.store)  # the rebase replaced it
    env.once()
    assert len(runs) == 1  # the rebase attempt's base is the new base: nothing to re-check


def test_base_unchanged_runs_nothing(env: Env) -> None:
    n = in_testing(env)
    runs = spy_rechecks(env)
    head = pr_head(env, n)
    env.gh.set_conflict_state(REPO, env.ticket(n).pr_number, True)
    env.once()
    env.once()
    assert runs == [] and pr_head(env, n) == head
    assert env.store.get_cursor(REPO, recheck_cursor(env.ticket(n).id)) is None


def test_base_moving_twice_before_the_recheck_runs_rechecks_the_latest_once(env: Env) -> None:
    n = in_testing(env)
    runs = spy_rechecks(env)
    first = move_base(env, "one.py")
    env.worker.poll_and_handle()  # queued, no job yet
    tid = env.ticket(n).id
    assert env.store.get_cursor(REPO, recheck_key(tid)).endswith(first)
    second = move_base(env, "two.py")
    env.worker.poll_and_handle()
    assert env.store.get_cursor(REPO, recheck_key(tid)).endswith(second)
    env.once()
    assert len(runs) == 1 and second[:12] in runs[0].name
    assert git("rev-parse", f"{pr_head(env, n)}~1", cwd=env.remote) == second
    env.once()
    assert len(runs) == 1


def test_a_running_job_blocks_the_recheck_and_is_not_cancelled(env: Env) -> None:
    n = in_testing(env)
    runs = spy_rechecks(env)
    tid = env.ticket(n).id
    run = _Running(Job(REPO, tid, "review"))  # e.g. an AI review still running
    env.worker._running[tid] = run
    move_base(env, "other.py")
    env.worker.poll_and_handle()
    assert env.worker.recheck_pending(env.ticket(n))
    assert not run.cancel.is_set()  # START_RECHECK waits; it never cancels the job
    env.worker.dispatch(inline=True)
    assert runs == []
    del env.worker._running[tid]
    env.worker.dispatch(inline=True)
    assert len(runs) == 1 and env.ticket(n).column == "testing"


def test_the_ai_review_of_the_pr_goes_before_the_recheck(tmp_path: Path) -> None:
    """With GitHub CI read, the passed attempt waits at the CI gate with no review row:
    its ``review`` job is due, and a pending re-check waits behind it."""
    e = Env(tmp_path, ci=True)
    try:
        n = e.label()
        e.once(passing(model_call=False))
        t = e.ticket(n)
        assert t.column == "testing" and e.reviews(n) == []
        e.store.set_cursor(REPO, f"{e.attempts(n)[0].id}:abc", recheck_key(t.id))
        assert e.worker.recheck_pending(t)
        assert e.worker.job_for(t) == "review"
    finally:
        e.close()


def test_status_shows_a_pending_recheck(env: Env) -> None:
    n = in_testing(env)
    main = move_base(env, "other.py")
    env.worker.poll_and_handle()
    assert f"RE-CHECK: on main at {main[:12]}" in render_status(env.store)
    env.worker.dispatch(inline=True)
    assert "RE-CHECK" not in render_status(env.store)
    assert env.ticket(n).column == "testing"


def test_config_key_off_rechecks_nothing(tmp_path: Path) -> None:
    e = Env(tmp_path, recheck_on_base_move=False)
    try:
        n = in_testing(e)
        runs = spy_rechecks(e)
        head = pr_head(e, n)
        move_base(e, "other.py")
        e.once()
        e.once()
        assert runs == [] and pr_head(e, n) == head
        assert e.store.get_cursor(REPO, recheck_cursor(e.ticket(n).id)) is None
    finally:
        e.close()


def test_config_key_defaults_on_validates_and_round_trips() -> None:
    assert config_mod.Config().recheck_on_base_move is True
    cfg = config_mod.from_dict({"recheck_on_base_move": False})
    assert cfg.recheck_on_base_move is False
    assert config_mod.to_dict(cfg)["recheck_on_base_move"] is False
    assert config_mod.from_dict(config_mod.to_dict(cfg)).recheck_on_base_move is False
    with pytest.raises(config_mod.ConfigError):
        config_mod.from_dict({"recheck_on_base_move": "yes"})


# --------------------------------------------------------------------------- lifecycle


def test_lifecycle_transitions() -> None:
    moved = BaseMoved(REPO, 1, ticket_id=1, pr_number=2, attempt_id=3, base_sha="b")
    assert apply("testing", moved) == Transition("testing", (A.START_RECHECK,))
    failed = RecheckFailed(1, 2, rebases_done=0)
    assert apply("testing", failed) == Transition("in_progress", (A.START_REBASE,))
    capped = RecheckFailed(1, 2, rebases_done=REBASE_CAP)
    assert apply("testing", capped) == Transition("testing", (A.FLAG_TICKET,))
    assert capped.reason.startswith("rebase_cap: PR #2 fails its checks")
    for column in (None, "todo", "in_progress", "done", "dropped"):
        for ev in (moved, failed):
            with pytest.raises(IllegalTransition):
                apply(column, ev)
