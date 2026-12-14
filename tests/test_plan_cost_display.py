"""Costs of flat-fee plan calls are shown as plan credits plus list price, never as
money paid: ``pr.publisher.format_spend`` and every place that shows an attempt's or a
ticket's cost (``fman status``, the Activity page, the PR body, the summary comment, the
metrics page's latest closed tickets, the trace view).

``fman status`` (#171) says more for an attempt's own plan calls: beside the credits
(marked as the estimate they are) and the list price it shows what the calls cost in
real dollars, their share of the plan's monthly fee (#169's pricing, "amortised").

Each display is checked with a plan-only attempt (GLM on the Coding Plan), a metered
attempt (pay per token), a ticket that mixes both (GLM writer, Claude reviewer) and a
legacy plan row with no credits recorded (before migration 014).

The summary comment is the one exception (#172): given the configured models, its cost
is what the ticket really cost by the #169 pricing (``plan_quota.PlanQuota.prices``),
the plan calls at their credits' share of the plan's monthly fee (the credits an
estimate), with the list price beside them for reference. Without the models, or with a
plan call that cannot be priced, it shows the cost like every other display."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from fakes.github import FakeGitHub
from fakes.worker_env import USER, Env, passing
from foreman_inator.config import Config, default_models
from foreman_inator.db.store import PlanSpend, Store
from foreman_inator.metrics import activity_ui as ui
from foreman_inator.metrics import forms, trace_view, web
from foreman_inator.metrics import queries as q
from foreman_inator.pr import Publisher, format_spend, pr_head_branch
from foreman_inator.pr.publisher import PLAN_COST_NOTE, format_cost, format_credits
from foreman_inator.pr.summary import post_summary, priced_cost
from foreman_inator.tracing import replay
from foreman_inator.worker_status import render_status

T0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
REPO = "me/toy"
BASE = "http://127.0.0.1:8642"
PLAN_ONLY = "165 credits (plan) · $0.85 at list price"
MIXED_TICKET = "$0.05 paid · 165 credits (plan, $0.85 at list price)"
LEGACY = "credits not recorded (plan) · $0.85 at list price"
#: `fman status` (#171) with a plan in the config: the attempt's plan calls also show
#: what they cost in real dollars, their share of the plan's monthly fee (#169).
STATUS_PLAN = "165 credits (plan, estimated) · $0.99 amortised so far · $0.85 at list price"
STATUS_MIXED = f"$0.05 paid · {STATUS_PLAN}"
#: GLM on the Coding Plan Lite, as in ``test_plan_quota``; the other models as configured.
PLAN = replace(Config().model("glm"), plan_usd_month=18.0, plan_tier="lite")
PLAN_CONFIG = Config(models=tuple(PLAN if m.name == "glm" else m for m in default_models()))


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


def test_fman_status_shows_credits_amortised_cost_and_list_price(store, clock):
    plan_attempt(store, ticket(store, 1), clock, end=False)
    metered_attempt(store, ticket(store, 2), clock, end=False)
    plan_attempt(store, ticket(store, 3), clock, credits=None, end=False)
    mixed = store.add_attempt(ticket(store, 4).id, model="glm", tier=2, trigger="first")
    writer_call(store, mixed, 0.85, plan=True, credits=165.0)
    writer_call(store, mixed, 0.05, plan=False)  # e.g. a metered small model
    # a finished attempt that used most of the month's credits: 165 + 165 + 2,670 = 3,000,
    # so 165 of them cost 18 x 165 / 3,000 = $0.99 of the plan's monthly fee
    earlier = ticket(store, 5)
    accept(store, earlier, plan_attempt(store, earlier, clock, credits=2_670))
    text = render_status(store, config=PLAN_CONFIG)
    assert f"(first, glm, tier 2, {STATUS_PLAN}): running" in text
    assert "(first, opus, tier 3, $0.63 of $1.50): running" in text  # unchanged
    assert f"(first, glm, tier 2, {LEGACY}): running" in text  # no credits: nothing to price
    assert f"(first, glm, tier 2, {STATUS_MIXED}): running" in text
    assert (  # an accepted attempt's state is its outcome
        "(first, glm, tier 2, 2,670 credits (plan, estimated) · $16.02 amortised so far"
        " · $0.85 at list price): accepted"
    ) in text
    # the plan summary line (fee, calls, credits against the plan's limits) is unchanged
    assert (
        "glm plan $18.00/month, not capped: 7 calls this month, $3.40 at list price; "
        "GLM credits (glm, lite, estimates): 3,000 of 2,000 in the 5h window (resets "
    ) in text
    assert (
        "3,000 of 10,000 in the last 7 days (rolling; set the reset time for the plan's own week)"
    ) in text


def test_fman_status_amortised_cost_is_final_once_the_plan_month_is_over(store, clock):
    plan_attempt(store, ticket(store, 1), clock)
    clock.at = datetime(2027, 1, 9, tzinfo=UTC)  # the attempt's December is over
    text = render_status(store, config=PLAN_CONFIG)
    # alone in its month, the attempt's 165 credits carry the whole $18.00 fee
    assert (
        "(first, glm, tier 2, 165 credits (plan, estimated) · $18.00 amortised"
        " · $0.85 at list price): checks passed"
    ) in text


def test_fman_status_shows_no_amortised_figure_when_a_plan_call_has_no_credits(store, clock):
    """A plan call from before credits were estimated cannot be priced (#169: it is
    ``CallPrice.unpriced``): the credits are a lower bound, so no share of the fee is
    claimed rather than one that leaves that call out."""
    a = store.add_attempt(ticket(store, 1).id, model="glm", tier=2, trigger="first")
    writer_call(store, a, 0.60, plan=True, credits=125.0)
    writer_call(store, a, 0.25, plan=True, credits=None)
    text = render_status(store, config=PLAN_CONFIG)
    assert (
        "(first, glm, tier 2, 125+ credits (plan, estimated) · $0.85 at list price): running"
    ) in text


def test_fman_status_prices_nothing_without_a_plan_in_the_config(store, clock):
    plan_attempt(store, ticket(store, 1), clock, end=False)
    # glm is a pay-per-token model in this config: its plan rows keep their list price only
    text = render_status(store, config=Config())
    assert "(first, glm, tier 2, 165 credits (plan, estimated) · $0.85 at list price)" in text
    assert "amortised" not in text
    # and without the config at all, the wording of the other cost displays
    assert f"(first, glm, tier 2, {PLAN_ONLY}): running" in render_status(store)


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


# =========================================================================== summary, priced (#172)

#: The configured models, with glm on a $30 a month Lite Coding Plan: what prices a ticket.
PRICED = tuple(
    replace(m, plan_usd_month=30.0, plan_tier="lite") if m.name == "glm" else m
    for m in default_models()
)


def test_summary_prices_plan_calls_at_what_they_cost(gh, store, clock):
    """#172: GLM writer calls, then Claude. The plan calls count at their credits' share
    of the plan's monthly fee (150 of the 1,000 credits the plan used this month:
    $30 x 150 / 1,000), the Claude attempt and its review at what they cost; the credits
    are an estimate, the list price a reference. The rest of the line is as before."""
    # Another ticket used 850 of the plan's credits this month.
    other = gh_ticket(gh, store)
    store.record_spend("live", 3.00, model="glm", ticket_id=other.id, plan=True, credits=850.0)
    t = gh_ticket(gh, store)
    glm = store.add_attempt(t.id, model="glm", tier=2, trigger="first")
    writer_call(store, glm, 0.60, plan=True, credits=100.0)
    writer_call(store, glm, 0.30, plan=True, credits=50.0)
    clock.tick()
    store.finish_attempt(glm.id, "failed_checks")
    clock.tick()
    opus = store.add_attempt(t.id, model="opus", tier=3, trigger="escalation")
    writer_call(store, opus, 0.63, plan=False)
    clock.tick()
    store.finish_attempt(opus.id, None, tests_passed=True)
    clock.tick()
    metered_review(store, opus, clock)  # Claude's review of the attempt it wrote: $0.05
    accept(store, t, opus)
    body = post_summary(gh, store, t.id, attempt_budget_usd=1.5, models=PRICED).body
    assert body == (
        f"<!-- foreman-inator:summary ticket={t.id} -->\n"
        "foreman-inator summary: solved by opus (tier 3), started on tier 2 · 2 attempts · "
        "0 kickbacks · cost $5.18, 150 credits (plan, estimated), $1.58 at list price · "
        "max $0.63 per attempt of $1.50 limit · 5m from label to merge"
    )


def test_summary_cost_as_recorded_when_no_plan_call_can_be_priced(gh, store, clock):
    """With the models too: a plan call that cannot be priced is not guessed at, and a
    ticket without plan calls has nothing to price. The line is as without models."""
    t = gh_ticket(gh, store)
    accept(store, t, plan_attempt(store, t, clock, credits=None))  # rows from before #85
    line = post_summary(gh, store, t.id, models=PRICED).body
    assert "cost credits not recorded (plan), $0.85 at list price" in line
    assert "estimated" not in line

    t2 = gh_ticket(gh, store)
    accept(store, t2, plan_attempt(store, t2, clock))
    line = post_summary(gh, store, t2.id, models=Config().models).body  # glm is off the plan
    assert "cost 165 credits (plan), $0.85 at list price" in line

    t3 = gh_ticket(gh, store)
    accept(store, t3, metered_attempt(store, t3, clock))
    line = post_summary(gh, store, t3.id, attempt_budget_usd=1.5, models=PRICED).body
    assert "cost $0.63 · max $0.63 per attempt of $1.50 limit" in line


def test_priced_cost_reads_the_tickets_live_rows_and_the_whole_month(store, clock):
    """``priced_cost``: None without the models (no fee to price by). Its figure is the
    ticket's live rows only (a shadow review is experiments spend), but a plan call's
    share is over every credit the plan used that month, the shadow review's included."""
    t = ticket(store, 1)
    a = plan_attempt(store, t, clock)  # 165 credits
    shadow = dict(model="glm", ticket_id=t.id, attempt_id=a.id, plan=True, credits=400.0)
    store.record_spend("experiments", 0.40, **shadow)
    assert priced_cost(store, t) is None
    got = priced_cost(store, t, PRICED)
    assert got is not None
    assert (got.usd, got.list_usd) == (pytest.approx(30 * 165 / 565), pytest.approx(0.85))
    assert (got.credits, got.calls, got.plan_calls, got.unpriced) == (165.0, 2, 2, 0)


