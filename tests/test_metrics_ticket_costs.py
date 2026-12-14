"""Cost per merged ticket (GH #197): a scatter with one dot per ticket merged in the
range, its merge time (``done_at``, what the cost trend buckets by) against everything
it cost (the cost-per-accepted-ticket sum), coloured by the model that wrote the
accepted change.

``World`` fills a store with (times UTC; a cost is the attempts' plus the non-shadow
reviews'):

#1 acme/app "Fix login"        created 11-02: alpha $0.10 + review $0.05; merged
                               11-03 12:00 → $0.15, 1 attempt, alpha
#2 acme/lib "Add <script> tag" created 11-03: beta $0.10 failed checks, then beta $0.10
                               + review $0.05; merged 11-05 09:30 → $0.25, 2 attempts, beta
#3 acme/app "Escalate me"      created 11-04: alpha $0.10 failed checks → beta (tier 3)
                               $0.20 + review $0.05 + shadow review $9.99; merged 11-06
                               10:00 → $0.35, 2 attempts, beta (started on alpha)
#4 acme/app "Cloud one"        created 11-05: gamma $1.00 + review $0.10; merged 11-07
                               10:00 → $1.10, 1 attempt, gamma
#5 acme/app open ("testing")   $0.55 spent: not merged, no dot
#6 acme/app done with no accepted attempt: no dot
#7 acme/app "Pick a winner"    ab:pair created 11-06. Side A: alpha $0.40 on the plan (80
                               credits) + review $0.05, dropped. Side B: beta $2.00 +
                               review $0.05 + shadow review $7.00, merged 11-08 11:00 →
                               B carries A's spend: $2.50, 1 attempt, beta, $0.40 of it
                               on the plan
#8 acme/app "On the plan"      created 11-07: alpha $0.85 on the plan ($0.60 for 125
                               credits + $0.25 for 40) + metered review $0.05; merged
                               11-09 12:00 → $0.90, of which $0.05 paid
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from foreman_inator.db.store import Store
from foreman_inator.metrics import queries as q
from foreman_inator.metrics.web import create_app
from foreman_inator.pr.publisher import plan_paid_usd

APP, LIB = "acme/app", "acme/lib"
BASE = "http://127.0.0.1:8642"
F = q.MetricsFilter
#: The merged tickets, oldest merge first (the dropped side of #7 is none of them).
ORDER = ["t1", "t2", "t3", "t4", "t7b", "t8"]
EMPTY = '<p class="empty">Cost per merged ticket: no accepted tickets in this range.</p>'


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 11, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.t

    def at(self, text: str) -> None:
        self.t = datetime.fromisoformat(text).replace(tzinfo=UTC)


class World:
    """A store, the calls that fill it, and ``ids``: each ticket's key → its id."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.clock = Clock()
        self.store = Store(path, clock=self.clock)
        self.ids: dict[str, int] = {}

    def ticket(
        self,
        key: str,
        issue: int,
        created: str,
        *,
        title: str,
        repo: str = APP,
        routed: int = 1,
        side: str | None = None,
    ) -> int:
        self.clock.at(created)
        t = self.store.create_ticket(
            repo=repo,
            issue_number=issue,
            title=title,
            request="do it",
            base_branch="main",
            routed_tier=routed,
            pair_side=side,  # type: ignore[arg-type]
        )
        self.store.set_column(t.id, "in_progress")
        self.ids[key] = t.id
        return t.id

    def attempt(
        self, tid: int, model: str, tier: int, cost: float, *, trigger: str = "first"
    ) -> int:
        a = self.store.add_attempt(tid, model=model, tier=tier, trigger=trigger)  # type: ignore[arg-type]
        a = self.store.finish_attempt(a.id, None, cost_usd=cost)
        return a.id

    def failed(self, tid: int, model: str, cost: float) -> None:
        a = self.store.add_attempt(tid, model=model, tier=1, trigger="first")
        self.store.finish_attempt(a.id, "failed_checks", cost_usd=cost)

    def plan_call(self, aid: int, cost: float, credits: float) -> None:
        """One writer call on a flat-fee plan: its ledger row, at list price."""
        a = self.store.get_attempt(aid)
        self.store.record_spend(
            "live",
            cost,
            model=a.model,
            ticket_id=a.ticket_id,
            attempt_id=aid,
            plan=True,
            credits=credits,
        )

    def review(self, aid: int, cost: float, *, shadow: bool = False) -> None:
        self.store.record_review(
            aid, reviewer_model="rev", verdict="approve", cost_usd=cost, shadow=shadow
        )

    def merge(self, tid: int, aid: int, done: str) -> None:
        self.store.set_accepted_attempt(tid, aid)
        self.clock.at(done)
        self.store.set_column(tid, "done")

    def costs(self, filt: q.MetricsFilter | None = None) -> list[q.TicketCost]:
        return q.ticket_costs(self.store, filt)

    def page(self, **params: str) -> str:
        return TestClient(create_app(self.path), base_url=BASE).get("/", params=params).text


