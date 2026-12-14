"""Metrics queries, the local page and the summary comment (todo #20).

The fixture is a real ``Store`` under ``tmp_path``, filled through the store's own
methods with a fake clock. Every metric is checked against an answer worked out by hand
from the ticket list below, and each test quotes the SPEC definition it checks.

Models: ``small`` (tier 1, local), ``big`` (tier 2, local), ``cloud`` (tier 3).
Reviewer ``rev`` (non-shadow), challenger ``shadow-rev`` (shadow only).
Weeks start Monday 2026-11-02 and Monday 2026-11-09.

T1 acme/app  11-02 10:00 routed 1: small first → rev approve $0.10 → accepted. 2h.
   Also a shadow review (request_changes, $0.50) that must never count.
T2 acme/app  11-03 09:00 routed 1: small first failed_checks; small first (retry)
   → rev request_changes $0.10 + reviewer kickback [incomplete]; small ai_kickback
   → rev approve $0.10 → user kickback [style]; small kickback → rev approve $0.10
   → accepted. 4h. Three non-shadow reviews, $0.30.
T3 acme/lib  11-04 08:00 routed 1: small first failed_checks ($0.03); small first
   failed_checks; big escalation → rev approve $0.10 → accepted. 1h.
T4 acme/app  11-10 10:00 routed 2: small EXPLORE failed_checks ×2; big escalation
   → rev approve $0.10 → accepted. 6h.  (Failed exploration: invisible.)
T5 acme/lib  11-11 10:00 routed 3: cloud first $1.00 → rev approve $0.20 → accepted. 1h.
T6 acme/app  11-12 10:00 routed 2: big first → rev approve $0.10 (+ shadow approve)
   → user kickback [wrong]; cloud escalation $2.00 → rev approve $0.20 → accepted. 24h.
T7 acme/app  11-12 12:00 routed 1: small first → rev approve $0.10 → still in testing.
T8 acme/app  11-05 10:00 routed 1: small first $5.00, user kickback [broke] → DROPPED.
T9 acme/lib  11-06 10:00 routed 2: small EXPLORE → rev approve $0.10 → accepted. 30m.
   (Successful exploration: counts.)
"""

from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from fakes.github import BOT_LOGIN, FakeGitHub
from foreman_inator import config as cfgmod
from foreman_inator.config import Config
from foreman_inator.db.store import Store
from foreman_inator.metrics import queries as q
from foreman_inator.metrics.web import (
    MetricsServer,
    create_app,
    has_local_writer,
    line_chart,
    nice_max,
    serve,
)
from foreman_inator.pr.publisher import format_cost
from foreman_inator.pr.summary import (
    format_duration,
    post_summary,
    summary_line,
    summary_marker,
)

APP, LIB = "acme/app", "acme/lib"
BASE = "http://127.0.0.1:8642"


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 11, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.t

    def at(self, text: str) -> None:
        self.t = datetime.fromisoformat(text).replace(tzinfo=UTC)

    def plus(self, **kw: float) -> None:
        self.t += timedelta(**kw)


@dataclass
class Fixture:
    store: Store
    path: Path
    clock: Clock
    ids: dict[str, int]


def _build(path: Path) -> Fixture:
    clock = Clock()
    s = Store(path, clock=clock)
    ids: dict[str, int] = {}
    issue = iter(range(1, 100))

    def ticket(name: str, created: str, repo: str, routed: int, title: str = "") -> int:
        clock.at(created)
        t = s.create_ticket(
            repo=repo,
            issue_number=next(issue),
            title=title or f"ticket {name}",
            request="do it",
            base_branch="main",
            routed_tier=routed,
        )
        s.set_column(t.id, "in_progress")
        ids[name] = t.id
        return t.id

    def attempt(tid: int, model: str, tier: int, trigger: str, outcome=None, cost=0.0) -> int:
        kind = "cloud" if model == "cloud" else "local"
        a = s.add_attempt(tid, model=model, tier=tier, trigger=trigger, kind=kind)  # type: ignore[arg-type]
        clock.plus(minutes=1)
        s.finish_attempt(a.id, outcome, cost_usd=cost)
        return a.id

    def review(aid: int, verdict: str, cost: float, *, model="rev", shadow=False) -> None:
        s.record_review(
            aid,
            reviewer_model=model,
            verdict=verdict,
            cost_usd=cost,
            shadow=shadow,  # type: ignore[arg-type]
        )

    def kick(aid: int, by: str, tag: str | None) -> None:
        s.record_kickback(aid, by=by, tag=tag, note="secret note text")  # type: ignore[arg-type]
        s.set_attempt_outcome(aid, "kicked_back")

    def accept(tid: int, aid: int, done: str) -> None:
        s.set_accepted_attempt(tid, aid)
        clock.at(done)
        s.set_column(tid, "done")

    # T1
    t = ticket("T1", "2026-11-02T10:00:00", APP, 1)
    a = attempt(t, "small", 1, "first")
    review(a, "approve", 0.10)
    review(a, "request_changes", 0.50, model="shadow-rev", shadow=True)
    accept(t, a, "2026-11-02T12:00:00")
    # T2
    t = ticket("T2", "2026-11-03T09:00:00", APP, 1)
    attempt(t, "small", 1, "first", "failed_checks")
    a = attempt(t, "small", 1, "first")
    review(a, "request_changes", 0.10)
    kick(a, "reviewer", "incomplete")
    a = attempt(t, "small", 1, "ai_kickback")
    review(a, "approve", 0.10)
    kick(a, "user", "style")
    a = attempt(t, "small", 1, "kickback")
    review(a, "approve", 0.10)
    accept(t, a, "2026-11-03T13:00:00")
    # T3
    t = ticket("T3", "2026-11-04T08:00:00", LIB, 1)
    attempt(t, "small", 1, "first", "failed_checks", cost=0.03)
    attempt(t, "small", 1, "first", "failed_checks")
    a = attempt(t, "big", 2, "escalation")
    review(a, "approve", 0.10)
    accept(t, a, "2026-11-04T09:00:00")
    # T4: failed exploration
    t = ticket("T4", "2026-11-10T10:00:00", APP, 2)
    attempt(t, "small", 1, "explore", "failed_checks")
    attempt(t, "small", 1, "explore", "failed_checks")
    a = attempt(t, "big", 2, "escalation")
    review(a, "approve", 0.10)
    accept(t, a, "2026-11-10T16:00:00")
    # T5
    t = ticket("T5", "2026-11-11T10:00:00", LIB, 3)
    a = attempt(t, "cloud", 3, "first", cost=1.00)
    review(a, "approve", 0.20)
    accept(t, a, "2026-11-11T11:00:00")
    # T6
    t = ticket("T6", "2026-11-12T10:00:00", APP, 2)
    a = attempt(t, "big", 2, "first")
    review(a, "approve", 0.10)
    review(a, "approve", 0.30, model="shadow-rev", shadow=True)
    kick(a, "user", "wrong")
    a = attempt(t, "cloud", 3, "escalation", cost=2.00)
    review(a, "approve", 0.20)
    accept(t, a, "2026-11-13T10:00:00")
    # T7: still open
    t = ticket("T7", "2026-11-12T12:00:00", APP, 1)
    a = attempt(t, "small", 1, "first")
    review(a, "approve", 0.10)
    s.set_column(t, "testing")
    # T8: dropped
    t = ticket("T8", "2026-11-05T10:00:00", APP, 1)
    a = attempt(t, "small", 1, "first", cost=5.00)
    kick(a, "user", "broke")
    s.set_column(t, "dropped")
    # T9: successful exploration
    t = ticket("T9", "2026-11-06T10:00:00", LIB, 2, title='<script>alert("x")</script> & co')
    a = attempt(t, "small", 1, "explore")
    review(a, "approve", 0.10)
    accept(t, a, "2026-11-06T10:30:00")
    return Fixture(s, path, clock, ids)


