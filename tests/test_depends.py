"""Issue dependencies (``Depends on #N`` / ``Blocked by #N``): the parser, the hold in the
queue, the ``WAITING:`` line, the ``dependency`` flags, and persistence.

The scenarios run a whole worker against ``fakes.worker_env`` (real git remote, real
store), with ``max_parallel_per_repo = 2`` so that, without the hold, a dependent issue
would run beside the issue it depends on.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from fakes.opencode import Script, bash, say
from fakes.worker_env import REPO, USER, Env, git
from foreman_inator.tickets.depends import parse_dependencies
from foreman_inator.worker_status import render_status

# --------------------------------------------------------------------------- parser


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("Depends on #124", (124,)),
        ("depends on #124.", (124,)),
        ("Blocked by #124", (124,)),
        ("BLOCKED BY: #7", (7,)),
        (
            "Part 2 of 4 of #122. **Depends on #124** (the `kind` column on attempts); "
            "do not start before that is merged.",
            (124,),
        ),
        ("__Depends on__ #124", (124,)),
        ("**Blocked by:** #124", (124,)),
        ("Depends on #124, #125", (124, 125)),
        ("Depends on #124 and #125", (124, 125)),
        ("Depends on #124, and #125 & #126", (124, 125, 126)),
        ("Depends on #125\nBlocked by #124", (124, 125)),
        ("Depends on acme/widgets#124", (124,)),  # names this repo
        ("Depends on #124 and other/repo#5", (124,)),
        ("Depends on #7, #7", (7,)),
    ],
)
def test_parser_accepts(text: str, want: tuple[int, ...]) -> None:
    assert parse_dependencies(text, repo=REPO, own=200) == want


@pytest.mark.parametrize(
    "text",
    [
        "Part 2 of 4 of #122.",
        "See #50 for context.",
        "Refs #12",
        "Related to #12; closes #13",
        "Depends on other/repo#124",  # cross-repo: ignored, never waited on
        "This is not blocked by #12",
        "It depends on whether #12 lands",
        "```\nDepends on #124\n```",  # fenced code is not read
        "Write `Depends on #124` in the body",  # nor inline code
        "Depends on #200",  # the issue itself
        "Depends on #0",
        "",
    ],
)
def test_parser_rejects(text: str) -> None:
    assert parse_dependencies(text, repo=REPO, own=200) == ()


# --------------------------------------------------------------------------- helpers


@pytest.fixture
def env(tmp_path: Path):
    e = Env(tmp_path, parallel=2)
    yield e
    e.close()


#: Each attempt writes its own ``mod_<issue>.py`` and passes, so tickets never share a file.
OWN_FILE = Script(
    [
        bash('n=$(basename "$PWD" | cut -d- -f2); echo "x = $n" > "mod_$n.py"'),
        bash("echo pass > status.txt"),
        say("Done."),
    ]
)


def runs(env: Env, times: int = 4) -> None:
    for _ in range(times):
        env.once(OWN_FILE)


def status(env: Env) -> str:
    return render_status(env.store, config=env.config)


def merge_for_real(env: Env, n: int) -> str:
    """The user merges issue ``n``'s PR: on the fake GitHub and on the real remote (so a
    later worktree cut from ``main`` contains it). Returns the new ``main`` sha."""
    t = env.ticket(n)
    head = env.gh.get_pr(REPO, t.pr_number).head_ref
    clone = env.tmp / f"merge-{n}"
    git("clone", "-q", str(env.remote), str(clone), cwd=env.tmp)
    git("merge", "-q", "--no-ff", "--no-edit", f"origin/{head}", cwd=clone)
    git("push", "-q", "origin", "main", cwd=clone)
    env.gh.merge_pr(REPO, t.pr_number, by=USER)
    return git("rev-parse", "HEAD", cwd=clone)


def edit_body(env: Env, n: int, body: str) -> None:
    item = env.gh._item(REPO, n)
    item.body = body
    item.updated_at = env.gh.clock()


def get_issue_calls(env: Env, n: int) -> int:
    return sum(1 for c in env.gh.calls if c.method == "get_issue" and c.args["number"] == n)


def comments_with(env: Env, n: int, text: str) -> list[str]:
    return [c for c in env.issue_comments(n) if text in c]


# --------------------------------------------------------------------------- hold + start


def test_unmerged_dependency_holds_the_ticket_then_it_starts_from_the_merged_base(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    a = env.label("Part 1", "Change `feature.py`.")
    b = env.label("Part 2", f"Part 2 of 4 of #99. **Depends on #{a}** (part 1). Touch `b.py`.")
    caplog.set_level(logging.INFO, logger="foreman_inator.worker")
    runs(env)
    tb = env.ticket(b)
    assert tb.depends_on == (a,)
    assert env.ticket(a).column == "testing"
    assert not env.attempts(b) and tb.routed_tier is None and tb.flag_reason is None
    assert not env.store.list_locks(ticket_id=tb.id)  # a waiting ticket holds no locks
    assert f"WAITING: on issue #{a} (not merged yet)" in status(env)
    waits = [r for r in caplog.records if f"waiting on issue #{a}" in r.getMessage()]
    assert len(waits) == 1  # logged once, not every poll

    sha = merge_for_real(env, a)
    runs(env)
    assert env.ticket(a).column == "done"
    (b1,) = env.attempts(b)
    assert b1.trigger == "first" and b1.base_commit == sha
    assert "WAITING: on issue" not in status(env)


def test_ticket_without_dependencies_starts_beside_a_mentioned_issue(env: Env) -> None:
    a = env.label("Part 1", "Change `feature.py`.")
    b = env.label("Part 2", f"Part 2 of 4 of #{a}. See #{a}. Refs #{a}. Touch `b.py`.")
    runs(env, times=3)
    assert env.ticket(b).depends_on == ()
    assert len(env.attempts(b)) == 1 and len(env.attempts(a)) == 1
    assert not env.store.query("SELECT name FROM poll_cursors WHERE name LIKE 'dep:%'")
    assert "WAITING: on issue" not in status(env)


def test_dependency_with_no_ticket_waits_then_starts_when_closed_completed(env: Env) -> None:
    d = env.gh.create_issue(REPO, "Do it by hand", "Manual work.", author=USER)
    b = env.label("Later", f"Blocked by #{d}.")
    runs(env)
    assert not env.attempts(b)
    assert f"WAITING: on issue #{d} (not merged yet; no `agent` label" in status(env)
    reads = get_issue_calls(env, d)
    assert reads <= 1  # at most one read (here the listing had it), then cached
    runs(env)
    assert get_issue_calls(env, d) == reads  # no read per waiting poll
    env.gh.close_issue_as(REPO, d, by=USER, reason="completed")
    runs(env)
    assert len(env.attempts(b)) == 1
    assert get_issue_calls(env, d) == reads  # the close came from the listing


def test_dependency_state_survives_a_restart(env: Env) -> None:
    a = env.label("Part 1", "Change `feature.py`.")
    b = env.label("Part 2", f"Depends on #{a}. Touch `b.py`.")
    runs(env)
    env.restart()
    runs(env)
    assert env.store.get_ticket(env.ticket(b).id).depends_on == (a,)
    assert not env.attempts(b)
    assert f"WAITING: on issue #{a} (not merged yet)" in status(env)
    merge_for_real(env, a)
    env.restart()
    runs(env)
    assert len(env.attempts(b)) == 1


def test_edited_body_is_parsed_again(env: Env) -> None:
    a = env.label("Part 1", "Change `feature.py`.")
    b = env.label("Part 2", "Touch `b.py`.")
    env.worker.poll_and_handle()  # both tickets exist; nothing started yet
    assert env.ticket(b).depends_on == ()
    edit_body(env, b, f"Touch `b.py`. Depends on #{a}.")
    env.worker.poll_and_handle()
    assert env.ticket(b).depends_on == (a,)
    runs(env)
    assert not env.attempts(b)
    edit_body(env, b, "Touch `b.py`.")
    runs(env)
    assert env.ticket(b).depends_on == () and len(env.attempts(b)) == 1


# --------------------------------------------------------------------------- flags


def test_dependency_closed_not_planned_flags_and_reopening_clears(env: Env) -> None:
    d = env.gh.create_issue(REPO, "Maybe", "Perhaps.", author=USER)
    b = env.label("Later", f"Depends on #{d}.")
    runs(env, times=2)
    env.gh.close_issue_as(REPO, d, by=USER, reason="not_planned")
    runs(env)
    tb = env.ticket(b)
    assert tb.flag_reason == f"dependency: #{d} was closed as not planned"
    assert not env.attempts(b)
    assert f"FLAGGED: dependency: #{d} was closed as not planned" in status(env)
    (comment,) = comments_with(env, b, "can never be met")
    assert "Fix the `Depends on` line" in comment
    env.gh.reopen_issue_as(REPO, d, by=USER)
    runs(env, times=2)
    tb = env.ticket(b)
    assert tb.flag_reason is None and not env.attempts(b)
    assert f"WAITING: on issue #{d}" in status(env)


def test_dropped_dependency_flags(env: Env) -> None:
    a = env.label("Part 1", "Change `feature.py`.")
    b = env.label("Part 2", f"Depends on #{a}. Touch `b.py`.")
    runs(env, times=2)
    env.gh.remove_label_as(REPO, a, "agent", by=USER)
    runs(env)
    assert env.ticket(a).column == "dropped"
    assert env.ticket(b).flag_reason == (
        f"dependency: #{a}'s ticket was dropped without a merge (the issue is still open)"
    )
    assert not env.attempts(b)


def test_missing_dependency_flags(env: Env) -> None:
    b = env.label("Later", "Depends on #999.")
    runs(env, times=2)
    assert env.ticket(b).flag_reason == f"dependency: #999 does not exist in {REPO}"
    assert len(comments_with(env, b, "can never be met")) == 1
    runs(env, times=2)
    assert len(comments_with(env, b, "can never be met")) == 1  # once, not every poll
    assert not env.attempts(b)


def test_two_issue_cycle_flags_the_younger_and_fixing_it_unblocks(env: Env) -> None:
    a = env.label("A", "Depends on #2. Change `feature.py`.")
    b = env.label("B", "Blocked by #1. Touch `b.py`.")
    assert (a, b) == (1, 2)
    runs(env)
    assert env.ticket(b).flag_reason == "dependency: dependency cycle #2 → #1 → #2"
    assert env.ticket(a).flag_reason is None
    assert not env.attempts(a) and not env.attempts(b)
    assert "WAITING: on issue #2 (not merged yet)" in status(env)
    edit_body(env, b, "Touch `b.py`.")  # the user drops B's declaration
    runs(env)
    assert env.ticket(b).flag_reason is None and len(env.attempts(b)) == 1
    assert not env.attempts(a)  # A still waits for B's merge


def test_three_issue_cycle_flags_one_ticket_and_nothing_runs(env: Env) -> None:
    for i, dep in ((1, 2), (2, 3), (3, 1)):
        assert env.label(f"Issue {i}", f"Depends on #{dep}.") == i
    runs(env)
    flags = {n: env.ticket(n).flag_reason for n in (1, 2, 3)}
    assert flags == {1: None, 2: None, 3: "dependency: dependency cycle #3 → #1 → #2 → #3"}
    assert not any(env.attempts(n) for n in (1, 2, 3))
    edit_body(env, 1, "No dependency now.")
    runs(env)
    assert len(env.attempts(1)) == 1 and env.ticket(3).flag_reason is None
    assert not env.attempts(2) and not env.attempts(3)