def standard(w: World) -> None:
    t = w.ticket("t1", 1, "2026-11-02T10:00:00", title="Fix login")
    a = w.attempt(t, "alpha", 1, 0.10)
    w.review(a, 0.05)
    w.merge(t, a, "2026-11-03T12:00:00")

    t = w.ticket("t2", 2, "2026-11-03T09:00:00", title="Add <script> tag", repo=LIB)
    w.failed(t, "beta", 0.10)
    a = w.attempt(t, "beta", 1, 0.10)
    w.review(a, 0.05)
    w.merge(t, a, "2026-11-05T09:30:00")

    t = w.ticket("t3", 3, "2026-11-04T08:00:00", title="Escalate me")
    w.failed(t, "alpha", 0.10)
    a = w.attempt(t, "beta", 3, 0.20, trigger="escalation")
    w.review(a, 0.05)
    w.review(a, 9.99, shadow=True)
    w.merge(t, a, "2026-11-06T10:00:00")

    t = w.ticket("t4", 4, "2026-11-05T09:00:00", title="Cloud one", routed=3)
    a = w.attempt(t, "gamma", 3, 1.00)
    w.review(a, 0.10)
    w.merge(t, a, "2026-11-07T10:00:00")

    # #7: ab:pair. Side B is merged and wins; side A is dropped, so B carries its spend.
    t7a = w.ticket("t7a", 7, "2026-11-06T11:00:00", title="Pick a winner")
    a = w.attempt(t7a, "alpha", 1, 0.40)
    w.plan_call(a, 0.40, 80)
    w.review(a, 0.05)
    t7b = w.ticket("t7b", 7, "2026-11-06T11:01:00", title="Pick a winner", side="b")
    a = w.attempt(t7b, "beta", 1, 2.00)
    w.review(a, 0.05)
    w.review(a, 7.00, shadow=True)
    w.clock.at("2026-11-06T11:02:00")
    pair = w.store.create_pair(
        ticket_a=t7a, ticket_b=t7b, opponent_variant="beta-v1", opponent_reason="challenger"
    )
    w.merge(t7b, a, "2026-11-08T11:00:00")
    w.store.set_column(t7a, "dropped")
    w.store.decide_pair(pair.id, winner_ticket_id=t7b, loser_outcome="merged_other")

    # #5: still open. #6: done, but nothing was accepted on it.
    t = w.ticket("t5", 5, "2026-11-06T12:00:00", title="Still open")
    a = w.attempt(t, "alpha", 1, 0.50)
    w.review(a, 0.05)
    w.store.set_column(t, "testing")
    t = w.ticket("t6", 6, "2026-11-06T13:00:00", title="Closed by hand")
    w.attempt(t, "alpha", 1, 0.30)
    w.store.set_column(t, "done")

    t = w.ticket("t8", 8, "2026-11-07T09:00:00", title="On the plan", routed=2)
    a = w.attempt(t, "alpha", 2, 0.85)
    w.plan_call(a, 0.60, 125)
    w.plan_call(a, 0.25, 40)
    w.review(a, 0.05)
    w.merge(t, a, "2026-11-09T12:00:00")


@pytest.fixture
def make(tmp_path: Path) -> Callable[..., World]:
    worlds: list[World] = []

    def _make(name: str = "fman.db") -> World:
        w = World(tmp_path / name)
        worlds.append(w)
        return w

    yield _make
    for w in worlds:
        w.store.close()


@pytest.fixture
def w(make: Callable[..., World]) -> World:
    world = make()
    standard(world)
    return world


# =========================================================================== the query