@pytest.fixture
def fx(tmp_path: Path) -> Fixture:
    f = _build(tmp_path / "fixture.db")
    yield f
    f.store.close()


@pytest.fixture
def ro(fx: Fixture) -> Store:
    """The metrics read the database through a read-only store, as the page does."""
    s = Store(fx.path, read_only=True)
    yield s
    s.close()


F = q.MetricsFilter


def by_model(fn, store: Store, **kw):
    return {m: fn(store, F(model=m, **kw)) for m in ("small", "big", "cloud")}


# --- the 6 core metrics ---------------------------------------------------------------


def test_first_try_accept_rate(ro: Store) -> None:
    """SPEC: "Accepted with no kickbacks and no escalation ÷ tickets started on this model".

    Closed starts: small T1 T2 T3 T9, big T4 T6, cloud T5. First try: T1, T4, T5, T9.
    T4's failed explore attempts are invisible, so T4 started on big (first try).
    """
    r = q.first_try_accept_rate(ro)
    assert (r.numerator, r.denominator) == (4, 7)
    assert r.value == pytest.approx(4 / 7)
    got = {
        m: (x.numerator, x.denominator) for m, x in by_model(q.first_try_accept_rate, ro).items()
    }
    assert got == {"small": (2, 4), "big": (1, 2), "cloud": (1, 1)}


def test_kickbacks_per_ticket(ro: Store) -> None:
    """SPEC: "Mean kickbacks charged to this model's attempts, split by tag".

    Kickbacks on visible attempts: T2 incomplete (AI), T2 style (you), T6 wrong (you);
    T8's is dropped. Tickets with a visible attempt: 8 (T8 dropped).
    """
    k = q.kickbacks_per_ticket(ro)
    assert (k.total, k.tickets) == (3, 8)
    assert k.value == pytest.approx(3 / 8)
    assert k.by_tag == {"incomplete": 1, "style": 1, "wrong": 1}
    assert k.by_who == {"user": 2, "reviewer": 1}
    assert k.per_tag["wrong"] == pytest.approx(1 / 8)
    per = by_model(q.kickbacks_per_ticket, ro)
    assert (per["small"].total, per["small"].tickets) == (2, 5)  # T1 T2 T3 T7 T9
    assert (per["big"].total, per["big"].tickets) == (1, 3)  # T3 T4 T6
    assert (per["cloud"].total, per["cloud"].tickets) == (0, 2)
    assert per["cloud"].value == 0.0


def test_escalation_rate(ro: Store) -> None:
    """SPEC: "Tickets this model handed up a tier ÷ tickets it started".

    Starts (open included): small T1 T2 T3 T7 T9, big T4 T6, cloud T5; escalated T3, T6.
    Leaving T4's failed exploration is not an escalation.
    """
    r = q.escalation_rate(ro)
    assert (r.numerator, r.denominator) == (2, 8)
    got = {m: (x.numerator, x.denominator) for m, x in by_model(q.escalation_rate, ro).items()}
    assert got == {"small": (1, 5), "big": (1, 2), "cloud": (0, 1)}


def test_cost_per_accepted_ticket(ro: Store) -> None:
    """SPEC: "Total spend on all attempts ÷ accepted tickets, including the failed attempts".

    Spend (attempts + non-shadow reviews): T1 .10, T2 .30, T3 .13 (failed attempt .03
    included), T4 .10, T5 1.20, T6 2.30, T9 .10 = 4.23 over 7. Shadow reviews ($0.80),
    open T7 and dropped T8 ($5) do not count.
    """
    c = q.cost_per_accepted_ticket(ro)
    assert c.count == 7
    assert c.total == pytest.approx(4.23)
    assert c.value == pytest.approx(4.23 / 7)
    per = by_model(q.cost_per_accepted_ticket, ro)
    assert (per["small"].total, per["small"].count) == (pytest.approx(0.63), 4)
    assert (per["big"].total, per["big"].count) == (pytest.approx(2.40), 2)
    assert (per["cloud"].total, per["cloud"].count) == (pytest.approx(1.20), 1)


def test_time_to_accept(ro: Store) -> None:
    """SPEC: "Created → accepted, median".

    0.5h 1h 1h 2h 4h 6h 24h → 2h. small: 0.5 1 2 4 → 1.5h. big: 6 24 → 15h.
    """
    d = q.time_to_accept(ro)
    assert (d.count, d.median_seconds) == (7, 2 * 3600)
    per = by_model(q.time_to_accept, ro)
    assert per["small"].median_seconds == 1.5 * 3600
    assert per["big"].median_seconds == 15 * 3600
    assert per["cloud"].median_seconds == 3600


