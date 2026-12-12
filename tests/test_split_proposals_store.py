"""Store support for split proposals (#176, migration 020)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from foreman_inator.db import store as store_mod
from foreman_inator.db.store import (
    NotFoundError,
    SplitAcceptance,
    SplitIssue,
    SplitProposal,
    SplitSubIssue,
    Store,
    StoreError,
    load_migrations,
)
from foreman_inator.tickets.decompose import SubIssue

NOW = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)

#: A proposal as the worker hands it over: the model's sub-issues, cleaned.
SUBS = (
    SubIssue(
        "Polling to webhooks",
        "Replace the poller.\n\nDone when test_webhooks passes.",
        ("src/poller.py", "tests/test_webhooks.py"),
    ),
    SubIssue("Retries", "Retry a failed delivery three times."),
    SubIssue("Docs", "Document the new settings.", ("docs/sync.md",)),
)
STORED = tuple(SplitSubIssue(i, s.title, s.body, s.files) for i, s in enumerate(SUBS, 1))


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "f.db", clock=lambda: NOW)
    yield s
    s.close()


def _ticket(s: Store, issue: int = 5, repo: str = "me/toy") -> store_mod.Ticket:
    return s.create_ticket(
        repo=repo,
        issue_number=issue,
        title="Rewrite the sync engine",
        request="Replace polling with webhooks, add retries.",
        base_branch="main",
    )


def _accepted(s: Store, t: store_mod.Ticket) -> SplitAcceptance:
    """``t`` has a stored proposal, which ``octocat`` accepted (label event 9001)."""
    s.record_split_proposal(t.id, SUBS)
    return s.accept_split(ticket_id=t.id, accepted_by="octocat", label_event_id=9001)


# --- the proposal ----------------------------------------------------------------------


def test_the_proposal_is_stored_as_posted_and_reads_back_in_order(store: Store) -> None:
    t = _ticket(store)
    got = store.record_split_proposal(t.id, SUBS)
    assert got == SplitProposal(t.id, NOW, STORED)
    assert store.split_proposal(t.id) == got
    # One row per sub-issue, by position; the files are a JSON list ('[]' when none).
    rows = store.query("SELECT position, files FROM split_sub_issues ORDER BY position")
    assert [(r["position"], r["files"]) for r in rows] == [
        (1, '["src/poller.py", "tests/test_webhooks.py"]'),
        (2, "[]"),
        (3, '["docs/sync.md"]'),
    ]


def test_a_ticket_gets_one_whole_proposal_or_none(store: Store) -> None:
    t = _ticket(store)
    with pytest.raises(ValueError, match="sub-issue"):
        store.record_split_proposal(t.id, ())
    assert store.split_proposal(t.id) is None
    first = store.record_split_proposal(t.id, SUBS)
    with pytest.raises(sqlite3.IntegrityError):
        store.record_split_proposal(t.id, SUBS[:1])  # a second proposal for the ticket
    assert store.split_proposal(t.id) == first
    with pytest.raises(sqlite3.IntegrityError):
        store.record_split_proposal(t.id + 1, SUBS)  # no such ticket
    # All or nothing: a sub-issue that cannot be stored leaves no proposal behind.
    bad = (*SUBS, SubIssue("Files as a string", "b", "src/x.py"))
    with pytest.raises(TypeError):
        store.record_split_proposal(_ticket(store, 6).id, bad)
    assert store.query("SELECT COUNT(*) FROM split_proposals")[0][0] == 1


# --- the acceptance --------------------------------------------------------------------


def test_the_split_is_accepted_once(store: Store) -> None:
    t = _ticket(store)
    with pytest.raises(NotFoundError, match="no split proposal"):
        store.accept_split(ticket_id=t.id, accepted_by="octocat", label_event_id=9001)
    assert store.split_acceptance(t.id) is None
    store.record_split_proposal(t.id, SUBS)
    got = store.accept_split(ticket_id=t.id, accepted_by="octocat", label_event_id=9001)
    assert got == SplitAcceptance(t.id, "octocat", 9001, NOW)
    assert store.split_acceptance(t.id) == got
    # The same label event, read again: the same acceptance, not an error.
    again = store.accept_split(ticket_id=t.id, accepted_by="octocat", label_event_id=9001)
    assert again == got
    with pytest.raises(StoreError, match="already accepted"):
        store.accept_split(ticket_id=t.id, accepted_by="octocat", label_event_id=9002)
    assert store.split_acceptance(t.id) == got
    # Another ticket's split is accepted on its own.
    other = _ticket(store, 6)
    store.record_split_proposal(other.id, SUBS)
    second = store.accept_split(ticket_id=other.id, accepted_by="hubot", label_event_id=9003)
    assert second == SplitAcceptance(other.id, "hubot", 9003, NOW)
    assert store.split_acceptance(t.id) == got


# --- the created issues ----------------------------------------------------------------


def test_created_issues_are_recorded_one_at_a_time_and_survive_reopening(
    tmp_path: Path,
) -> None:
    path = tmp_path / "f.db"
    with Store(path, clock=lambda: NOW) as s:
        t = _ticket(s)
        _accepted(s, t)
        assert s.uncreated_split_issues(t.id) == list(STORED)
        third = s.record_split_issue(t.id, 3, 31)  # any order
        assert third == SplitIssue(t.id, 3, 31, NOW)
        assert [u.position for u in s.uncreated_split_issues(t.id)] == [1, 2]
        first = s.record_split_issue(t.id, 1, 29)
        assert s.record_split_issue(t.id, 1, 29) == first  # the same issue, read again
        assert s.uncreated_split_issues(t.id) == [STORED[1]]
        assert s.split_issue_for("me/toy", 30) is None  # not created yet
    with Store(path) as s:
        assert s.uncreated_split_issues(t.id) == [STORED[1]]
        assert s.split_issue_for("me/toy", 29) == first
        assert s.split_issue_for("me/toy", 31) == third
        assert s.split_issue_for("me/toy", 30) is None


def test_an_issue_is_recorded_against_an_accepted_split_only(store: Store) -> None:
    t = _ticket(store)
    store.record_split_proposal(t.id, SUBS)
    with pytest.raises(NotFoundError, match="no accepted split"):
        store.record_split_issue(t.id, 1, 29)
    store.accept_split(ticket_id=t.id, accepted_by="octocat", label_event_id=9001)
    with pytest.raises(NotFoundError, match="no sub-issue 4"):
        store.record_split_issue(t.id, 4, 29)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        store.record_split_issue(t.id, 1, 0)
    assert store.uncreated_split_issues(t.id) == list(STORED)
    first = store.record_split_issue(t.id, 1, 29)
    with pytest.raises(StoreError, match="already issue 29"):
        store.record_split_issue(t.id, 1, 30)  # a second number for the sub-issue
    assert store.split_issue_for("me/toy", 29) == first
    assert store.split_issue_for("me/toy", 30) is None


def test_an_issue_number_is_one_sub_issue_per_repo(store: Store) -> None:
    a, b, other = _ticket(store, 5), _ticket(store, 6), _ticket(store, 5, repo="them/toy")
    for t in (a, b, other):
        store.record_split_proposal(t.id, SUBS)
        store.accept_split(ticket_id=t.id, accepted_by="octocat", label_event_id=9000 + t.id)
    store.record_split_issue(a.id, 1, 41)
    with pytest.raises(StoreError, match="is already sub-issue 1"):
        store.record_split_issue(b.id, 2, 41)  # taken, in the same repo
    assert store.uncreated_split_issues(b.id) == list(STORED)
    # GitHub numbers issues per repo: 41 in another repo is another issue.
    assert store.record_split_issue(other.id, 2, 41) == SplitIssue(other.id, 2, 41, NOW)
    assert store.split_issue_for("me/toy", 41) == SplitIssue(a.id, 1, 41, NOW)
    assert store.split_issue_for("them/toy", 41) == SplitIssue(other.id, 2, 41, NOW)


def test_split_issue_for_counts_an_accepted_split_only(store: Store) -> None:
    t = _ticket(store)
    store.record_split_proposal(t.id, SUBS)
    # Not through the API (it refuses): a number on a split nobody has accepted.
    with store.transaction() as conn:
        conn.execute(
            "UPDATE split_sub_issues SET issue_number = 29, issue_created_at = ?"
            " WHERE ticket_id = ? AND position = 1",
            ("2026-11-26T09:00:00.000000+00:00", t.id),
        )
    assert store.split_issue_for("me/toy", 29) is None
    store.accept_split(ticket_id=t.id, accepted_by="octocat", label_event_id=9001)
    assert store.split_issue_for("me/toy", 29) == SplitIssue(t.id, 1, 29, NOW)


# --- tickets without a stored proposal -------------------------------------------------


def test_a_ticket_without_a_stored_proposal_reads_as_none(store: Store) -> None:
    t = _ticket(store)
    assert store.split_proposal(t.id) is None
    assert store.uncreated_split_issues(t.id) == []
    assert store.split_acceptance(t.id) is None
    assert store.split_issue_for("me/toy", t.issue_number) is None
    assert store.split_issue_for("me/toy", 999) is None  # no such issue in this repo


def test_migration_020_adds_split_proposals_to_an_existing_database(tmp_path: Path) -> None:
    """A database at 019 migrates. Its tickets were routed before a proposal was stored:
    every lookup reads "none" for them, without an error, and a new split can be stored."""
    folder = tmp_path / "migrations"
    folder.mkdir()
    for m in load_migrations():
        if m.version <= 19:
            (folder / m.name).write_text(m.sql, encoding="utf-8")
    db = tmp_path / "old.db"
    reason = "split_proposed: 3 sub-issues proposed on the issue; create and label them"
    with Store(db, migrations=folder) as old:
        assert old.schema_version() == 19
        t = _ticket(old)
        old.flag_ticket(t.id, reason)
    with Store(db, clock=lambda: NOW) as new:
        assert new.schema_version() == 20
        assert new.get_ticket(t.id).flag_reason == reason
        assert new.split_proposal(t.id) is None
        assert new.uncreated_split_issues(t.id) == []
        assert new.split_acceptance(t.id) is None
        assert new.split_issue_for("me/toy", t.issue_number) is None
        fresh = _ticket(new, 6)
        _accepted(new, fresh)
        assert new.record_split_issue(fresh.id, 1, 41) == SplitIssue(fresh.id, 1, 41, NOW)
        assert new.split_issue_for("me/toy", 41) == SplitIssue(fresh.id, 1, 41, NOW)