def test_worker_summary_prices_the_plan_calls(tmp_path: Path):
    """#172, end to end: the worker hands ``post_summary`` its configured models, so the
    summary on the merged issue shows what the ticket cost, plan calls included."""
    e = Env(tmp_path, models=PRICED)
    try:
        n = e.label("Fix it", "Change feature.", "tier:2")
        e.once(passing())
        t = e.ticket(n)
        e.gh.submit_review(t.repo, t.pr_number, by=USER, state="APPROVE")
        e.gh.merge_pr(t.repo, t.pr_number, by=USER)
        e.once()
        e.once()
        (summary,) = [c for c in e.issue_comments(n) if "foreman-inator:summary" in c]
        rows = [r for r in e.store.spend_entries() if r.ticket_id == t.id and r.bucket == "live"]
        plan = [r for r in rows if r.plan]
        paid = sum(r.cost_usd for r in rows if not r.plan)
        credits = sum(r.credits or 0.0 for r in plan)
        # A fresh store: this ticket's calls are all the plan used that month, so their
        # share of the fee is the whole fee.
        assert [r.id for r in e.store.spend_entries() if r.plan] == [r.id for r in plan]
        assert (
            f"cost {format_cost(30.0 + paid)}, "
            f"{format_credits(PlanSpend(credits=credits, calls=len(plan)))} (plan, estimated), "
            f"{format_cost(paid + sum(r.cost_usd for r in plan))} at list price" in summary
        )
    finally:
        e.close()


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