def test_router_hit_rate(ro: Store) -> None:
    """SPEC: "Tickets accepted on the tier the router first picked".

    Hits T1 T2 T4 T5; misses T3 (1→2), T6 (2→3), T9 (picked 2, accepted on 1 by explore).
    """
    r = q.router_hit_rate(ro)
    assert (r.numerator, r.denominator) == (4, 7)
    got = {m: (x.numerator, x.denominator) for m, x in by_model(q.router_hit_rate, ro).items()}
    assert got == {"small": (2, 4), "big": (1, 2), "cloud": (1, 1)}


# --- the 3 review metrics -------------------------------------------------------------


def test_reviewer_miss_rate(ro: Store) -> None:
    """SPEC: "Reviewer miss rate: your kickbacks on PRs the reviewer approved ÷ PRs it
    approved."

    rev approvals with a known result: T1 T2a3 T2a4 T3 T4 T5 T6a1 T6a2 T9 = 9 (T7 still
    waits on you); you kicked back T2a3 and T6a1. The shadow approval of T6a1 never counts.
    """
    r = q.reviewer_miss_rate(ro)
    assert (r.numerator, r.denominator) == (2, 9)
    assert q.reviewer_miss_rate(ro, F(model="rev")) == r
    shadow = q.reviewer_miss_rate(ro, F(model="shadow-rev"))
    assert (shadow.denominator, shadow.value) == (0, None)


def test_ai_kickbacks_per_ticket(ro: Store) -> None:
    """SPEC: "AI kickbacks per ticket, per writer model".

    One reviewer kickback (T2, small) over 8 tickets; small 1/5, big 0/3, cloud 0/2.
    """
    m = q.ai_kickbacks_per_ticket(ro)
    assert (m.total, m.count) == (1, 8)
    per = by_model(q.ai_kickbacks_per_ticket, ro)
    assert {k: (v.total, v.count) for k, v in per.items()} == {
        "small": (1, 5),
        "big": (0, 3),
        "cloud": (0, 2),
    }


def test_writer_reviewer_vs_strong_writer(ro: Store) -> None:
    """SPEC: "Writer + reviewer vs. strong writer alone: cost per accepted ticket for each,
    to confirm the split actually saves money."

    Writer + reviewer (tier 1–2 start, reviewed): T1 T2 T3 T4 T6 T9 = 3.03 over 6.
    Strong writer alone (tier 3 start, attempts only): T5 = 1.00 over 1.
    """
    p = q.writer_reviewer_vs_strong_writer(ro)
    assert (p.writer_reviewer.total, p.writer_reviewer.count) == (pytest.approx(3.03), 6)
    assert (p.strong_writer_alone.total, p.strong_writer_alone.count) == (1.0, 1)
    assert q.writer_reviewer_vs_strong_writer(ro, F(model="small")) == p  # model ignored


# --- the 2 trend lines ----------------------------------------------------------------


def test_trend_lines(ro: Store) -> None:
    """SPEC: "Cost per accepted ticket over time" and "Share of tickets solved locally".

    Week of 11-02: T1 T2 T3 T9, spend .63, all local. Week of 11-09: T4 T5 T6, spend 3.60,
    local T4 only. (Every fixture ticket was accepted in the week it was created; the
    week of acceptance is what buckets it, see the next tests.)
    """
    pts = q.trend(ro, bucket="week")
    assert [p.bucket for p in pts] == ["2026-11-02", "2026-11-09"]
    w1, w2 = pts
    assert (w1.accepted, w1.local) == (4, 4)
    assert w1.cost_per_accepted == pytest.approx(0.63 / 4)
    assert w1.local_share == 1.0
    assert (w2.accepted, w2.local) == (3, 1)
    assert w2.cost_per_accepted == pytest.approx(1.20)
    assert w2.local_share == pytest.approx(1 / 3)
    share = q.local_share(ro)
    assert (share.numerator, share.denominator) == (5, 7)


def test_trend_fills_empty_buckets(ro: Store) -> None:
    days = q.trend(ro, bucket="day")
    assert days[0].bucket == "2026-11-02" and days[-1].bucket == "2026-11-13"  # T1, T6 accepted
    assert len(days) == 12
    gap = next(p for p in days if p.bucket == "2026-11-05")  # only dropped T8
    assert (gap.accepted, gap.cost_per_accepted, gap.local_share) == (0, None, None)
    months = q.trend(ro, bucket="month")
    assert [p.bucket for p in months] == ["2026-11-01"]
    with pytest.raises(ValueError):
        q.trend(ro, bucket="year")  # type: ignore[arg-type]


def test_trend_buckets_by_the_week_the_ticket_was_accepted(tmp_path: Path) -> None:
    """#125: a ticket counts in the bucket it was accepted in (``done_at``), not the one
    it was created in.

    Three tickets created on 11-02 and accepted 11-03 ($1.00), 11-17 ($2.00) and 12-01
    ($3.00): one point per accepted week with its count and cost per accepted ticket,
    and the weeks of 11-09 and 11-23, with no accepted ticket, are empty points in
    between. Bucketed by ``created_at`` this would be a single point (3 accepted).
    """
    clock = Clock()
    s = Store(tmp_path / "accepted.db", clock=clock)
    accepted = [
        ("2026-11-03T12:00:00", 1.00),
        ("2026-11-17T12:00:00", 2.00),
        ("2026-12-01T12:00:00", 3.00),
    ]
    for n, (done, cost) in enumerate(accepted, 1):
        clock.at("2026-11-02T10:00:00")
        t = s.create_ticket(
            repo=APP, issue_number=n, title=f"t{n}", request="r", base_branch="main", routed_tier=1
        )
        a = s.add_attempt(t.id, model="small", tier=1, trigger="first", kind="local")
        s.finish_attempt(a.id, "accepted", cost_usd=cost)
        s.set_accepted_attempt(t.id, a.id)
        clock.at(done)
        s.set_column(t.id, "done")
    pts = q.trend(s, bucket="week")
    assert [(p.bucket, p.accepted) for p in pts] == [
        ("2026-11-02", 1),
        ("2026-11-09", 0),
        ("2026-11-16", 1),
        ("2026-11-23", 0),
        ("2026-11-30", 1),
    ]
    assert [(p.bucket, p.cost_per_accepted, p.local) for p in pts if p.accepted] == [
        ("2026-11-02", pytest.approx(1.00), 1),
        ("2026-11-16", pytest.approx(2.00), 1),
        ("2026-11-30", pytest.approx(3.00), 1),
    ]
    gaps = [p for p in pts if not p.accepted]
    assert [p.bucket for p in gaps] == ["2026-11-09", "2026-11-23"]
    for p in gaps:
        assert (p.spend_usd, p.cost_per_accepted, p.local_share) == (0.0, None, None)
    months = q.trend(s, bucket="month")
    assert [(p.bucket, p.accepted, p.cost_per_accepted) for p in months] == [
        ("2026-11-01", 2, pytest.approx(1.50)),
        ("2026-12-01", 1, pytest.approx(3.00)),
    ]
    s.close()


