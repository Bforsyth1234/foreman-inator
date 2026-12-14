"""#170: the metrics page counts a call on a flat-fee plan at its share of the plan's
monthly fee (the amortised cost), with its list price shown beside it.

November 2026 on a $30 a month Lite plan. The plan's calls used 1,000 credits that month,
so a credit cost $0.03; the plan's allowance for a 30-day month is 42,857 credits (10,000
a week over the month), so a credit would have cost $0.0007 had the whole plan been used.

Five tickets, each created at 10:00 UTC in the middle of the month, so that November is
the same plan month in every time zone:

* ``PLAN_ONLY``: one GLM attempt of 160 credits (list price $0.85), accepted.
* ``ESCALATED``: a GLM attempt that failed its checks (240 credits, $0.90), then a Claude
  Opus attempt ($0.67) with a Claude review ($0.05); the Claude attempt is accepted.
* ``METERED``: a Claude Opus attempt ($0.67), accepted.
* ``LEGACY``: a GLM attempt whose calls have no credits recorded (before migration 014).
* ``OPEN``: a GLM attempt of 600 credits on a ticket that is still open.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from foreman_inator.config import Config, default_models
from foreman_inator.db.store import Store
from foreman_inator.metrics import queries as q
from foreman_inator.metrics import web
from foreman_inator.metrics.web import create_app
from foreman_inator.plan_quota import PlanMonth
from test_plan_cost_display import Clock, accept, plan_attempt, ticket, writer_call

#: The configured models, with GLM on a $30 Lite plan; the others are as configured.
LITE = replace(Config().model("glm"), plan_usd_month=30.0, plan_tier="lite")
PLAIN = tuple(m for m in default_models() if m.name != "glm")
MODELS = (LITE, *PLAIN)
#: The same, after GLM came off its plan: its plan calls can no longer be priced.
UNPLANNED = (replace(LITE, plan_usd_month=None, plan_tier=None), *PLAIN)

SINGAPORE = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
TODAY = NOW.date()
BASE = "http://127.0.0.1:8642"

#: The November day each ticket was created on.
PLAN_ONLY, ESCALATED, METERED, LEGACY, OPEN = 10, 12, 14, 16, 18

WHOLE_PLAN = "if the whole plan were used"
NOTES = (
    "This month's figures will fall as more of the plan is used.",
    "Credits are this app's own estimate, made from token counts.",
    "A month with no plan credits shows the fee as unused.",
)


# =========================================================================== the world


@dataclass(frozen=True)
class World:
    store: Store
    path: Path
    plan_only: int
    escalated: int
    metered: int
    legacy: int
    open_ticket: int


def at(day: int) -> datetime:
    return datetime(2026, 11, day, 10, 0, tzinfo=UTC)


def claude_call(s: Store, t, clock: Clock, cost: float, *, trigger: str):
    """A metered Claude Opus attempt (tier 3) whose checks passed."""
    a = s.add_attempt(t.id, model="claude-opus", tier=3, trigger=trigger)
    writer_call(s, a, cost, plan=False)
    clock.tick()
    s.finish_attempt(a.id, None, tests_passed=True)
    clock.tick()
    return s.get_attempt(a.id)


def claude_review(s: Store, att, clock: Clock, cost: float = 0.05) -> None:
    """A Claude Opus review of ``att``, as the proxy and ``Spend`` record it."""
    s.record_spend("live", cost, model="claude-opus", ticket_id=att.ticket_id, attempt_id=att.id)
    clock.tick()
    s.record_review(att.id, reviewer_model="claude-opus", verdict="approve", cost_usd=cost)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    clock = Clock()
    s = Store(tmp_path / "fman.db", clock=clock)

    clock.at = at(PLAN_ONLY)
    plan_ticket = ticket(s, 1)
    accept(s, plan_ticket, plan_attempt(s, plan_ticket, clock, credits=160.0))

    clock.at = at(ESCALATED)
    escalated_ticket = ticket(s, 2)
    first = s.add_attempt(escalated_ticket.id, model="glm", tier=2, trigger="first")
    writer_call(s, first, 0.60, plan=True, credits=140.0)
    writer_call(s, first, 0.30, plan=True, credits=100.0)
    clock.tick()
    s.finish_attempt(first.id, "failed_checks")
    clock.tick()
    escalated = claude_call(s, escalated_ticket, clock, 0.67, trigger="escalation")
    claude_review(s, escalated, clock)
    accept(s, escalated_ticket, escalated)

    clock.at = at(METERED)
    metered_ticket = ticket(s, 3)
    accept(s, metered_ticket, claude_call(s, metered_ticket, clock, 0.67, trigger="first"))

    clock.at = at(LEGACY)
    legacy_ticket = ticket(s, 4)
    accept(s, legacy_ticket, plan_attempt(s, legacy_ticket, clock, credits=None))

    clock.at = at(OPEN)
    open_ticket = ticket(s, 5)
    plan_attempt(s, open_ticket, clock, credits=600.0, end=False)

    clock.at = NOW
    yield World(
        s,
        tmp_path / "fman.db",
        plan_ticket.id,
        escalated_ticket.id,
        metered_ticket.id,
        legacy_ticket.id,
        open_ticket.id,
    )
    s.close()


# =========================================================================== expected values


def plan_cost(
    list_usd: float,
    usd: float,
    credits: float,
    calls: int,
    unpriced: int,
    unrecorded: int,
    whole_plan_usd: float | None,
) -> q.PlanCost:
    """A ``PlanCost`` whose dollars and credits compare approximately."""
    whole = None if whole_plan_usd is None else pytest.approx(whole_plan_usd)
    return q.PlanCost(
        pytest.approx(list_usd),
        pytest.approx(usd),
        pytest.approx(credits),
        calls,
        unpriced,
        unrecorded,
        whole,
    )


def plan_month(
    models: tuple[str, ...],
    month: date,
    fee_usd: float,
    credits: float,
    allowance_credits: float | None,
    partial: bool,
    unused: bool,
) -> q.PlanMonthCost:
    """A ``PlanMonthCost`` whose dollars and credits compare approximately."""
    allowance = None if allowance_credits is None else pytest.approx(allowance_credits)
    return q.PlanMonthCost(
        models,
        month,
        pytest.approx(fee_usd),
        pytest.approx(credits),
        allowance,
        partial,
        unused,
    )


#: November 2026 on the plan: 1,000 credits used, a 42,857 credit allowance.
NOVEMBER = plan_month(("glm",), date(2026, 11, 1), 30.0, 1_000.0, 42_857.14, False, False)


def on(day: int) -> q.MetricsFilter:
    """The one November day ``day``."""
    return q.MetricsFilter(since=date(2026, 11, day), until=date(2026, 11, day))


def report(world: World, filt: q.MetricsFilter | None = None, *, models: tuple = MODELS):
    return q.report(world.store, filt, models=models, tz=UTC)


# =========================================================================== the building blocks


def test_plan_cost_is_at_list_price_only_when_no_call_could_be_priced() -> None:
    assert not q.PlanCost(1.70, 9.60, 320.0, 4, 0, 0, 0.28).at_list_price
    # some calls could not be priced: the figure is still the amortised cost
    assert not q.PlanCost(2.55, 10.45, 320.0, 6, 2, 0, 0.28).at_list_price
    # no call has credits recorded
    assert q.PlanCost(0.85, 0.85, 0.0, 2, 2, 2, None).at_list_price
    # the calls' model is no longer on a plan
    assert q.PlanCost(0.85, 0.85, 160.0, 2, 2, 0, None).at_list_price
    assert not q.PlanCost(0.0, 0.0, 0.0, 0, 0, 0, None).at_list_price


def test_month_cost_is_read_on_the_plan_calendar_and_keeps_no_account() -> None:
    month = PlanMonth(
        "keychain:foreman-inator/glm",
        ("glm",),
        30.0,
        datetime(2026, 11, 30, 16, tzinfo=UTC),
        datetime(2026, 12, 31, 16, tzinfo=UTC),
        1_000.0,
        False,
        40_000.0,
    )
    utc = q._month_cost(month, UTC)
    assert utc == plan_month(("glm",), date(2026, 11, 1), 30.0, 1_000.0, 40_000.0, False, False)
    # 16:00 UTC on 30 November is 1 December eight hours east
    east = q._month_cost(month, SINGAPORE)
    assert east.month == date(2026, 12, 1)
    assert east.models == ("glm",)
    assert east.fee_usd == pytest.approx(30.0)
    assert east.credits == pytest.approx(1_000.0)
    assert east.allowance_credits == pytest.approx(40_000.0)
    assert not east.partial
    assert not east.unused
    sent = web.jsonable(utc)
    assert set(sent) == {
        "models",
        "month",
        "fee_usd",
        "credits",
        "allowance_credits",
        "partial",
        "unused",
    }
    assert sent["month"] == "2026-11-01"


def test_fmt_plan_secondary_gives_list_price_then_whole_plan_cost_per_ticket() -> None:
    four = q.PlanCost(1.70, 9.60, 320.0, 4, 0, 0, 0.28)
    assert web.fmt_plan_secondary(four) == f"list price $1.70 · $0.28 {WHOLE_PLAN}"
    assert web.fmt_plan_secondary(four, 2) == f"list price $0.85 · $0.14 {WHOLE_PLAN}"
    # the plan has no tier: there is no allowance rate to show
    assert web.fmt_plan_secondary(q.PlanCost(1.70, 9.60, 320.0, 4, 0, 0, None)) == (
        "list price $1.70"
    )


def test_fmt_plan_secondary_says_when_calls_are_at_list_price() -> None:
    mixed = q.PlanCost(2.55, 10.45, 320.0, 6, 2, 0, 0.28)
    assert web.fmt_plan_secondary(mixed) == (
        f"list price $2.55 · $0.28 {WHOLE_PLAN} · 2 of 6 plan calls at list price"
    )
    unrecorded = q.PlanCost(0.85, 0.85, 0.0, 2, 2, 2, None)
    assert web.fmt_plan_secondary(unrecorded) == "at list price (plan credits not recorded)"
    gone = q.PlanCost(0.85, 0.85, 160.0, 2, 2, 0, None)
    assert web.fmt_plan_secondary(gone) == "at list price (model no longer on a plan)"
    # nothing to divide by the number of tickets: the same per ticket
    assert web.fmt_plan_secondary(gone, 3) == "at list price (model no longer on a plan)"


def test_plan_month_label_and_note() -> None:
    month = q.PlanMonthCost(
        ("glm", "glm-small"), date(2026, 12, 1), 30.0, 1_000.0, 44_285.71, False, False
    )
    assert web._plan_month_label(month) == "Dec 2026 (glm, glm-small)"
    note = web._plan_month_note(month)
    assert note == "used: 1,000 credits of a 44,286 credit allowance"
    # the month is still running
    assert web._plan_month_note(replace(month, partial=True)) == (
        "used so far: 1,000 credits of a 44,286 credit allowance"
    )
    assert web._plan_month_note(replace(month, allowance_credits=None)) == "used: 1,000 credits"
    unused = replace(month, credits=0.0, unused=True)
    assert web._plan_month_note(unused) == "no plan credits recorded: the fee shows as unused"
    assert web._plan_month_note(replace(unused, partial=True)) == (
        "no plan credits recorded so far: the fee shows as unused"
    )


# =========================================================================== the figures


def test_cost_per_accepted_ticket_counts_a_plan_call_at_its_share_of_the_fee(
    world: World,
) -> None:
    rep = report(world, on(PLAN_ONLY))
    m = rep.overall.cost_per_accepted_ticket
    # as recorded: the plan calls at list price
    assert m.total == pytest.approx(0.85)
    assert m.count == 1
    assert m.value == pytest.approx(0.85)
    # 160 credits at $0.03 a credit; $0.0007 a credit had the whole plan been used
    assert m.plan == plan_cost(0.85, 4.80, 160.0, 2, 0, 0, 0.112)
    assert m.real_total == pytest.approx(4.80)
    assert m.real_value == pytest.approx(4.80)

    rows = {w.model: w.cost_per_accepted_ticket for w in rep.writers}
    assert list(rows) == ["claude-opus", "glm"]
    assert rows["claude-opus"].value is None
    assert rows["claude-opus"].plan is None
    assert rows["glm"] == m  # the ticket started on GLM

    [point] = rep.trend
    assert point.bucket == "2026-11-09"
    assert point.accepted == 1
    assert point.spend_usd == pytest.approx(0.85)
    assert point.cost_per_accepted == pytest.approx(0.85)
    assert point.plan == m.plan
    assert point.real_spend_usd == pytest.approx(4.80)
    assert point.real_cost_per_accepted == pytest.approx(4.80)

    sp = rep.spend
    assert sp.tickets_usd == 0.0  # plan calls are not metered spend
    assert sp.plan == m.plan
    # the month's credits are read whole, whatever the range shown
    assert sp.plan_months == (NOVEMBER,)


def test_a_ticket_that_escalated_to_a_metered_model_counts_each_call_as_it_cost(
    world: World,
) -> None:
    rep = report(world, on(ESCALATED))
    m = rep.overall.cost_per_accepted_ticket
    assert m.total == pytest.approx(1.62)
    assert m.count == 1
    assert m.plan == plan_cost(0.90, 7.20, 240.0, 2, 0, 0, 0.168)
    # $0.67 + $0.05 metered, and the plan calls' $0.90 list price replaced by $7.20
    assert m.real_total == pytest.approx(7.92)
    assert m.real_value == pytest.approx(7.92)
    assert rep.spend.tickets_usd == pytest.approx(0.72)
    assert rep.spend.plan == m.plan
    assert rep.spend.plan_months == (NOVEMBER,)


def test_without_the_configured_models_no_plan_call_is_priced(world: World) -> None:
    rep = report(world, on(PLAN_ONLY), models=())
    m = rep.overall.cost_per_accepted_ticket
    assert m.value == pytest.approx(0.85)
    assert m.plan is None
    assert m.real_total == m.total
    assert m.real_value == m.value
    assert rep.spend.plan is None
    assert rep.spend.plan_months == ()
    assert rep.trend[0].plan is None


def test_over_every_ticket_the_open_one_counts_only_in_the_spend_block(world: World) -> None:
    rep = report(world)
    m = rep.overall.cost_per_accepted_ticket
    assert m.total == pytest.approx(3.99)
    assert m.count == 4
    assert m.plan == plan_cost(2.60, 12.85, 400.0, 6, 2, 2, 0.28)
    assert m.real_total == pytest.approx(14.24)
    assert m.real_value == pytest.approx(3.56)

    first, second = rep.trend
    assert [p.bucket for p in rep.trend] == ["2026-11-09", "2026-11-16"]
    assert first.accepted == 3
    assert first.plan == plan_cost(1.75, 12.00, 400.0, 4, 0, 0, 0.28)
    assert first.real_spend_usd == pytest.approx(13.39)
    assert first.real_cost_per_accepted == pytest.approx(13.39 / 3)
    assert second.accepted == 1
    assert second.plan == plan_cost(0.85, 0.85, 0.0, 2, 2, 2, None)

    sp = rep.spend
    assert sp.tickets_usd == pytest.approx(1.39)
    # every plan call in the ledger, the open ticket's included: 1,000 credits, the fee
    assert sp.plan == plan_cost(3.45, 30.85, 1_000.0, 8, 2, 2, 0.70)
    assert sp.plan_months == (NOVEMBER,)


def test_the_plan_month_is_read_on_the_plan_calendar(tmp_path: Path) -> None:
    clock = Clock()
    with Store(tmp_path / "cal.db", clock=clock) as s:
        for when, credits in (
            (datetime(2026, 11, 15, 12, tzinfo=UTC), 300.0),
            (datetime(2026, 11, 30, 17, tzinfo=UTC), 100.0),
            (datetime(2026, 12, 2, 12, tzinfo=UTC), 100.0),
        ):
            clock.at = when
            s.record_spend("live", 1.00, model="glm", plan=True, credits=credits)
        clock.at = datetime(2026, 12, 10, 12, tzinfo=UTC)

        # on the UTC calendar the call of 30 November is November's 401st credit
        utc = q.spend_split(s, on(30), prices=q.plan_prices(s, MODELS, tz=UTC))
        assert utc.plan == plan_cost(1.00, 7.50, 100.0, 1, 0, 0, 0.07)
        assert utc.plan_months == (
            plan_month(("glm",), date(2026, 11, 1), 30.0, 400.0, 42_857.14, False, False),
        )

        # eight hours east it is 1 December: 200 credits so far in a month still running
        east = q.spend_split(s, on(30), prices=q.plan_prices(s, MODELS, tz=SINGAPORE))
        december_rate = 100 * 30 / (10_000 * 31 / 7)  # a 31-day month's allowance
        assert east.plan == plan_cost(1.00, 15.00, 100.0, 1, 0, 0, december_rate)
        assert east.plan_months == (
            plan_month(("glm",), date(2026, 12, 1), 30.0, 200.0, 44_285.71, True, False),
        )


# =========================================================================== the page


def client(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    *,
    now: datetime = NOW,
    today: date = TODAY,
    config: Config | None = None,
) -> TestClient:
    """The metrics app over ``path``, asked for the report at ``now`` on ``today``."""
    monkeypatch.setattr(web, "open_store", lambda p: Store(p, read_only=True, clock=lambda: now))
    monkeypatch.setattr(web, "local_today", lambda: today)
    return TestClient(create_app(path, config=config or Config(models=MODELS)), base_url=BASE)


def day_params(day: int | None) -> dict[str, str] | None:
    if day is None:
        return None
    return {"since": f"2026-11-{day:02d}", "until": f"2026-11-{day:02d}"}


def page(monkeypatch: pytest.MonkeyPatch, path: Path, day: int | None = None, **kw) -> str:
    return client(monkeypatch, path, **kw).get("/", params=day_params(day)).text


def section(body: str, start: str, end: str) -> str:
    return body.split(start, 1)[1].split(end, 1)[0]


def text(cell: str) -> str:
    """A table cell as plain text."""
    return html.unescape(re.sub(r"<[^>]+>", "", cell))


def headline(body: str) -> str:
    """The headline as plain text: the counts and the secondary figure are in
    ``<small>`` tags of their own."""
    found = re.search(r'<p class="headline">(.*?)</p>', body)
    assert found is not None
    return text(found.group(1))


def writer_costs(body: str) -> dict[str, str]:
    """The Writers table's cost column by row name."""
    table = section(body, "<h2>Writers</h2>", "<h2>AI reviewers</h2>")
    out: dict[str, str] = {}
    for row in table.split("<tr")[2:]:  # past the header row
        cells = re.findall(r"<td>(.*?)</td>", row)
        out[text(cells[0])] = text(cells[4])
    return out


