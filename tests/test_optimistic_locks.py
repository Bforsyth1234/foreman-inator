"""#196: ``file_locks = "optimistic"``: overlapping tickets run and publish side by side,
the overlap is shown, and after one merges the other is rebased (on the strongest
writer) or re-checked. ``"strict"`` (the default) is today's behaviour.

Unit tests on ``Locks`` and the config, scenario tests on ``fakes.worker_env`` (FakeGitHub
linked to a real bare git repo, the fake OpenCode behind the real driver, a real store).
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from fakes.opencode import Script, edit, say
from fakes.worker_env import REPO, USER, Env, git, passing
from foreman_inator import config as config_mod
from foreman_inator.config import ConfigError
from foreman_inator.db.store import Store
from foreman_inator.locks import (
    Locks,
    overlap_counts,
    overlapped_with,
    record_overlap,
)
from foreman_inator.pr.publisher import OVERLAP_START, render_body
from foreman_inator.tickets.lifecycle import REBASE_CAP, recheck_cursor
from foreman_inator.worker_config_reload import RESTART_FIELDS
from foreman_inator.worker_status import render_status

# --------------------------------------------------------------------------- unit


@pytest.fixture
def store(tmp_path: Path):
    s = Store(tmp_path / "fman.db")
    yield s
    s.close()


def _ticket(store: Store, n: int, files: tuple[str, ...]):
    t = store.create_ticket(
        repo=REPO, issue_number=n, title=f"t{n}", request="", base_branch="main"
    )
    return store.update_ticket(t.id, owned_files=list(files))


def _rows(store: Store) -> dict[str, int | None]:
    return {lk.path: lk.ticket_id for lk in store.list_locks(repo=REPO)}


def test_optimistic_acquire_takes_the_free_paths_and_reports_the_rest(store: Store) -> None:
    locks = Locks(store)
    a = _ticket(store, 1, ("shared.py",))
    b = _ticket(store, 2, ("shared.py", "mine.py"))
    assert locks.may_start(a).ok
    strict = locks.may_start(b)
    assert not strict.ok and strict.blockers == (a.id,) and strict.held == ()  # all or nothing
    r = locks.may_start(b, optimistic=True)
    assert not r.ok and r.blockers == (a.id,) and r.yielded == ()
    assert r.held == ("mine.py",)  # the free path is locked; the contested one stays A's
    assert _rows(store) == {"shared.py": a.id, "mine.py": b.id}


def test_optimistic_never_makes_anyone_yield(store: Store) -> None:
    """A wants what B holds and B wants what A holds: in strict the youngest yields
    everything; in optimistic both keep what they hold."""
    locks = Locks(store)
    a = _ticket(store, 1, ("a.py",))
    b = _ticket(store, 2, ("b.py",))
    assert locks.may_start(a).ok and locks.may_start(b).ok
    locks.acquire(a, ["b.py"], optimistic=True)
    r = locks.acquire(b, ["a.py"], optimistic=True)
    assert r.yielded == () and r.blockers == (a.id,)
    assert _rows(store) == {"a.py": a.id, "b.py": b.id}


def test_flipping_back_to_strict_does_not_crash_or_double_hold(store: Store) -> None:
    locks = Locks(store)
    a = _ticket(store, 1, ("shared.py",))
    b = _ticket(store, 2, ("shared.py", "mine.py"))
    locks.may_start(a, optimistic=True)
    locks.may_start(b, optimistic=True)
    before = _rows(store)
    r = locks.may_start(b)  # strict again: B waits on A for the contested path
    assert not r.ok and r.blockers == (a.id,) and r.held == ("mine.py",)
    assert [w.ticket_id for w in locks.waiting(REPO)] == [b.id]
    assert _rows(store) == before  # one holder per path, nothing moved
    assert locks.release(a) == 1
    assert locks.may_start(b).ok
    assert _rows(store) == {"shared.py": b.id, "mine.py": b.id}


def test_overlaps_are_recorded_on_both_sides_once(store: Store) -> None:
    a = _ticket(store, 1, ())
    b = _ticket(store, 2, ())
    c = _ticket(store, 3, ())
    assert record_overlap(store, b, [a.id]) == (a.id,)
    assert record_overlap(store, b, [a.id]) == ()  # already known
    assert record_overlap(store, c, [a.id, b.id]) == (a.id, b.id)
    assert overlapped_with(store, a) == (b.id, c.id)
    assert overlapped_with(store, b) == (a.id, c.id)
    assert overlap_counts(store) == (3, 0)


def test_config_key_validation_and_round_trip(tmp_path: Path) -> None:
    assert config_mod.Config().file_locks == "strict"
    cfg = config_mod.from_dict({"file_locks": "optimistic"})
    assert cfg.file_locks == "optimistic"
    assert config_mod.to_dict(cfg)["file_locks"] == "optimistic"
    assert config_mod.from_dict(config_mod.to_dict(cfg)).file_locks == "optimistic"
    path = tmp_path / "config.toml"
    config_mod.save(cfg, path)
    assert config_mod.load(path).file_locks == "optimistic"
    with pytest.raises(ConfigError, match="file_locks must be one of strict, optimistic"):
        config_mod.from_dict({"file_locks": "loose"})
    with pytest.raises(ConfigError):
        config_mod.from_dict({"file_locks": True})
    assert "file_locks" not in RESTART_FIELDS  # a reload applies it (read per decision)


def test_strongest_writer_is_the_first_model_of_the_top_tier() -> None:
    cfg = config_mod.Config(models=config_mod.local_tier2_models())
    top = cfg.strongest_writer()
    assert top is not None and top.tier == 3 and top == cfg.models_for_tier(3)[0]
    local = cfg.strongest_writer(local_only=True)
    assert local is not None and local.kind == "local"
    assert local.tier == max(m.tier for m in cfg.models if m.kind == "local")


def test_pr_body_names_overlapping_prs_only_when_there_are_some(store: Store) -> None:
    t = _ticket(store, 1, ())
    att = store.add_attempt(t.id, model="m", tier=1, trigger="first")
    plain = render_body(t, [att], att)
    assert OVERLAP_START not in plain and render_body(t, [att], att, overlaps=()) == plain
    body = render_body(t, [att], att, overlaps=((7, 12), (8, None)))
    assert "PR #12 (issue #7), issue #8 (no PR yet)" in body


# --------------------------------------------------------------------------- scenarios


def make_env(tmp_path: Path, mode: str, **kw) -> Env:
    return Env(tmp_path, parallel=kw.pop("parallel", 2), file_locks=mode, **kw)


def run_two(e: Env, b_script: Script) -> tuple[int, int]:
    """Ticket A changes feature.py and reaches review; then ticket B, whose issue names
    feature.py too, gets its turn."""
    a = e.label("First", "Change `feature.py`.")
    e.once(passing(model_call=False))
    assert e.ticket(a).column == "testing"
    b = e.label("Second", "Also change `feature.py`.")
    e.once(b_script)
    return a, b


B_CHANGE = passing("def feature():\n    return 2\n", model_call=False)


def body_of(e: Env, n: int) -> str:
    return e.gh.get_pr(REPO, e.ticket(n).pr_number).body or ""


@pytest.mark.parametrize("mode", ["strict", "optimistic"])
def test_strict_waits_optimistic_runs_both(tmp_path: Path, mode: str) -> None:
    e = make_env(tmp_path, mode)
    try:
        a, b = run_two(e, B_CHANGE)
        ta, tb = e.ticket(a), e.ticket(b)
        text = render_status(e.store, config=e.worker.config)
        if mode == "strict":
            assert not e.attempts(b) and tb.pr_number is None
            assert f"WAITING: on files held by ticket(s) #{ta.id}" in text
            assert "OVERLAPS" not in text and "File locks:" not in text
            return
        assert tb.column == "testing" and tb.pr_number is not None
        assert tb.pr_number != ta.pr_number
        heads = {e.gh.get_pr(REPO, t.pr_number).head_ref for t in (ta, tb)}
        assert heads == {f"fman/issue-{a}/a1", f"fman/issue-{b}/a1"}  # own branch each
        assert "WAITING: on files held" not in text
        assert f"OVERLAPS: ticket #{tb.id} (PR #{tb.pr_number})" in text  # on A's line
        assert f"OVERLAPS: ticket #{ta.id} (PR #{ta.pr_number})" in text  # on B's line
        assert "File locks: optimistic; 2 ticket(s) ran beside" in text
        assert f"PR #{ta.pr_number} (issue #{a})" in body_of(e, b)
        assert f"PR #{tb.pr_number} (issue #{b})" in body_of(e, a)  # updated when B opened
    finally:
        e.close()


def land(e: Env, n: int) -> str:
    """The user merges ticket ``n``'s PR and its change lands on main of the remote."""
    head = e.gh.get_pr(REPO, e.ticket(n).pr_number).head_sha
    e.gh.merge_pr(REPO, e.ticket(n).pr_number, by=USER)
    git("update-ref", "refs/heads/main", head, cwd=e.remote)
    return head