def test_solved_locally_counts_the_models_kind_not_its_tier(tmp_path: Path) -> None:
    """#122: a ticket is solved locally when the model that wrote the accepted change is
    local, whatever its tier. The 2026-12-08 data: 8 accepted tickets, ``inkling-2-mini``
    (tier 1) and ``qwen3.8-27b`` (tier 2) wrote one each, the cloud ``glm`` on tier 2
    wrote six. ``inkling-2-mini`` and ``qwen3.8-27b`` are in no config here (the query
    reads the kind stored on the attempt, never today's ``[[models]]``). Seven tickets
    were created in the week of 11-23 and are bucketed by the week they were accepted.
    """
    clock = Clock()
    s = Store(tmp_path / "local.db", clock=clock)
    tickets = [  # created, accepted, model, tier, kind
        ("2026-11-23T09:00:00", "2026-11-24T12:00:00", "inkling-2-mini", 1, "local"),
        ("2026-11-23T10:00:00", "2026-11-25T12:00:00", "qwen3.8-27b", 2, "local"),
        ("2026-11-24T10:00:00", "2026-11-26T12:00:00", "glm", 2, "cloud"),
        ("2026-11-24T11:00:00", "2026-12-02T12:00:00", "glm", 2, "cloud"),
        ("2026-11-25T10:00:00", "2026-12-07T12:00:00", "glm", 2, "cloud"),
        ("2026-11-25T11:00:00", "2026-12-08T12:00:00", "glm", 2, "cloud"),
        ("2026-11-26T10:00:00", "2026-12-08T13:00:00", "glm", 2, "cloud"),
        ("2026-12-07T10:00:00", "2026-12-08T14:00:00", "glm", 2, "cloud"),
    ]
    for n, (created, done, model, tier, kind) in enumerate(tickets, 1):
        clock.at(created)
        t = s.create_ticket(
            repo=APP, issue_number=n, title=f"t{n}", request="r", base_branch="main", routed_tier=1
        )
        a = s.add_attempt(t.id, model=model, tier=tier, trigger="first", kind=kind)  # type: ignore[arg-type]
        s.finish_attempt(a.id, "accepted", cost_usd=0.10)
        s.set_accepted_attempt(t.id, a.id)
        clock.at(done)
        s.set_column(t.id, "done")
    share = q.local_share(s)
    assert (share.numerator, share.denominator) == (2, 8)
    assert share.value == pytest.approx(0.25)
    pts = q.trend(s, bucket="week")
    assert [(p.bucket, p.accepted, p.local) for p in pts] == [
        ("2026-11-23", 3, 2),
        ("2026-11-30", 1, 0),
        ("2026-12-07", 4, 0),
    ]
    assert pts[0].local_share == pytest.approx(2 / 3)
    s.close()


def test_solved_locally_series_with_an_empty_week_in_the_middle(tmp_path: Path) -> None:
    """#122: a local model (no longer in any config) on tier 2 in the week of 11-23, the
    cloud ``glm`` on tier 1 in the week of 12-07, nothing accepted in between. The share
    series has an empty middle point and the chart joins the two weeks across it, each
    dot naming its value and the tickets behind it."""
    clock = Clock()
    s = Store(tmp_path / "gap.db", clock=clock)
    for n, (done, model, tier, kind) in enumerate(
        [
            ("2026-11-24T12:00:00", "qwen3.8-27b", 2, "local"),
            ("2026-12-08T12:00:00", "glm", 1, "cloud"),
        ],
        1,
    ):
        clock.at("2026-11-23T09:00:00")
        t = s.create_ticket(
            repo=APP, issue_number=n, title=f"t{n}", request="r", base_branch="main", routed_tier=1
        )
        a = s.add_attempt(t.id, model=model, tier=tier, trigger="first", kind=kind)  # type: ignore[arg-type]
        s.finish_attempt(a.id, "accepted", cost_usd=1.0)
        s.set_accepted_attempt(t.id, a.id)
        clock.at(done)
        s.set_column(t.id, "done")
    pts = q.trend(s, bucket="week")
    assert [(p.bucket, p.accepted, p.local_share) for p in pts] == [
        ("2026-11-23", 1, 1.0),
        ("2026-11-30", 0, None),
        ("2026-12-07", 1, 0.0),
    ]
    svg = line_chart(
        [(p.bucket, p.local_share) for p in pts],
        label="Share of tickets solved locally",
        fmt=lambda v: f"{v * 100:.0f}%",
        y_max=1.0,
        counts=[p.accepted for p in pts],
    )
    (ax, ay, at), (cx, cy, ct) = _dots(svg)
    assert (at, ct) == ("2026-11-23: 100% (1 accepted)", "2026-12-07: 0% (1 accepted)")
    assert _lines(svg) == [("line gap", f"{ax},{ay} {cx},{cy}")]
    s.close()


# --- exploration (non-vacuity target) -------------------------------------------------


def test_failed_exploration_never_counts_against_the_model(ro: Store) -> None:
    """SPEC: explore attempts "never count against a model in the metrics if they fail".

    T4 started with two failed explore attempts on small. If they counted, small would
    have 5 first-try starts (2/5) and 2 escalations of 6, and all models 4 → 3 of 7.
    """
    assert q.first_try_accept_rate(ro, F(model="small")) == q.Rate(2, 4)
    assert q.escalation_rate(ro, F(model="small")) == q.Rate(1, 5)
    assert q.first_try_accept_rate(ro) == q.Rate(4, 7)