def test_one_row_per_merged_ticket_with_its_total_cost(w: World) -> None:
    rows = w.costs()
    assert [(r.id, r.repo, r.issue_number, r.title, r.accepted_model) for r in rows] == [
        (w.ids["t1"], APP, 1, "Fix login", "alpha"),
        (w.ids["t2"], LIB, 2, "Add <script> tag", "beta"),
        (w.ids["t3"], APP, 3, "Escalate me", "beta"),  # the model that wrote the change
        (w.ids["t4"], APP, 4, "Cloud one", "gamma"),
        (w.ids["t7b"], APP, 7, "Pick a winner", "beta"),
        (w.ids["t8"], APP, 8, "On the plan", "alpha"),
    ]
    # oldest merge first; #5 (open), #6 (nothing accepted) and #7's dropped side are out
    assert [r.done_at for r in rows] == [
        f"2026-11-{day}T{time}.000000+00:00"
        for day, time in (
            ("03", "12:00:00"),
            ("05", "09:30:00"),
            ("06", "10:00:00"),
            ("07", "10:00:00"),
            ("08", "11:00:00"),
            ("09", "12:00:00"),
        )
    ]
    assert [r.attempts for r in rows] == [1, 2, 2, 1, 1, 1]
    assert [r.spend_usd for r in rows] == pytest.approx([0.15, 0.25, 0.35, 1.10, 2.50, 0.90])


def test_the_dots_add_up_to_cost_per_accepted_ticket_and_the_trend(w: World) -> None:
    """Nothing is averaged away: the rows are the tickets behind the mean, and their sum
    is the trend's spend."""
    rows = w.costs()
    mean = q.cost_per_accepted_ticket(w.store)
    assert (mean.count, mean.total) == (6, pytest.approx(5.25))
    assert len(rows) == mean.count
    assert sum(r.spend_usd for r in rows) == pytest.approx(mean.total)
    points = q.trend(w.store)  # the week of Nov 2 (five tickets) and the week of Nov 9
    assert [p.accepted for p in points] == [5, 1]
    assert sum(p.spend_usd for p in points) == pytest.approx(sum(r.spend_usd for r in rows))
    only_lib = w.costs(F(repo=LIB))
    assert sum(r.spend_usd for r in only_lib) == pytest.approx(
        q.cost_per_accepted_ticket(w.store, F(repo=LIB)).total
    )


def test_a_pair_winner_carries_the_losers_spend_and_its_plan_calls(w: World) -> None:
    rows = {r.id: r for r in w.costs()}
    assert w.ids["t7a"] not in rows  # the dropped side has no dot of its own
    winner = rows[w.ids["t7b"]]
    assert winner.spend_usd == pytest.approx(2.50)  # own $2.05 + side A's $0.45
    assert winner.attempts == 1  # its own attempts only
    plan = winner.plan
    assert plan is not None
    assert (plan.list_usd, plan.credits, plan.calls, plan.calls_without_credits) == pytest.approx(
        (0.40, 80.0, 1, 0)
    )


def test_the_plan_part_and_the_cash_part_of_a_cost(w: World) -> None:
    rows = {r.id: r for r in w.costs()}
    plan = rows[w.ids["t8"]].plan
    assert plan is not None
    assert (plan.list_usd, plan.credits, plan.calls) == pytest.approx((0.85, 165.0, 2))
    assert plan_paid_usd(rows[w.ids["t8"]].spend_usd, plan) == pytest.approx(0.05)
    assert rows[w.ids["t1"]].plan is None  # metered calls only


def test_the_page_filters_select_the_tickets(w: World) -> None:
    def keys(filt: q.MetricsFilter) -> list[str]:
        by_id = {i: k for k, i in w.ids.items()}
        return [by_id[r.id] for r in w.costs(filt)]

    assert keys(F(repo=LIB)) == ["t2"]
    assert keys(F(model="alpha")) == ["t1", "t3", "t8"]  # tickets started on alpha
    assert keys(F(model="beta")) == ["t2", "t7b"]
    assert keys(F(model="gamma")) == ["t4"]
    assert keys(F(since=date(2026, 11, 4))) == ["t3", "t4", "t7b", "t8"]  # by created_at
    assert keys(F(until=date(2026, 11, 5))) == ["t1", "t2", "t3", "t4"]
    assert keys(F(repo="acme/nope")) == []


def test_the_report_and_its_json_carry_the_rows(w: World) -> None:
    rep = q.report(w.store)
    assert [r.id for r in rep.ticket_costs] == [w.ids[k] for k in ORDER]
    data = TestClient(create_app(w.path), base_url=BASE).get("/api/metrics").json()
    assert data["report"]["ticket_costs"][-1] == {
        "id": w.ids["t8"],
        "repo": APP,
        "issue_number": 8,
        "title": "On the plan",
        "accepted_model": "alpha",
        "done_at": "2026-11-09T12:00:00.000000+00:00",
        "attempts": 1,
        "spend_usd": pytest.approx(0.90),
        "plan": {
            "list_usd": pytest.approx(0.85),
            "credits": pytest.approx(165.0),
            "calls": 2,
            "calls_without_credits": 0,
        },
    }


