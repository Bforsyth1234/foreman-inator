"""Costs of flat-fee plan calls are shown as plan credits plus list price, never as
money paid: ``pr.publisher.format_spend`` and every place that shows an attempt's or a
ticket's cost (``fman status``, the Activity page, the PR body, the summary comment, the
metrics page's latest closed tickets, the trace view).

Each display is checked with a plan-only attempt (GLM on the Coding Plan), a metered
attempt (pay per token), a ticket that mixes both (GLM writer, Claude reviewer) and a
legacy plan row with no credits recorded (before migration 014)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from fakes.github import FakeGitHub
from foreman_inator.config import Config
from foreman_inator.db.store import PlanSpend, Store
from foreman_inator.metrics import activity_ui as ui
from foreman_inator.metrics import forms, trace_view, web
from foreman_inator.metrics import queries as q
from foreman_inator.pr import Publisher, format_spend, pr_head_branch
from foreman_inator.pr.publisher import PLAN_COST_NOTE
from foreman_inator.pr.summary import post_summary
from foreman_inator.tracing import replay
from foreman_inator.worker_status import render_status

T0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
REPO = "me/toy"
BASE = "http://127.0.0.1:8642"
PLAN_ONLY = "165 credits (plan) · $0.85 at list price"
MIXED_TICKET = "$0.05 paid · 165 credits (plan, $0.85 at list price)"
LEGACY = "credits not recorded (plan) · $0.85 at list price"


class Clock:
    def __init__(self) -> None:
        self.at = T0

    def __call__(self) -> datetime:
        return self.at

    def tick(self, minutes: int = 1) -> None:
        self.at += timedelta(minutes=minutes)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> Store:
    s = Store(tmp_path / "fman.db", clock=clock)
    yield s
    s.close()


def ticket(s: Store, n: int, column: str = "in_progress", issue: int | None = None):
    t = s.create_ticket(repo=REPO, issue_number=issue or n, title=f"ticket {n}", request="r",
                        base_branch="main", routed_tier=2)  # fmt: skip
    s.set_column(t.id, column)  # type: ignore[arg-type]
    return s.get_ticket(t.id)


def writer_call(s: Store, att, cost: float, *, plan: bool, credits: float | None = None):
    """One writer call as the proxy and ``Spend`` record it: the attempt row's running
    totals, then the ledger row (plan calls at list price, with their credits)."""
    s.add_attempt_usage(att.id, tokens_in=1000, tokens_out=100, cost_usd=cost)
    s.record_spend("live", cost, model=att.model, ticket_id=att.ticket_id, attempt_id=att.id,
                   plan=plan, credits=credits)  # fmt: skip


def plan_attempt(s: Store, t, clock: Clock, *, credits: float | None = 165.0, end=True):
    a = s.add_attempt(t.id, model="glm", tier=2, trigger="first")
    writer_call(s, a, 0.60, plan=True, credits=None if credits is None else credits - 40)
    writer_call(s, a, 0.25, plan=True, credits=None if credits is None else 40.0)
    clock.tick()
    if end:
        s.finish_attempt(a.id, None, tests_passed=True)
        clock.tick()
    return s.get_attempt(a.id)


def metered_attempt(s: Store, t, clock: Clock, *, end=True):
    a = s.add_attempt(t.id, model="opus", tier=3, trigger="first")
    writer_call(s, a, 0.63, plan=False)
    clock.tick()
    if end:
        s.finish_attempt(a.id, None, tests_passed=True)
        clock.tick()
    return s.get_attempt(a.id)


def metered_review(s: Store, att, clock: Clock, cost: float = 0.05):
    """A Claude review of ``att``: its ledger row carries the reviewed attempt's id and is
    written after the attempt ended; the review row comes last."""
    s.record_spend("live", cost, model="opus", ticket_id=att.ticket_id, attempt_id=att.id)
    clock.tick()
    return s.record_review(att.id, reviewer_model="opus", verdict="approve", cost_usd=cost)


# =========================================================================== the format


def test_format_spend_metered_plan_mixed_and_legacy():
    assert format_spend(0.63) == "$0.63"
    assert format_spend(0.63, None) == "$0.63"
    assert format_spend(0.85, PlanSpend(0.85, 165.0, 2, 0)) == PLAN_ONLY
    assert format_spend(0.90, PlanSpend(0.85, 165.0, 2, 0)) == MIXED_TICKET
    assert format_spend(0.85, PlanSpend(0.85, 0.0, 2, 2)) == LEGACY
    # some calls without credits: what is known, marked as a lower bound
    assert format_spend(0.85, PlanSpend(0.85, 125.0, 2, 1)).startswith("125+ credits (plan)")
    assert format_spend(0.01, PlanSpend(0.01, 0.4, 1, 0)).startswith("<1 credit (plan)")
    # another separator, for a line already split by " · " (the summary comment)
    assert format_spend(0.90, PlanSpend(0.85, 165.0, 2, 0), sep=", ") == (
        "$0.05 paid, 165 credits (plan, $0.85 at list price)"
    )


# =========================================================================== the store


def test_store_splits_writer_review_and_ticket_plan_calls(store, clock):
    t = ticket(store, 1)
    a = plan_attempt(store, t, clock)
    # a GLM review of the same attempt (live) and a shadow one (experiments)
    store.record_spend("live", 0.10, model="glm", ticket_id=t.id, attempt_id=a.id,
                       plan=True, credits=20.0)  # fmt: skip
    store.record_spend("experiments", 0.30, model="glm", ticket_id=t.id, attempt_id=a.id,
                       plan=True, credits=50.0)  # fmt: skip
    m = metered_attempt(store, ticket(store, 2), clock)
    assert store.attempt_plan_spend([a.id, m.id]) == {a.id: PlanSpend(0.85, 165.0, 2, 0)}
    assert store.attempt_plan_spend([a.id], review=True) == {a.id: PlanSpend(0.10, 20.0, 1, 0)}
    assert store.ticket_plan_spend([t.id]) == {t.id: PlanSpend(0.95, 185.0, 3, 0)}
    assert store.attempt_plan_spend([]) == {} and store.ticket_plan_spend([m.ticket_id]) == {}


# =========================================================================== fman status


def test_fman_status_shows_credits_for_plan_attempts(store, clock):
    plan_attempt(store, ticket(store, 1), clock, end=False)
    metered_attempt(store, ticket(store, 2), clock, end=False)
    legacy = plan_attempt(store, ticket(store, 3), clock, credits=None, end=False)
    mixed = store.add_attempt(ticket(store, 4).id, model="glm", tier=2, trigger="first")
    writer_call(store, mixed, 0.85, plan=True, credits=165.0)
    writer_call(store, mixed, 0.05, plan=False)  # e.g. a metered small model
    text = render_status(store, config=Config())
    assert f"(first, glm, tier 2, {PLAN_ONLY}): running" in text
    assert "(first, opus, tier 3, $0.63 of $1.50): running" in text  # unchanged
    assert f"(first, glm, tier 2, {LEGACY}): running" in text
    assert f"(first, glm, tier 2, {MIXED_TICKET}): running" in text
    assert legacy.cost_usd == pytest.approx(0.85)


# =========================================================================== activity page


def activity(db: Path) -> str:
    routes = ui.routes(
        db, load_config=lambda: Config(), guard=forms.FormGuard("tok"),
        resources_path=db.parent / "none.json", now=lambda: T0 + timedelta(minutes=5),
    )  # fmt: skip
    c = TestClient(web.LoopbackHostOnly(Starlette(routes=routes)), base_url=BASE)
    return c.get("/activity").text


def running_rows(text: str) -> str:
    m = re.search(r'<table class="running">.*?</table>', text, re.S)
    return m.group(0) if m else ""


def test_activity_cost_column_shows_credits_and_the_note_once(store, clock, tmp_path):
    p = plan_attempt(store, ticket(store, 1), clock, end=False)
    metered_attempt(store, ticket(store, 2), clock, end=False)
    plan_attempt(store, ticket(store, 3), clock, credits=None, end=False)
    mixed = store.add_attempt(ticket(store, 4).id, model="glm", tier=2, trigger="first")
    writer_call(store, mixed, 0.85, plan=True, credits=165.0)
    writer_call(store, mixed, 0.05, plan=False)
    text = activity(tmp_path / "fman.db")
    rows = running_rows(text)
    assert f"<td>{MIXED_TICKET}</td>" in rows
    assert f"<td>{PLAN_ONLY}</td>" in rows
    assert "<td>$0.63</td>" in rows
    assert f"<td>{LEGACY}</td>" in rows
    assert text.count(PLAN_COST_NOTE) == 1  # once on the page
    assert f'href="/traces/{p.ticket_id}/{p.id}"' in rows


def test_activity_metered_only_page_has_no_plan_note(store, clock, tmp_path):
    metered_attempt(store, ticket(store, 2), clock, end=False)
    text = activity(tmp_path / "fman.db")
    assert "<td>$0.63</td>" in running_rows(text)
    assert "flat-fee plan" not in text and "credits" not in running_rows(text)


# =========================================================================== PR body


@pytest.fixture
def gh() -> FakeGitHub:
    fake = FakeGitHub()
    fake.create_repo(REPO)
    return fake


def gh_ticket(gh: FakeGitHub, s: Store):
    n = gh.create_issue(REPO, "Add a flag", "please", labels=["agent"])
    t = ticket(s, n, issue=n)
    gh.push_branch(REPO, pr_head_branch(t))
    return t


def test_pr_body_plan_writer_with_metered_review(gh, store, clock):
    t = gh_ticket(gh, store)
    a = plan_attempt(store, t, clock)
    review = metered_review(store, a, clock)
    body = Publisher(gh, store).open_or_update_draft(t, a, review=review).body
    assert f"| first | {PLAN_ONLY} |" in body  # this attempt's Cost cell
    assert f"Total spend on this ticket: {PLAN_ONLY} over 1 attempt." in body
    assert "- Review cost: $0.05" in body
    assert f"| this attempt | {PLAN_ONLY} |" in body  # the history table
    assert PLAN_COST_NOTE in body


def test_pr_body_metered_and_legacy(gh, store, clock):
    t = gh_ticket(gh, store)
    m = metered_attempt(store, t, clock)
    body = Publisher(gh, store).open_or_update_draft(t, m).body
    assert "Total spend on this ticket: $0.63 over 1 attempt." in body
    assert "credits" not in body and PLAN_COST_NOTE not in body

    t2 = gh_ticket(gh, store)
    legacy = plan_attempt(store, t2, clock, credits=None)
    body = Publisher(gh, store).open_or_update_draft(t2, legacy).body
    assert f"Total spend on this ticket: {LEGACY} over 1 attempt." in body


def test_pr_body_total_mixes_a_metered_attempt_and_a_plan_attempt(gh, store, clock):
    t = gh_ticket(gh, store)
    first = metered_attempt(store, t, clock)
    store.finish_attempt(first.id, "failed_checks")
    second = plan_attempt(store, t, clock)
    body = Publisher(gh, store).open_or_update_draft(t, second).body
    assert (
        "Total spend on this ticket: $0.63 paid · 165 credits (plan, $0.85 at list price)"
        " over 2 attempts." in body
    )
    assert "| failed checks | $0.63 |" in body


# =========================================================================== summary


def accept(s: Store, t, att):
    s.set_accepted_attempt(t.id, att.id)
    s.set_column(t.id, "done")


def test_summary_mixed_ticket_splits_paid_and_plan(gh, store, clock):
    t = gh_ticket(gh, store)
    a = plan_attempt(store, t, clock)
    metered_review(store, a, clock)
    accept(store, t, a)
    line = post_summary(gh, store, t.id, attempt_budget_usd=1.5).body
    assert "cost $0.05 paid, 165 credits (plan, $0.85 at list price)" in line
    # the only attempt ran on the plan, which skips the USD budget: no "max ... of $1.50"
    assert "per attempt of" not in line


def test_summary_plan_only_metered_and_legacy(gh, store, clock):
    t = gh_ticket(gh, store)
    accept(store, t, plan_attempt(store, t, clock))
    assert "cost 165 credits (plan), $0.85 at list price" in post_summary(gh, store, t.id).body

    t2 = gh_ticket(gh, store)
    accept(store, t2, metered_attempt(store, t2, clock))
    line = post_summary(gh, store, t2.id, attempt_budget_usd=1.5).body
    assert "cost $0.63 ·" in line and "max $0.63 per attempt of $1.50 limit" in line

    t3 = gh_ticket(gh, store)
    accept(store, t3, plan_attempt(store, t3, clock, credits=None))
    line = post_summary(gh, store, t3.id).body
    assert "cost credits not recorded (plan), $0.85 at list price" in line


# =========================================================================== metrics page


def test_latest_closed_tickets_cost_column(store, clock):
    rows = {}
    for n, make in ((1, "plan"), (2, "metered"), (3, "mixed"), (4, "legacy")):
        t = ticket(store, n)
        if make == "metered":
            a = metered_attempt(store, t, clock)
        else:
            a = plan_attempt(store, t, clock, credits=None if make == "legacy" else 165.0)
        if make == "mixed":
            metered_review(store, a, clock)
        accept(store, t, a)
        rows[make] = t.id
    recent = q.recent_tickets(store)
    assert {r.id: r.plan for r in recent}[rows["metered"]] is None

    html = web._recent(SimpleNamespace(recent=recent))  # type: ignore[arg-type]
    assert f"<td>{PLAN_ONLY}</td>" in html
    assert "<td>$0.63</td>" in html
    assert f"<td>{MIXED_TICKET}</td>" in html
    assert f"<td>{LEGACY}</td>" in html
    assert html.count(PLAN_COST_NOTE) == 1


# =========================================================================== trace view


def timeline(attempt_id: int, role: str, cost: float) -> replay.RecordingTimeline:
    step = replay.Step(kind="llm", title="call", row_index=0, cost_usd=cost)
    return replay.RecordingTimeline(
        attempt_id=attempt_id, role=role, model="glm", tier=2, variant_id=None,
        trigger="first", outcome=None, partial=False, steps=(step,), cost_usd=cost,
    )  # fmt: skip


def test_trace_view_recording_cost(store, clock, tmp_path):
    t = ticket(store, 1)
    a = plan_attempt(store, t, clock)
    m = metered_attempt(store, ticket(store, 2), clock)
    legacy = plan_attempt(store, ticket(store, 3), clock, credits=None)
    plans = trace_view.store_plans(tmp_path / "fman.db", [a.id, m.id, legacy.id])
    assert set(plans) == {("attempt", a.id), ("attempt", legacy.id)}
    head = trace_view._recording(timeline(a.id, "attempt", 0.85), None, plans[("attempt", a.id)])
    assert "165 credits (plan) · $0.8500 at list price" in head
    assert "$0.8500 at list price (plan)" in head  # the step
    head = trace_view._recording(timeline(m.id, "attempt", 0.63))
    assert "$0.6300" in head and "credits" not in head and "list price" not in head
    mixed = trace_view._recording(timeline(a.id, "attempt", 0.90), None, plans[("attempt", a.id)])
    assert "$0.0500 paid · 165 credits (plan, $0.8500 at list price)" in mixed
    assert "at list price (plan)" not in mixed  # steps: not all on the plan
    plan = plans[("attempt", legacy.id)]
    head = trace_view._recording(timeline(legacy.id, "attempt", 0.85), None, plan)
    assert "credits not recorded (plan) · $0.8500 at list price" in head