def test_successful_exploration_counts(ro: Store) -> None:
    """T9's explore attempt succeeded on small: it is a first-try accept for small."""
    r = q.first_try_accept_rate(ro, F(model="small", repo=LIB))
    assert (r.numerator, r.denominator) == (1, 2)  # T3 no, T9 yes


# --- filters --------------------------------------------------------------------------


def test_filters_repo_date_and_model(ro: Store) -> None:
    assert q.first_try_accept_rate(ro, F(repo=LIB)) == q.Rate(2, 3)  # T3 T5 T9
    assert q.first_try_accept_rate(ro, F(since=date(2026, 11, 9))) == q.Rate(2, 3)  # T4 T5 T6
    # until is inclusive: 11-04 keeps T1 T2 T3
    assert q.first_try_accept_rate(ro, F(until=date(2026, 11, 4))) == q.Rate(1, 3)
    assert q.first_try_accept_rate(ro, F(model="small", repo=APP)) == q.Rate(1, 2)  # T1 T2
    one_day = F(since=date(2026, 11, 11), until=date(2026, 11, 11))
    assert q.cost_per_accepted_ticket(ro, one_day).total == pytest.approx(1.20)
    with pytest.raises(ValueError):
        F(since=date(2026, 11, 9), until=date(2026, 11, 1))


def test_no_data_is_none_not_zero(tmp_path: Path) -> None:
    s = Store(tmp_path / "empty.db")
    assert q.first_try_accept_rate(s).value is None
    assert q.kickbacks_per_ticket(s).value is None
    assert q.escalation_rate(s).value is None
    assert q.cost_per_accepted_ticket(s).value is None
    assert q.time_to_accept(s).median_seconds is None
    assert q.router_hit_rate(s).value is None
    assert q.reviewer_miss_rate(s).value is None
    assert q.ai_kickbacks_per_ticket(s).value is None
    p = q.writer_reviewer_vs_strong_writer(s)
    assert p.writer_reviewer.value is None and p.strong_writer_alone.value is None
    assert q.trend(s) == [] and q.local_share(s).value is None
    s.close()


def test_filter_values_are_bound_not_formatted(ro: Store, fx: Fixture) -> None:
    evil = "x' OR '1'='1"
    assert q.first_try_accept_rate(ro, F(model=evil)) == q.Rate(0, 0)
    assert q.first_try_accept_rate(ro, F(repo=evil)) == q.Rate(0, 0)
    assert q.first_try_accept_rate(ro, F(model="small'); DROP TABLE tickets; --")).denominator == 0
    assert len(fx.store.list_tickets()) == 9


def test_router_hit_skips_tickets_without_a_router_pick(tmp_path: Path) -> None:
    s = Store(tmp_path / "v1.db")
    t = s.create_ticket(repo=APP, issue_number=1, title="t", request="r", base_branch="main")
    a = s.add_attempt(t.id, model="small", tier=1, trigger="first")
    s.set_accepted_attempt(t.id, a.id)
    s.set_column(t.id, "done")
    assert q.router_hit_rate(s).denominator == 0
    assert q.first_try_accept_rate(s) == q.Rate(1, 1)
    s.close()


def test_report_rows(ro: Store) -> None:
    rep = q.report(ro)
    assert [w.model for w in rep.writers] == ["big", "cloud", "small"]
    assert [r.reviewer_model for r in rep.reviewers] == ["rev", "shadow-rev"]
    assert rep.overall.first_try_accept_rate == q.Rate(4, 7)
    assert [t.id for t in rep.recent][0] == 6  # newest merge first (T6, 11-13)
    only = q.report(ro, F(model="big"))
    assert [w.model for w in only.writers] == ["big"]


# --- the page -------------------------------------------------------------------------


@pytest.fixture
def client(fx: Fixture) -> TestClient:
    return TestClient(create_app(fx.path), base_url=BASE)