MARKERS_LEFT = Script([edit("status.txt", "pass\n"), say("Done.")])
RESOLVED = Script(
    [edit("feature.py", "def feature():\n    return 2\n"), edit("status.txt", "pass\n"), say("Ok.")]
)


@pytest.mark.parametrize("mode", ["strict", "optimistic"])
def test_conflict_after_merge_rebases_on_the_top_tier_only_in_optimistic(
    tmp_path: Path, mode: str
) -> None:
    """Both run under optimistic; then the key stays (or is flipped back to strict). A
    merges, B conflicts: the rebase attempt runs on the strongest writer in optimistic,
    on B's own model in strict."""
    e = make_env(tmp_path, "optimistic")
    try:
        a, b = run_two(e, B_CHANGE)
        (b1,) = e.attempts(b)
        if mode == "strict":
            e.worker.config = replace(e.worker.config, file_locks="strict")
        land(e, a)
        e.once()
        assert e.ticket(a).column == "done"
        e.gh.set_conflict_state(REPO, e.ticket(b).pr_number, False)
        e.once(RESOLVED)
        b1, b2 = e.attempts(b)
        assert b2.trigger == "rebase" and b2.tests_passed
        top = e.config.strongest_writer()
        assert top is not None and top.tier == 3 and b1.tier < 3
        if mode == "strict":
            assert (b2.model, b2.tier) == (b1.model, b1.tier)
            assert overlap_counts(e.store)[1] == 0
        else:
            assert (b2.model, b2.tier) == (top.name, 3)
            assert e.driver.endpoints[-1] == top.name
            assert overlap_counts(e.store) == (2, 1)
            text = render_status(e.store, config=e.worker.config)
            assert "1 rebase attempt(s) after an allowed overlap" in text
        assert e.ticket(b).column == "testing"
    finally:
        e.close()