# =========================================================================== the page


@dataclass(frozen=True)
class Dot:
    x: float
    y: float
    colour: str
    title: str


def _block(body: str) -> str:
    """The chart's block: from its heading up to the next section."""
    (block,) = re.findall(r"<h3>Cost per merged ticket</h3>(.*?)<h2>", body, re.S)
    return block


def _dots(block: str) -> list[Dot]:
    found = re.findall(
        r'<circle class="ticket" cx="([\d.]+)" cy="([\d.]+)" r="3.5" fill="(#[0-9a-f]{6})">'
        r"<title>([^<]*)</title></circle>",
        block,
    )
    return [Dot(float(x), float(y), colour, title) for x, y, colour, title in found]


def _labels(block: str) -> list[str]:
    """The chart's axis labels: the three y labels, then the three x labels."""
    return re.findall(r'<text class="axis"[^>]*>([^<]*)</text>', block)


def _legend(block: str) -> list[tuple[str, str]]:
    return re.findall(
        r'<span><i class="swatch" style="background:(#[0-9a-f]{6})"></i>(.*?)</span>', block
    )


def _apart(dots: list[Dot]) -> bool:
    """No two dots within 8px on both axes: each can be hovered on its own."""
    return all(
        abs(a.x - b.x) >= 8 or abs(a.y - b.y) >= 8
        for i, a in enumerate(dots)
        for b in dots[i + 1 :]
    )


def test_one_dot_per_merged_ticket_each_with_its_ticket_on_hover(w: World) -> None:
    dots = _dots(_block(w.page()))
    assert [d.title for d in dots] == [
        "acme/app#1 Fix login · merged 2026-11-03 12:00 UTC · cost $0.15 · 1 attempt"
        " · accepted on alpha",
        "acme/lib#2 Add &lt;script&gt; tag · merged 2026-11-05 09:30 UTC · cost $0.25"
        " · 2 attempts · accepted on beta",
        "acme/app#3 Escalate me · merged 2026-11-06 10:00 UTC · cost $0.35 · 2 attempts"
        " · accepted on beta",
        "acme/app#4 Cloud one · merged 2026-11-07 10:00 UTC · cost $1.10 · 1 attempt"
        " · accepted on gamma",
        "acme/app#7 Pick a winner · merged 2026-11-08 11:00 UTC · cost $2.50 ($2.10 paid"
        " + $0.40 on the plan at list price) · 1 attempt · accepted on beta",
        "acme/app#8 On the plan · merged 2026-11-09 12:00 UTC · cost $0.90 ($0.05 paid"
        " + $0.85 on the plan at list price) · 1 attempt · accepted on alpha",
    ]


def test_positions_axes_and_legend(w: World) -> None:
    """The chart block is one SVG (a 1180 × 240 viewBox, plot 64..1164 × 16..200) with
    the legend under it. The x axis runs over whole days, 11-03 through 11-09 here
    (157.1 px a day); the cost axis ends on $5.00 above the $2.50 top ticket."""
    block = _block(w.page())
    assert block.count("<svg") == 1
    labels = _labels(block)
    assert labels[:3] == ["$0.00", "$2.50", "$5.00"]
    assert labels[3:] == ["2026-11-03", "2026-11-06", "2026-11-09"]
    dots = _dots(block)
    assert [d.x for d in dots] == pytest.approx(
        [142.6, 440.5, 600.9, 758.0, 921.7, 1085.4], abs=0.06
    )
    assert [d.y for d in dots] == pytest.approx(
        [194.5, 190.8, 187.1, 159.5, 108.0, 166.9], abs=0.06
    )
    assert all(64 <= d.x <= 1164 and 16 <= d.y <= 200 for d in dots)
    assert _apart(dots)
    assert "dots were moved" not in block


def test_dots_are_coloured_by_the_model_that_wrote_the_change(w: World) -> None:
    block = _block(w.page())
    assert [(d.colour, d.title.rsplit("accepted on ", 1)[1]) for d in _dots(block)] == [
        ("#4f46e5", "alpha"),
        ("#0891b2", "beta"),
        ("#0891b2", "beta"),  # #3 started on alpha, but beta wrote the merged change
        ("#d97706", "gamma"),
        ("#0891b2", "beta"),
        ("#4f46e5", "alpha"),
    ]
    assert _legend(block) == [("#4f46e5", "alpha"), ("#0891b2", "beta"), ("#d97706", "gamma")]