def test_page_shows_every_metric_and_escapes_db_text(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200
    body = r.text
    for heading in (
        "First-try accept",
        "Kickbacks / ticket",
        "Escalation rate",
        "Cost / accepted ticket",
        "Time to accept",
        "Router hit rate",
        "AI kickbacks / ticket",
        "Miss rate",
        "Strong writer alone",
        "Cost per accepted ticket",
        "Share of tickets solved locally",
        "Trends (by week the ticket was accepted)",  # #125: by done_at, not created_at
    ):
        assert heading in body
    assert "the ticket was created" not in body
    assert "57% <small>(4/7)</small>" in body  # first-try, all models
    assert body.count("<svg") == 3  # the two trend charts and the cost-per-ticket scatter
    assert '<script>alert("x")</script>' not in body
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; co" in body
    assert "<script" not in body  # no JavaScript at all
    assert "http://" not in body.replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert "secret note text" not in body


def _cloud_only(classifier_model: str | None = None) -> Config:
    """Every writer on a cloud model (tier 1 is GLM under its own name), as a user with
    no local model has it (#167)."""
    _inkling, glm, *claude = cfgmod.default_models()
    models = (dataclasses.replace(glm, name="glm-small", tier=1), glm, *claude)
    return Config(models=models, classifier_model=classifier_model)


def _page(cfg: Config, fx: Fixture) -> str:
    return TestClient(create_app(fx.path, config=cfg), base_url=BASE).get("/").text


def _headline(body: str) -> str:
    """The page's one headline paragraph, without its ``<p>`` tags."""
    (inner,) = re.findall(r'<p class="headline">(.*?)</p>', body)
    return inner


def test_page_hides_the_local_share_with_a_cloud_only_config(fx: Fixture, ro: Store) -> None:
    """#167: with no local writer model the share can only be 0% from now on, so the page
    shows neither the chart nor the "Solved locally" headline part. The cost chart is the
    one child of the ``.charts`` grid: no empty gap where the chart was."""
    body = _page(_cloud_only(), fx)
    assert "Share of tickets solved locally" not in body
    assert "Solved locally" not in body
    assert '<div class="charts"><div><h3>Cost per accepted ticket</h3><svg' in body
    assert "</svg></div></div><h3>Cost per merged ticket</h3>" in body
    assert body.count("<svg") == 2  # the cost trend and the scatter; no share chart
    m = q.report(ro, F()).overall.cost_per_accepted_ticket
    assert _headline(body) == (
        f"Cost per accepted ticket: {format_cost(m.value)} <small>({m.count} accepted)</small>"
    )


def test_page_shows_the_local_share_with_one_local_model(fx: Fixture, ro: Store) -> None:
    """#167: one local ``[[models]]`` entry is enough: the page shows the chart and the
    headline part, as before."""
    inkling, *_ = cfgmod.default_models()
    body = _page(Config(models=(inkling, *_cloud_only().models[1:])), fx)
    assert "<h3>Share of tickets solved locally</h3><svg" in body
    assert body.count("<svg") == 3  # cost trend, share and the cost-per-ticket scatter
    ls = q.report(ro, F()).local_share
    assert (ls.numerator, ls.denominator) == (5, 7)  # T5 and T6 were accepted on cloud
    assert _headline(body).startswith(
        f"Solved locally: {ls.value * 100:.0f}% <small>(5/7)</small> · Cost per accepted ticket: "
    )


@pytest.mark.parametrize("classifier", [None, "inkling-2-mini"])
def test_a_local_classifier_or_embedder_does_not_count(fx: Fixture, classifier: str | None) -> None:
    """#167: the config's only local models are the embedder and, with ``classifier``, a
    classifier that is no ``[[models]]`` entry. Neither writes a change, so the page
    still hides the chart and the headline part."""
    cfg = _cloud_only(classifier)
    assert cfg.embedder().kind == "local"
    assert (cfg.classifier() is not None) == (classifier is not None)
    body = _page(cfg, fx)
    assert "Share of tickets solved locally" not in body
    assert "Solved locally" not in body


def test_has_local_writer_counts_writers_only() -> None:
    """#167: a classifier that is also a ``[[models]]`` entry is a writer, so it counts."""
    assert has_local_writer(_cloud_only()) is False
    assert has_local_writer(_cloud_only("inkling-2-mini")) is False
    assert has_local_writer(Config(classifier_model="inkling-2-mini")) is True


def test_json_keeps_the_local_share_with_a_cloud_only_config(fx: Fixture, ro: Store) -> None:
    """#167: only the page hides the local share; ``/api/metrics`` still returns it."""
    c = TestClient(create_app(fx.path, config=_cloud_only()), base_url=BASE)
    rep = c.get("/api/metrics").json()["report"]
    want = q.report(ro, F())
    got = rep["local_share"]
    assert (got["numerator"], got["denominator"], got["value"]) == (
        want.local_share.numerator,
        want.local_share.denominator,
        want.local_share.value,
    )
    assert [p["local_share"] for p in rep["trend"]] == [p.local_share for p in want.trend]


def test_page_escapes_model_and_repo_names(tmp_path: Path) -> None:
    s = Store(tmp_path / "x.db")
    t = s.create_ticket(
        repo="<b>evil</b>/r", issue_number=1, title="t", request="r", base_branch="main"
    )
    s.add_attempt(t.id, model='"><img src=x onerror=alert(1)>', tier=1, trigger="first")
    s.close()
    body = TestClient(create_app(tmp_path / "x.db"), base_url=BASE).get("/").text
    assert "<img" not in body and "<b>evil" not in body
    assert "&lt;b&gt;evil&lt;/b&gt;/r" in body
    assert "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;" in body


def test_json_matches_queries(client: TestClient, ro: Store) -> None:
    r = client.get("/api/metrics", params={"repo": APP, "since": "2026-11-01"})
    assert r.status_code == 200
    rep = r.json()["report"]
    want = q.first_try_accept_rate(ro, F(repo=APP, since=date(2026, 11, 1)))
    got = rep["overall"]["first_try_accept_rate"]
    assert (got["numerator"], got["denominator"], got["value"]) == (
        want.numerator,
        want.denominator,
        want.value,
    )
    assert rep["filter"] == {"model": None, "repo": APP, "since": "2026-11-01", "until": None}
    assert rep["pipeline"]["strong_writer_alone"]["value"] is None  # no tier-3 start in app
    json.dumps(r.json())  # plain JSON


def test_page_filter_form_round_trips(client: TestClient) -> None:
    body = client.get("/", params={"model": "small", "repo": LIB, "bucket": "day"}).text
    assert '<option value="small" selected>small</option>' in body
    assert f'<option value="{LIB}" selected>{LIB}</option>' in body
    assert '<option value="day" selected>day</option>' in body
    assert 'method="get"' in body
    assert "All models" not in body  # one model row only


@pytest.mark.parametrize(
    "params",
    [{"since": "yesterday"}, {"bucket": "year"}, {"since": "2026-11-09", "until": "2026-11-01"}],
)
def test_bad_filters_are_400(client: TestClient, params: dict[str, str]) -> None:
    assert client.get("/", params=params).status_code == 400
    assert client.get("/api/metrics", params=params).status_code == 400


def test_missing_database_is_503(tmp_path: Path) -> None:
    c = TestClient(create_app(tmp_path / "nope.db"), base_url=BASE)
    assert c.get("/").status_code == 503
    assert c.get("/api/metrics").status_code == 503
    assert not (tmp_path / "nope.db").exists()  # the page never creates a database


def test_non_loopback_host_header_refused(fx: Fixture) -> None:
    """DNS-rebinding guard: a page on another origin cannot read the metrics."""
    app = create_app(fx.path)
    assert TestClient(app, base_url="http://evil.example").get("/").status_code == 403
    for base in ("http://localhost:8642", "http://[::1]:8642", BASE):
        assert TestClient(app, base_url=base).get("/").status_code == 200


def test_page_reads_while_worker_writes(fx: Fixture, client: TestClient) -> None:
    before = client.get("/api/metrics").json()["report"]["overall"]["escalation_rate"]
    t = fx.store.create_ticket(repo=APP, issue_number=99, title="n", request="r", base_branch="m")
    fx.store.add_attempt(t.id, model="small", tier=1, trigger="first")
    after = client.get("/api/metrics").json()["report"]["overall"]["escalation_rate"]
    assert after["denominator"] == before["denominator"] + 1  # fresh store per request


def _dots(svg: str) -> list[tuple[str, str, str]]:
    """Every dot of a chart: (cx, cy, title)."""
    return re.findall(
        r'<circle class="dot" cx="([\d.]+)" cy="([\d.]+)" r="[\d.]+"><title>([^<]*)</title>',
        svg,
    )


def _hits(svg: str) -> list[tuple[float, float, float, float, str]]:
    """Every hit target of a chart, in order: (x, y, width, height, title)."""
    return [
        (float(a), float(b), float(c), float(d), t)
        for a, b, c, d, t in re.findall(
            r'<rect class="hit" fill="transparent" x="([\d.]+)" y="([\d.]+)" '
            r'width="([\d.]+)" height="([\d.]+)"><title>([^<]*)</title></rect>',
            svg,
        )
    ]


def _lines(svg: str) -> list[tuple[str, str]]:
    """Every line of a chart: (class, points)."""
    return re.findall(r'<polyline class="([^"]*)" points="([^"]*)"/>', svg)


def _y_labels(svg: str) -> list[str]:
    """A chart's y axis labels, bottom to top (the bucket labels come after the dots)."""
    return re.findall(r'<text class="axis"[^>]*>([^<]*)</text>', svg.split("<circle", 1)[0])


def test_line_chart_gaps_and_escaping() -> None:
    svg = line_chart(
        [("<a>", 1.0), ("b", None), ("c", 2.0), ("d", 3.0)], label="L&<", fmt=lambda v: f"{v}"
    )
    (ax, ay, _), (cx, cy, _), (dx, dy, _) = _dots(svg)
    assert _lines(svg) == [
        ("line gap", f"{ax},{ay} {cx},{cy}"),  # dashed, across the empty bucket b
        ("line", f"{cx},{cy} {dx},{dy}"),  # solid, c–d
    ]
    assert len(_dots(svg)) == 3
    assert "&lt;a&gt;" in svg and "L&amp;&lt;" in svg
    assert "no accepted tickets" in line_chart([("a", None)], label="x", fmt=str)


def test_line_chart_joins_the_points_around_an_empty_bucket() -> None:
    """#126: an empty bucket no longer cuts the line into loose runs: the points on
    either side are joined, by one segment however many buckets are empty in a row."""
    svg = line_chart([("a", 1.0), ("b", None), ("c", None), ("d", 4.0)], label="L", fmt=str)
    (ax, ay, _), (dx, dy, _) = _dots(svg)
    assert _lines(svg) == [("line gap", f"{ax},{ay} {dx},{dy}")]
    svg = line_chart([("a", 1.0), ("b", None), ("c", 2.0), ("d", None)], label="L", fmt=str)
    (ax, ay, _), (cx, cy, _) = _dots(svg)
    assert _lines(svg) == [("line gap", f"{ax},{ay} {cx},{cy}")]


def test_line_chart_single_point_is_a_dot() -> None:
    """#126: a lone point (a one-point series, or one with no neighbour to draw to)
    is still a dot."""
    svg = line_chart([("2026-11-02", 0.5)], label="L", fmt=format_cost)
    assert [t for _, _, t in _dots(svg)] == ["2026-11-02: $0.50"]
    assert _lines(svg) == []
    svg = line_chart([("a", 1.0), ("b", None), ("c", 2.0)], label="L", fmt=str)
    assert len(_dots(svg)) == 2
    assert [cls for cls, _ in _lines(svg)] == ["line gap"]  # no run long enough for a solid line


def test_line_chart_dots_say_their_value_and_the_tickets_behind_them() -> None:
    """#126: each dot's <title> carries its value and the accepted tickets behind it."""
    svg = line_chart(
        [("a", 0.5), ("b", None), ("c", 1.0)], label="L", fmt=format_cost, counts=[3, 0, 1]
    )
    assert [t for _, _, t in _dots(svg)] == ["a: $0.50 (3 accepted)", "c: $1.00 (1 accepted)"]
    assert [t for _, _, t in _dots(line_chart([("a", 0.5)], label="L", fmt=str))] == ["a: 0.5"]


def test_line_chart_dots_have_a_wide_hit_target() -> None:
    """#191: beside each dot sits a transparent column as high as the plot and as wide
    as the room up to the points next to it, carrying the dot's text: the value shows
    from anywhere in the column, not only on the 3.5 px dot. The columns share edges
    and never overlap, so no point's target hides a neighbour's."""
    svg = line_chart(
        [("<a>", 0.5), ("b", None), ("c", 1.0)], label="L", fmt=format_cost, counts=[3, 0, 1]
    )
    assert _hits(svg) == [
        (64.0, 16.0, 280.0, 164.0, "&lt;a&gt;: $0.50 (3 accepted)"),  # plot edge to x(b)
        (344.0, 16.0, 280.0, 164.0, "c: $1.00 (1 accepted)"),  # x(b) to the plot edge
    ]
    assert _hits(line_chart([("2026-11-02", 0.5)], label="L", fmt=format_cost)) == [
        (64.0, 16.0, 560.0, 164.0, "2026-11-02: $0.50")
    ]
    dense = line_chart([(str(i), float(i)) for i in range(30)], label="L", fmt=str)
    hits = _hits(dense)
    assert len(hits) == 30
    for (x0, _, w0, _, _), (x1, _, _, _, _) in zip(hits, hits[1:], strict=False):
        assert x0 + w0 == pytest.approx(x1, abs=0.2)  # 19.3 px apart: only an edge in common
    # Each dot is over its own column (the end points sit on the plot's edge, where
    # their column is cut).
    for (x0, _, w0, _, _), (dx, _, _) in zip(hits, _dots(dense), strict=True):
        assert x0 <= float(dx) <= x0 + w0
    assert (hits[0][0], hits[-1][0] + hits[-1][2]) == (64.0, 624.0)  # within the plot


@pytest.mark.parametrize(
    "value,top",
    [
        (0.0, 1.0),
        (0.03, 0.05),
        (0.1575, 0.2),
        (0.88, 1.0),
        (1.2, 2.0),
        (1.77, 2.0),
        (2.0, 5.0),
        (7.3, 10.0),
        (12.0, 20.0),
        (420.0, 500.0),
    ],
)
def test_nice_max_is_round_and_above_the_value(value: float, top: float) -> None:
    assert nice_max(value) == top
    assert top >= value


def test_line_chart_axis_ends_on_a_round_number_above_the_data() -> None:
    """#126: the cost chart's y axis ends on a round 1/2/5 × 10^n above its largest
    point, so its labels read $0.00 / $1.00 / $2.00 rather than $0.00 / $0.88 / $1.77.
    The share chart keeps 0 to 100%."""
    svg = line_chart([("a", 0.4), ("b", 1.77)], label="L", fmt=format_cost)
    assert _y_labels(svg) == ["$0.00", "$1.00", "$2.00"]
    assert _y_labels(line_chart([("a", 0.88)], label="L", fmt=format_cost)) == [
        "$0.00",
        "$0.50",
        "$1.00",
    ]
    assert _y_labels(line_chart([("a", 0.0)], label="L", fmt=format_cost)) == [
        "$0.00",
        "$0.50",
        "$1.00",
    ]
    share = line_chart(
        [("a", 0.2), ("b", 1.0)], label="L", fmt=lambda v: f"{v * 100:.0f}%", y_max=1.0
    )
    assert _y_labels(share) == ["0%", "50%", "100%"]


def test_page_trend_charts_are_readable(client: TestClient) -> None:
    """#126 on the page: each dot names the accepted tickets behind it, the cost axis
    ends on $2.00 above the $1.20 of the week of 11-09, the share axis stays at 100%,
    and by day (the 11-05 bucket holds only dropped T8) the gaps are drawn dashed."""
    body = client.get("/").text
    for title in (
        "<title>Nov 2, 2026 - Nov 8, 2026: $0.16 (4 accepted)</title>",
        "<title>Nov 9, 2026 - Nov 15, 2026: $1.20 (3 accepted)</title>",
        "<title>Nov 2, 2026 - Nov 8, 2026: 100% (4 accepted)</title>",
        "<title>Nov 9, 2026 - Nov 15, 2026: 33% (3 accepted)</title>",
    ):
        assert title in body
    cost, share, _scatter = re.findall(r"<svg.*?</svg>", body)  # the scatter is third
    assert _y_labels(cost) == ["$0.00", "$1.00", "$2.00"]
    assert _y_labels(share) == ["0%", "50%", "100%"]
    assert "svg .line.gap { stroke-dasharray" in body
    cost, _, _scatter = re.findall(r"<svg.*?</svg>", client.get("/", params={"bucket": "day"}).text)
    assert [cls for cls, _ in _lines(cost)] == ["line gap"] * 3 + ["line"] * 2


# --- serving on loopback only ---------------------------------------------------------


def test_serve_refuses_non_loopback_hosts(fx: Fixture) -> None:
    for host in ("0.0.0.0", "192.168.1.5", "example.com", "::"):
        with pytest.raises(ValueError, match="loopback"):
            serve(fx.path, host=host, port=0)
        with pytest.raises(ValueError, match="loopback"):
            MetricsServer(fx.path, host=host, port=0)


def test_metrics_server_on_a_real_loopback_socket(fx: Fixture) -> None:
    with MetricsServer(fx.path, port=0) as srv:
        assert srv.url.startswith("http://127.0.0.1:")
        r = httpx.get(srv.url + "api/metrics", timeout=5)
        assert r.status_code == 200
        assert r.json()["report"]["overall"]["first_try_accept_rate"]["numerator"] == 4


# --- summary comment ------------------------------------------------------------------


def _parts(fx: Fixture, name: str):
    s, tid = fx.store, fx.ids[name]
    return (
        s.get_ticket(tid),
        s.list_attempts(tid),
        s.list_reviews(ticket_id=tid, shadow=False),
        s.list_kickbacks(ticket_id=tid),
    )


def test_summary_line_lists_model_attempts_kickbacks_cost_time(fx: Fixture) -> None:
    """SPEC: "a one-line summary comment on the issue: model, attempts, kickbacks and cost"."""
    line = summary_line(*_parts(fx, "T6"))
    assert line == (
        "foreman-inator summary: solved by cloud (tier 3), started on tier 2 · 2 attempts · "
        "1 kickback (1 yours, 0 AI reviewer) · cost $2.30 · 1d from label to merge"
    )
    line = summary_line(*_parts(fx, "T2"))
    assert line == (
        "foreman-inator summary: solved by small (tier 1) · 4 attempts · "
        "2 kickbacks (1 yours, 1 AI reviewer) · cost $0.30 · 4h from label to merge"
    )
    assert "\n" not in line


def test_summary_has_no_notes_reasoning_or_output(fx: Fixture) -> None:
    ticket, attempts, reviews, kickbacks = _parts(fx, "T2")
    line = summary_line(ticket, attempts, reviews, kickbacks)
    assert "secret note text" not in line
    assert ticket.title not in line and ticket.request not in line


def test_summary_shadow_review_cost_left_out(fx: Fixture) -> None:
    s, tid = fx.store, fx.ids["T1"]
    all_reviews = s.list_reviews(ticket_id=tid)  # includes the $0.50 shadow review
    line = summary_line(s.get_ticket(tid), s.list_attempts(tid), all_reviews, [])
    assert "cost $0.10" in line and "0 kickbacks" in line


def test_format_duration() -> None:
    assert [format_duration(x) for x in (None, 5, 61, 3600, 3660, 86400, 90000)] == [
        "unknown",
        "5s",
        "1m",
        "1h",
        "1h 1m",
        "1d",
        "1d 1h",
    ]


def test_post_summary_is_idempotent(fx: Fixture) -> None:
    gh = FakeGitHub()
    gh.create_repo(APP)
    tid = fx.ids["T6"]
    t = fx.store.get_ticket(tid)
    # The fixture's issue number has to exist on the fake: create issues up to it.
    while gh.create_issue(APP, "x") < t.issue_number:
        pass
    gh.comment_as(APP, t.issue_number, summary_marker(tid) + "\nforged", by="mallory")
    first = post_summary(gh, fx.store, tid)
    assert first.posted is True
    assert first.body.splitlines()[0] == summary_marker(tid)
    assert re.fullmatch(r"foreman-inator summary: [^\n]+", first.body.splitlines()[1])
    again = post_summary(gh, fx.store, tid)  # a retried action
    assert again.posted is False and again.comment == first.comment
    posted = gh.writes_named("post_comment")
    assert len(posted) == 1
    bodies = [c.body for c in gh.list_issue_comments(APP, t.issue_number) if c.author == BOT_LOGIN]
    assert bodies == [first.body]