def test_rebase_cap_still_flags_after_an_overlap(tmp_path: Path) -> None:
    e = make_env(tmp_path, "optimistic")
    try:
        a, b = run_two(e, B_CHANGE)
        land(e, a)
        e.once()
        e.gh.set_conflict_state(REPO, e.ticket(b).pr_number, False)
        e.once(MARKERS_LEFT)  # rebase attempt 1 leaves the markers in
        e.once(MARKERS_LEFT)  # rebase attempt 2 too
        e.once()
        rebases = [x for x in e.attempts(b) if x.trigger == "rebase"]
        assert len(rebases) == REBASE_CAP
        assert all(x.tier == 3 and x.outcome == "failed_checks" for x in rebases)
        t = e.ticket(b)
        assert t.flag_reason and t.flag_reason.startswith("rebase_cap")
        assert overlap_counts(e.store) == (2, REBASE_CAP)
    finally:
        e.close()


def test_clean_merge_after_an_overlap_gets_the_recheck(tmp_path: Path) -> None:
    """B's issue names feature.py (A's file) but B changes other.py: once A lands, B
    still merges cleanly and gets #194's re-check on the new base, no model call."""
    e = make_env(tmp_path, "optimistic")
    try:
        b_other = Script([edit("status.txt", "pass\n"), edit("other.py", "y = 1\n"), say("Ok.")])
        a, b = run_two(e, b_other)
        tb = e.ticket(b)
        assert tb.column == "testing" and overlapped_with(e.store, tb) == (e.ticket(a).id,)
        (b1,) = e.attempts(b)
        main = land(e, a)
        e.once()
        e.gh.set_conflict_state(REPO, tb.pr_number, True)
        prompts = len(e.driver.prompts)
        e.once()
        assert e.store.get_cursor(REPO, recheck_cursor(tb.id)) == f"{b1.id}:{main}"
        assert e.attempts(b) == [b1] and len(e.driver.prompts) == prompts
        assert e.ticket(b).column == "testing" and not e.ticket(b).flag_reason
    finally:
        e.close()


def _wait_idle(e: Env, timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with e.worker._lock:
            if not e.worker._running:
                return
        time.sleep(0.05)
    raise AssertionError("jobs did not finish")


def test_optimistic_runs_overlapping_attempts_at_the_same_time(tmp_path: Path) -> None:
    e = make_env(tmp_path, "optimistic")
    try:
        e.oc.set_script(passing(model_call=False))
        e.driver.barrier = threading.Barrier(2)  # both attempts must be running together
        e.label("First", "Change `feature.py`.")
        e.label("Second", "Also change `feature.py`.")
        for _ in range(2):  # route both, then attempt both
            e.worker.poll_and_handle()
            e.worker.dispatch(inline=False)
            _wait_idle(e)
        assert e.driver.max_in_flight == 2
    finally:
        e.close()


def test_max_parallel_per_repo_still_limits(tmp_path: Path) -> None:
    e = make_env(tmp_path, "optimistic", parallel=1)
    try:
        e.oc.set_script(passing(model_call=False))
        e.driver.gate = threading.Event()  # hold the first attempt while we look
        e.label("First", "Change `feature.py`.")
        e.label("Second", "Also change `feature.py`.")
        e.worker.poll_and_handle()
        e.worker.dispatch(inline=False)
        _wait_idle(e)  # routing
        e.worker.dispatch(inline=False)
        deadline = time.monotonic() + 20
        while not e.driver.in_flight and time.monotonic() < deadline:
            time.sleep(0.05)
        e.worker.dispatch(inline=False)  # the repo's one slot is taken
        with e.worker._lock:
            assert len(e.worker._running) == 1
        e.driver.gate.set()
        _wait_idle(e)
        assert e.driver.max_in_flight == 1
    finally:
        e.close()


def test_open_pr_cap_still_applies(tmp_path: Path) -> None:
    e = make_env(tmp_path, "optimistic", max_open_prs_per_repo=1)
    try:
        a, b = run_two(e, B_CHANGE)
        (b1,) = e.attempts(b)
        assert b1.tests_passed and e.ticket(b).pr_number is None  # waits at the cap
        assert e.ticket(b).column == "in_progress"
    finally:
        e.close()