def test_the_x_axis_covers_the_selected_range(w: World) -> None:
    block = _block(w.page(since="2026-11-01", until="2026-11-30"))
    assert _labels(block)[3:] == ["2026-11-01", "2026-11-16", "2026-11-30"]
    xs = [d.x for d in _dots(block)]
    assert xs[0] == pytest.approx(155.7, abs=0.06)  # #1, 11-03 12:00: 2.5 of 30 days
    assert xs[-1] == pytest.approx(375.7, abs=0.06)  # #8, 11-09 12:00: 8.5 of 30 days
    # A ticket created before ``until`` may merge after it: the axis grows to hold it.
    block = _block(w.page(until="2026-11-03"))  # #1 (merged 11-03) and #2 (merged 11-05)
    assert _labels(block)[3:] == ["2026-11-03", "2026-11-04", "2026-11-05"]
    assert [d.x for d in _dots(block)] == pytest.approx([247.3, 942.5], abs=0.06)


def test_a_range_of_two_days_or_less_is_labelled_to_the_minute(w: World) -> None:
    block = _block(w.page(since="2026-11-02", until="2026-11-02"))  # #1 only
    assert _labels(block)[3:] == ["2026-11-02 00:00", "2026-11-03 00:00", "2026-11-04 00:00"]
    assert [d.x for d in _dots(block)] == pytest.approx([889.0], abs=0.06)  # 11-03 12:00


def test_the_chart_escapes_titles_and_model_names(make: Callable[..., World]) -> None:
    w = make("evil.db")
    t = w.ticket("x", 1, "2026-11-10T09:00:00", title='Use "quotes" & <b>bold</b>')
    a = w.attempt(t, '"><img src=x onerror=alert(1)>', 1, 0.10)
    w.merge(t, a, "2026-11-10T10:00:00")
    body = w.page()
    assert "<img src=x" not in body
    assert "<b>bold</b>" not in body
    assert "<script" not in body  # no JavaScript at all
    assert "http://" not in body.replace('xmlns="http://www.w3.org/2000/svg"', "")
    block = _block(body)
    (dot,) = _dots(block)
    assert dot.title == (
        "acme/app#1 Use &quot;quotes&quot; &amp; &lt;b&gt;bold&lt;/b&gt; · merged"
        " 2026-11-10 10:00 UTC · cost $0.10 · 1 attempt · accepted on"
        " &quot;&gt;&lt;img src=x onerror=alert(1)&gt;"
    )
    assert _legend(block) == [("#4f46e5", "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;")]


def test_without_a_merged_ticket_the_chart_says_so(w: World, make: Callable[..., World]) -> None:
    assert _block(w.page(repo="acme/nope")) == EMPTY  # tickets, but none in the filter
    assert _block(make("nothing.db").page()) == EMPTY  # not a ticket in the store


def test_the_chart_sits_under_the_trends_with_a_legend_and_a_caption(w: World) -> None:
    body = w.page()
    before, after = body.split("<h3>Cost per merged ticket</h3>", 1)
    assert before.count("<svg") == 2  # the two trend charts
    assert body.count("<svg") == 3
    assert after.startswith('<svg class="chart"')
    rest = after.split("</svg>", 1)[1]
    assert rest.startswith('<p class="legend">')
    assert "<h2>Latest closed tickets</h2>" in rest
    assert "Each dot is one ticket merged in the range" in rest
    assert "svg .ticket" in body and ".legend .swatch" in body


def test_tickets_merged_moments_apart_each_stay_visible_and_hoverable(
    make: Callable[..., World],
) -> None:
    w = make("close.db")
    for n, moment in enumerate(("12:00:00", "12:00:30", "12:01:00"), start=1):
        t = w.ticket(f"c{n}", n, "2026-11-10T09:00:00", title=f"Close {n}")
        a = w.attempt(t, "alpha", 1, 0.15)
        w.merge(t, a, f"2026-11-10T{moment}")
    block = _block(w.page())
    dots = _dots(block)
    assert _apart(dots)
    assert [d.x for d in dots] == pytest.approx([614.0, 622.4, 630.8], abs=0.06)
    assert [d.y for d in dots] == pytest.approx([62.0, 62.0, 62.0], abs=0.06)  # exact costs
    assert [d.title.split(" · ")[0] for d in dots] == [
        "acme/app#1 Close 1",
        "acme/app#2 Close 2",
        "acme/app#3 Close 3",
    ]
    assert "2 of 3 dots were moved sideways" in block