def dots(body: str) -> list[str]:
    """The cost trend chart's points, as the text shown on hover."""
    chart = section(body, "<h3>Cost per accepted ticket</h3>", "</svg>")
    titles = re.findall(r'<circle class="[^"]*"[^>]*><title>(.*?)</title>', chart)
    return [html.unescape(t) for t in titles]


def spend_rows(body: str) -> list[tuple[str, str, str]]:
    """The spend block's rows: who, spend in range, note."""
    table = section(body, "<h2>Spend: tickets · chat · experiments</h2>", "</table>")
    return [
        (html.unescape(a), html.unescape(b), html.unescape(c))
        for a, b, c in re.findall(
            r"<tr><td>(.*?)</td><td>(.*?)</td><td class=.muted.>(.*?)</td>", table
        )
    ]


def plan_notes(body: str) -> list[str]:
    """What the page says under the headline about a plan call's cost; nothing if it
    shows no such figure."""
    found = re.search(r'<div class="note"><small>(.*?)</small><ul>(.*?)</ul></div>', body)
    if found is None:
        return []
    notes = re.findall(r"<li><small>(.*?)</small></li>", found.group(2))
    return [html.unescape(found.group(1)), *(html.unescape(n) for n in notes)]


def test_page_counts_a_plan_ticket_at_its_share_of_the_fee(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    body = page(monkeypatch, world.path, PLAN_ONLY)
    secondary = f"list price $0.85 · $0.11 {WHOLE_PLAN}"
    cost = f"$4.80 (1 accepted) ({secondary})"
    assert headline(body).startswith("Solved locally: ")
    assert headline(body).endswith(f"Cost per accepted ticket: {cost}")
    assert writer_costs(body) == {"All models": cost, "claude-opus": "no data", "glm": cost}
    assert dots(body) == [f"Nov 9, 2026 - Nov 15, 2026: $4.80 (1 accepted; {secondary})"]
    assert spend_rows(body)[-2:] == [
        ("Calls on a flat-fee plan", "$4.80", secondary),
        ("Plan fee, Nov 2026 (glm)", "$30.00", "used: 1,000 credits of a 42,857 credit allowance"),
    ]
    lead, *notes = plan_notes(body)
    assert notes == list(NOTES)
    assert "share of the plan's monthly fee" in lead
    assert "list price" in lead and WHOLE_PLAN in lead
    assert html.unescape(body).count(lead) == 1


def test_page_counts_an_escalated_ticket_s_metered_calls_at_what_they_cost(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    body = page(monkeypatch, world.path, ESCALATED)
    secondary = f"list price $0.90 · $0.17 {WHOLE_PLAN}"
    cost = f"$7.92 (1 accepted) ({secondary})"
    assert headline(body).endswith(f"Cost per accepted ticket: {cost}")
    assert writer_costs(body) == {"All models": cost, "claude-opus": "no data", "glm": cost}
    assert dots(body) == [f"Nov 9, 2026 - Nov 15, 2026: $7.92 (1 accepted; {secondary})"]
    rows = spend_rows(body)
    assert rows[0] == ("Tickets (live)", "$0.72", "")
    assert rows[-2:] == [
        ("Calls on a flat-fee plan", "$7.20", secondary),
        ("Plan fee, Nov 2026 (glm)", "$30.00", "used: 1,000 credits of a 42,857 credit allowance"),
    ]
    assert plan_notes(body)[1:] == list(NOTES)


def test_page_with_no_plan_call_behind_its_figures_is_as_before(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    body = page(monkeypatch, world.path, METERED)
    cost = "$0.67 (1 accepted)"
    assert headline(body).endswith(f"Cost per accepted ticket: {cost}")
    assert writer_costs(body) == {"All models": cost, "claude-opus": cost, "glm": "no data"}
    assert dots(body) == ["Nov 9, 2026 - Nov 15, 2026: $0.67 (1 accepted)"]
    assert [name for name, _, _ in spend_rows(body)] == [
        "Tickets (live)",
        "Chat (live)",
        "Experiments",
        "Live total (what the daily and monthly caps count)",
        "Chat sub-cap this month",
        "glm plan, this month (not capped)",  # #205: the configured plan's month
    ]
    assert plan_notes(body) == []


def test_page_marks_a_ticket_whose_plan_calls_have_no_credits_as_list_price(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    body = page(monkeypatch, world.path, LEGACY)
    why = "at list price (plan credits not recorded)"
    cost = f"$0.85 (1 accepted) ({why})"
    assert headline(body).endswith(f"Cost per accepted ticket: {cost}")
    assert writer_costs(body)["glm"] == cost
    assert dots(body) == [f"Nov 16, 2026 - Nov 22, 2026: $0.85 (1 accepted; {why})"]
    # the month's other calls used the plan: its fee is not unused
    assert spend_rows(body)[-2:] == [
        ("Calls on a flat-fee plan", "$0.85", why),
        ("Plan fee, Nov 2026 (glm)", "$30.00", "used: 1,000 credits of a 42,857 credit allowance"),
    ]
    assert plan_notes(body)[1:] == list(NOTES)


def test_page_over_every_ticket_shows_each_figure_per_accepted_ticket(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    body = page(monkeypatch, world.path)
    at_list = "at list price (plan credits not recorded)"
    every = f"list price $0.65 · $0.07 {WHOLE_PLAN} · 2 of 6 plan calls at list price"
    glm = f"list price $0.87 · $0.09 {WHOLE_PLAN} · 2 of 6 plan calls at list price"
    assert headline(body).endswith(f"Cost per accepted ticket: $3.56 (4 accepted) ({every})")
    assert writer_costs(body) == {
        "All models": f"$3.56 (4 accepted) ({every})",
        "claude-opus": "$0.67 (1 accepted)",  # metered: as recorded
        "glm": f"$4.52 (3 accepted) ({glm})",
    }
    assert dots(body) == [
        f"Nov 9, 2026 - Nov 15, 2026: $4.46 (3 accepted; list price $0.58 · $0.09 {WHOLE_PLAN})",
        f"Nov 16, 2026 - Nov 22, 2026: $0.85 (1 accepted; {at_list})",
    ]
    rows = spend_rows(body)
    assert rows[0] == ("Tickets (live)", "$1.39", "")
    assert rows[-2:] == [
        (
            "Calls on a flat-fee plan",
            "$30.85",
            f"list price $3.45 · $0.70 {WHOLE_PLAN} · 2 of 8 plan calls at list price",
        ),
        ("Plan fee, Nov 2026 (glm)", "$30.00", "used: 1,000 credits of a 42,857 credit allowance"),
    ]


def test_page_says_how_much_of_a_running_month_is_used_so_far(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    body = page(
        monkeypatch,
        world.path,
        PLAN_ONLY,
        now=datetime(2026, 11, 20, 12, tzinfo=UTC),
        today=date(2026, 11, 20),
    )
    assert spend_rows(body)[-1] == (
        "Plan fee, Nov 2026 (glm)",
        "$30.00",
        "used so far: 1,000 credits of a 42,857 credit allowance",
    )


def test_page_says_at_list_price_when_the_model_is_no_longer_on_a_plan(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    body = page(monkeypatch, world.path, PLAN_ONLY, config=Config(models=UNPLANNED))
    why = "at list price (model no longer on a plan)"
    assert headline(body).endswith(f"Cost per accepted ticket: $0.85 (1 accepted) ({why})")
    assert dots(body) == [f"Nov 9, 2026 - Nov 15, 2026: $0.85 (1 accepted; {why})"]
    # no plan month to show a fee for
    assert spend_rows(body)[-1] == ("Calls on a flat-fee plan", "$0.85", why)
    assert plan_notes(body)[1:] == list(NOTES)


def test_page_shows_the_fee_as_unused_for_a_month_with_no_plan_credits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = Clock()
    path = tmp_path / "legacy.db"
    with Store(path, clock=clock) as s:
        clock.at = at(5)
        t = ticket(s, 1)
        accept(s, t, plan_attempt(s, t, clock, credits=None))
        clock.at = NOW
    body = page(monkeypatch, path)
    assert spend_rows(body)[-2:] == [
        ("Calls on a flat-fee plan", "$0.85", "at list price (plan credits not recorded)"),
        ("Plan fee, Nov 2026 (glm)", "$30.00", "no plan credits recorded: the fee shows as unused"),
    ]


# =========================================================================== the API


def test_api_returns_the_new_figures_beside_the_old_ones(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    rep = client(monkeypatch, world.path).get("/api/metrics").json()["report"]

    cost = rep["overall"]["cost_per_accepted_ticket"]
    assert set(cost) == {"total", "count", "value", "plan", "real_total", "real_value"}
    assert cost["total"] == pytest.approx(3.99)
    assert cost["count"] == 4
    assert cost["value"] == pytest.approx(3.99 / 4)
    assert cost["real_total"] == pytest.approx(14.24)
    assert cost["real_value"] == pytest.approx(3.56)
    assert set(cost["plan"]) == {
        "list_usd",
        "usd",
        "credits",
        "calls",
        "unpriced",
        "unrecorded",
        "whole_plan_usd",
    }
    assert cost["plan"]["list_usd"] == pytest.approx(2.60)
    assert cost["plan"]["usd"] == pytest.approx(12.85)
    assert cost["plan"]["credits"] == pytest.approx(400.0)
    assert cost["plan"]["calls"] == 6
    assert cost["plan"]["unpriced"] == 2
    assert cost["plan"]["unrecorded"] == 2
    assert cost["plan"]["whole_plan_usd"] == pytest.approx(0.28)

    opus = next(w for w in rep["writers"] if w["model"] == "claude-opus")
    assert opus["cost_per_accepted_ticket"] == {
        "total": pytest.approx(0.67),
        "count": 1,
        "value": pytest.approx(0.67),
        "plan": None,
        "real_total": pytest.approx(0.67),
        "real_value": pytest.approx(0.67),
    }

    first, second = rep["trend"]
    assert [p["bucket"] for p in rep["trend"]] == ["2026-11-09", "2026-11-16"]
    assert set(first) == {
        "bucket",
        "accepted",
        "spend_usd",
        "local",
        "plan",
        "cost_per_accepted",
        "local_share",
        "real_spend_usd",
        "real_cost_per_accepted",
        "bucket_end",
        "partial",
    }
    assert first["accepted"] == 3
    assert first["spend_usd"] == pytest.approx(3.14)
    assert first["cost_per_accepted"] == pytest.approx(3.14 / 3)
    assert first["real_spend_usd"] == pytest.approx(13.39)
    assert first["real_cost_per_accepted"] == pytest.approx(13.39 / 3)
    assert second["plan"] is not None
    assert second["plan"]["unrecorded"] == 2

    spend = rep["spend"]
    assert set(spend) == {
        "tickets_usd",
        "chat_usd",
        "experiments_usd",
        "chat_sessions",
        "chat_turns",
        "chat_turns_by_status",
        "chat_fallback_turns",
        "chat_subcap",
        "plan",
        "plan_months",
        "plans",
        "live_usd",
        "total_usd",
    }
    assert spend["tickets_usd"] == pytest.approx(1.39)
    assert spend["live_usd"] == pytest.approx(1.39)
    assert spend["total_usd"] == pytest.approx(1.39)
    assert spend["plan"]["usd"] == pytest.approx(30.85)
    assert spend["plan"]["calls"] == 8
    assert spend["plan_months"] == [
        {
            "models": ["glm"],
            "month": "2026-11-01",
            "fee_usd": 30.0,
            "credits": 1000.0,
            "allowance_credits": pytest.approx(42_857.14),
            "partial": False,
            "unused": False,
        }
    ]


def test_api_keeps_the_keys_when_no_plan_call_is_behind_a_figure(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    rep = client(monkeypatch, world.path).get("/api/metrics", params=day_params(METERED)).json()
    rep = rep["report"]
    cost = rep["overall"]["cost_per_accepted_ticket"]
    assert cost["plan"] is None
    assert cost["real_value"] == cost["value"] == pytest.approx(0.67)
    assert rep["trend"][0]["plan"] is None
    assert rep["trend"][0]["real_cost_per_accepted"] == pytest.approx(0.67)
    assert rep["spend"]["plan"] is None
    assert rep["spend"]["plan_months"] == []
