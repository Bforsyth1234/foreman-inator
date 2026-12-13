"""#169: what a flat-fee plan call really cost (``PlanQuota.prices``): its credits' share
of its subscription's monthly fee over every credit the plan used that calendar month
(the amortised cost), read against the plan's allowance rate (the fee over the month's
credit allowance). A metered call costs what it cost; a plan call without recorded
credits keeps its list price. The summary comment shows these figures (#172)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from foreman_inator.config import Config, SpendCaps, default_models
from foreman_inator.db.rows import SpendEntry
from foreman_inator.db.store import Store
from foreman_inator.plan_quota import CallPrices, Cost, PlanMonth, PlanQuota
from foreman_inator.proxy.pricing import PLAN_LIMITS, amortised_usd, plan_allowance
from foreman_inator.proxy.server import CallContext
from foreman_inator.spend import Spend

NOV = datetime(2026, 11, 1, tzinfo=UTC)
DEC = datetime(2026, 12, 1, tzinfo=UTC)
JAN = datetime(2027, 1, 1, tzinfo=UTC)
OCT = datetime(2026, 10, 1, tzinfo=UTC)


def at(day: int, hour: int = 12) -> datetime:
    """A moment on ``day`` of November 2026, UTC."""
    return NOV + timedelta(days=day - 1, hours=hour)


_GLM = Config().model("glm")
#: glm and glm-small share one z.ai key (``key_ref("glm")``): one Lite subscription, $30.
LITE = replace(_GLM, plan_usd_month=30.0, plan_tier="lite")
LITE_SMALL = replace(_GLM, name="glm-small", model="glm-4.7", plan_usd_month=30.0, plan_tier="lite")
#: Another key is another subscription, $50.
WORK = replace(
    _GLM,
    name="glm-work",
    api_key_ref="keychain:foreman-inator/glm-work",
    plan_usd_month=50.0,
    plan_tier="lite",
)
OPUS = Config().model("claude-opus")
PLAIN = tuple(m for m in default_models() if m.name != "glm")  # the metered rest
MODELS = (LITE, LITE_SMALL, WORK, *PLAIN)
SINGAPORE = timezone(timedelta(hours=8))


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


@pytest.fixture
def clock() -> Clock:
    return Clock(DEC + timedelta(days=2))  # after the month: November is over


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> Store:
    s = Store(tmp_path / "fman.db", clock=clock)
    yield s
    s.close()


def ticket(s: Store, n: int) -> int:
    return s.create_ticket(
        repo="me/toy", issue_number=n, title=f"ticket {n}", request="r", base_branch="main"
    ).id


def call(
    s: Store,
    clock: Clock,
    when: datetime,
    cost: float,
    *,
    model: str = "glm",
    ticket_id: int | None = None,
    plan: bool = True,
    credits: float | None = 0.0,
    bucket: str = "live",
) -> SpendEntry:
    """One ledger row as ``Spend`` writes it, at ``when`` (the store's clock)."""
    clock.at = when
    return s.record_spend(
        bucket, cost, model=model, ticket_id=ticket_id, plan=plan, credits=credits
    )


def price(
    s: Store, entries: list[SpendEntry], *, now: datetime | None = None, tz=UTC
) -> CallPrices:
    return PlanQuota(s, MODELS, tz=tz).prices(entries, now=now or s.now())


def ctx(attempt_id: int) -> CallContext:
    return CallContext(kind="attempt", attempt_id=attempt_id)


# =========================================================================== the credit math


def test_amortised_cost_never_divides_by_zero():
    assert amortised_usd(30.0, 100.0, 1000.0) == pytest.approx(3.0)
    assert amortised_usd(30.0, 0.0, 1000.0) == 0.0  # a call that used no credits
    assert amortised_usd(30.0, 100.0, 0.0) == 0.0  # a month that used none


def test_the_allowance_is_the_weekly_limit_over_the_days_of_the_month(store, clock):
    assert plan_allowance(10_000, 28) == 40_000.0
    assert plan_allowance(10_000, 31) == pytest.approx(10_000 * 31 / 7)
    call(store, clock, datetime(2027, 2, 10, tzinfo=UTC), 0.50, credits=100.0)
    call(store, clock, datetime(2026, 12, 10, tzinfo=UTC), 0.50, credits=100.0)
    clock.at = datetime(2027, 3, 1, tzinfo=UTC)
    december, february = price(store, store.spend_entries(since=DEC)).months
    assert december.allowance_credits == pytest.approx(10_000 * 31 / 7)  # 2026
    assert february.allowance_credits == 40_000.0  # 2027 is not a leap year


def test_the_allowance_rate_is_the_fee_over_the_monthly_allowance(store, clock):
    """Lite: 10,000 credits a week, in a 30-day month (November) 10,000 x 30 / 7."""
    only = call(store, clock, at(2), 0.50, credits=3_000.0)
    lite = replace(LITE, plan_usd_month=12.6)
    got = PlanQuota(store, (lite, *PLAIN), tz=UTC).prices(
        store.spend_entries(since=NOV, until=DEC), now=clock.at
    )
    (november,) = got.months
    assert november.allowance_credits == pytest.approx(PLAN_LIMITS["lite"][1] * 30 / 7)
    assert november.allowance_rate == pytest.approx(12.6 / (10_000 * 30 / 7))
    assert november.amortised_rate == pytest.approx(12.6 / 3_000)  # what was used
    assert november.amortised_rate > november.allowance_rate  # under the allowance
    assert got.calls[only.id].usd == pytest.approx(12.6)  # the month's only call: the fee
    # Without a tier there is no allowance to compare with.
    untiered = call(store, clock, datetime(2026, 9, 10, tzinfo=UTC), 0.50, credits=100.0)
    got = PlanQuota(store, (replace(LITE, plan_tier=None),), tz=UTC).prices(
        [untiered], now=clock.at
    )
    (september,) = got.months
    assert (september.allowance_credits, september.allowance_rate) == (None, None)
    assert got.calls[untiered.id].usd == pytest.approx(30.0)


# =========================================================================== the amortised cost


def test_two_tickets_amortise_the_fee_in_proportion_to_their_credits(store, clock):
    a, b = ticket(store, 1), ticket(store, 2)
    call(store, clock, at(2), 0.60, ticket_id=a, credits=100.0)
    call(store, clock, at(3), 0.30, ticket_id=a, credits=50.0)
    call(store, clock, at(5), 2.00, ticket_id=b, credits=450.0)
    call(store, clock, at(6), 1.50, ticket_id=b, credits=400.0)
    clock.at = DEC + timedelta(days=2)  # November is over
    got = price(store, store.spend_entries(since=NOV, until=DEC))
    (november,) = got.months
    assert (november.models, november.fee_usd, november.credits) == (
        ("glm", "glm-small"),
        30.0,
        1000.0,
    )
    assert (november.partial, november.unused) == (False, False)
    first, second = got.tickets[a], got.tickets[b]
    assert first.usd == pytest.approx(30.0 * 150 / 1000)  # 4.50
    assert second.usd == pytest.approx(30.0 * 850 / 1000)  # 25.50
    assert first.usd + second.usd == pytest.approx(30.0)  # the fee, once
    assert second.usd / first.usd == pytest.approx(850 / 150)
    assert (first.credits, first.calls, first.plan_calls) == (150.0, 2, 2)
    assert first.list_usd == pytest.approx(0.90)
    assert not first.partial


def test_two_models_on_one_subscription_share_one_fee(store, clock):
    t = ticket(store, 1)
    big = call(store, clock, at(2), 1.00, ticket_id=t, model="glm", credits=300.0)
    small = call(store, clock, at(3), 0.50, ticket_id=t, model="glm-small", credits=700.0)
    # Another key is another subscription: its own fee, and only its own credits.
    other = call(store, clock, at(4), 0.20, ticket_id=t, model="glm-work", credits=200.0)
    got = price(store, store.spend_entries(since=NOV, until=DEC))
    lite, work = got.months
    assert (lite.models, lite.fee_usd, lite.credits) == (("glm", "glm-small"), 30.0, 1000.0)
    assert (work.models, work.fee_usd, work.credits) == (("glm-work",), 50.0, 200.0)
    assert got.calls[big.id].usd == pytest.approx(30.0 * 300 / 1000)  # 9.00
    assert got.calls[small.id].usd == pytest.approx(30.0 * 700 / 1000)  # 21.00
    # One fee, not two: the two models' calls add up to it.
    assert got.calls[big.id].usd + got.calls[small.id].usd == pytest.approx(30.0)
    assert got.calls[other.id].usd == pytest.approx(50.0)  # the only user of its plan
    assert got.tickets[t].usd == pytest.approx(80.0)


def test_a_range_inside_a_month_costs_each_ticket_the_same(store, clock):
    early, inside, both = ticket(store, 1), ticket(store, 2), ticket(store, 3)
    call(store, clock, at(2), 0.10, ticket_id=early, credits=100.0)
    call(store, clock, at(12), 0.20, ticket_id=inside, credits=300.0)
    call(store, clock, at(5), 0.30, ticket_id=both, credits=600.0)
    call(store, clock, at(15), 0.40, ticket_id=both, credits=50.0)
    whole = price(store, store.spend_entries(since=NOV, until=DEC))
    mid = price(store, store.spend_entries(since=at(10), until=at(20)))
    assert set(mid.tickets) == {inside, both}  # only the rows in the range
    # The denominator is the month's 1,050 credits both times, not the range's 350.
    assert mid.tickets[inside].usd == whole.tickets[inside].usd == pytest.approx(30 * 300 / 1050)
    assert all(mid.calls[i].usd == whole.calls[i].usd for i in mid.calls)
    assert mid.tickets[both].usd == pytest.approx(30.0 * 50 / 1050)  # its one row in range
    assert whole.tickets[both].usd == pytest.approx(30.0 * 650 / 1050)


def test_the_current_month_is_partial_and_uses_the_credits_so_far(store, clock):
    t = ticket(store, 1)
    first = call(store, clock, at(2), 0.60, ticket_id=t, credits=100.0)
    call(store, clock, datetime(2026, 10, 20, tzinfo=UTC), 0.40, ticket_id=t, credits=999.0)
    entries = store.spend_entries(since=OCT)
    clock.at = at(10)
    got = price(store, entries)
    october, november = got.months
    assert (october.partial, november.partial) == (False, True)
    assert got.tickets[t].partial
    assert got.calls[first.id].usd == pytest.approx(30.0)  # November's only credits so far
    later = call(store, clock, at(12), 2.00, credits=900.0)
    clock.at = at(20)
    got = price(store, entries + [later])
    assert got.calls[first.id].usd == pytest.approx(30.0 * 100 / 1000)  # its share shrank
    assert got.calls[later.id].usd == pytest.approx(27.0)


def test_the_calendar_month_is_the_configured_zone(store, clock):
    # 23:30 UTC on 30 November is 07:30 on 1 December in Singapore.
    late = call(store, clock, datetime(2026, 11, 30, 23, 30, tzinfo=UTC), 0.50, credits=100.0)
    call(store, clock, at(3), 0.50, credits=900.0)
    call(store, clock, DEC + timedelta(days=3), 0.50, credits=50.0)
    clock.at = JAN
    entries = store.spend_entries(since=NOV, until=JAN)
    utc = price(store, entries)
    assert utc.calls[late.id].usd == pytest.approx(30.0 * 100 / 1000)  # a November call
    sgt = price(store, entries, tz=SINGAPORE)
    assert sgt.calls[late.id].usd == pytest.approx(30.0 * 100 / 150)  # a December call
    (december,) = [m for m in sgt.months if m.start == datetime(2026, 11, 30, 16, tzinfo=UTC)]
    assert december.credits == 150.0  # 1 December in Singapore
    # ``Spend`` hands its plan quota its own calendar.
    spend = Spend(store, Config(models=MODELS), tz=SINGAPORE)
    assert spend.quota.tz is spend.tz


# =========================================================================== what is not guessed


def test_a_month_without_plan_credits_leaves_the_fee_unused(store, clock):
    legacy = call(store, clock, at(2), 0.85, credits=None)  # before migration 014
    empty = call(store, clock, at(3), 0.10, credits=0.0)  # a call with no tokens
    got = price(store, store.spend_entries(since=NOV, until=DEC))
    (november,) = got.months
    assert (november.credits, november.unused, november.amortised_rate) == (0.0, True, None)
    assert got.calls[legacy.id].usd == 0.85 and got.calls[legacy.id].unpriced  # not guessed
    assert got.calls[empty.id].usd == 0.0 and not got.calls[empty.id].unpriced
    assert november.allowance_rate == pytest.approx(30.0 / (10_000 * 30 / 7))  # still known


def test_nothing_to_price(store):
    got = price(store, [])
    assert (got.calls, got.months, got.tickets) == ({}, (), {})


def test_a_call_without_recorded_credits_keeps_its_list_price(store, clock):
    t = ticket(store, 1)
    a = call(store, clock, at(2), 0.60, ticket_id=t, credits=100.0)
    b = call(store, clock, at(3), 0.85, ticket_id=t, credits=None)
    c = call(store, clock, at(4), 0.30, ticket_id=t, credits=300.0)
    got = price(store, store.spend_entries(since=NOV, until=DEC))
    # b is not guessed at; a and c share the fee over the 400 credits that are known.
    assert (got.calls[a.id].usd, got.calls[a.id].unpriced) == (pytest.approx(7.5), False)
    assert (got.calls[b.id].usd, got.calls[b.id].unpriced) == (0.85, True)
    assert got.calls[c.id].usd == pytest.approx(22.5)
    cost = got.tickets[t]
    assert cost.usd == pytest.approx(30.0 + 0.85)
    assert cost.list_usd == pytest.approx(1.75)
    assert (cost.credits, cost.calls, cost.plan_calls, cost.unpriced) == (400.0, 3, 3, 1)


def test_a_metered_call_costs_what_it_cost(store, clock):
    t = ticket(store, 1)
    metered = call(
        store, clock, at(2), 0.63, ticket_id=t, model="claude-opus", plan=False, credits=None
    )
    # A plan model that left the config: its fee is unknown.
    gone = call(store, clock, at(3), 0.50, ticket_id=t, model="glm-old", credits=50.0)
    got = price(store, store.spend_entries(since=NOV, until=DEC))
    assert (got.calls[metered.id].usd, got.calls[metered.id].month) == (0.63, None)
    assert not got.calls[metered.id].unpriced
    assert (got.calls[gone.id].usd, got.calls[gone.id].unpriced) == (0.50, True)
    assert got.months == ()  # nothing was priced against a plan
    cost = got.tickets[t]
    assert (cost.usd, cost.plan_calls, cost.unpriced) == (pytest.approx(1.13), 1, 1)


def test_a_shadow_review_is_priced_but_is_not_its_ticket_s_cost(store, clock):
    t = ticket(store, 1)
    call(store, clock, at(2), 0.60, ticket_id=t, credits=100.0)
    shadow = call(store, clock, at(3), 0.30, ticket_id=t, credits=100.0, bucket="experiments")
    got = price(store, store.spend_entries(since=NOV, until=DEC))
    assert got.calls[shadow.id].usd == pytest.approx(15.0)  # it used the plan like any call
    assert got.tickets[t].usd == pytest.approx(15.0)  # but experiments spend is not the ticket's
    assert got.tickets[t].calls == 1


# =========================================================================== what a ticket cost


def test_a_ticket_with_plan_attempts_and_a_claude_escalation(store, clock):
    caps = SpendCaps(daily_usd=5.0, monthly_usd=50.0, experiments_monthly_usd=0.0)
    spend = Spend(store, Config(spend_caps=caps, models=MODELS), tz=UTC)
    t, other = ticket(store, 1), ticket(store, 2)
    glm = store.add_attempt(t, model="glm", tier=2, trigger="first")
    clock.at = at(2)
    spend.hook(LITE, 0.60, ctx(glm.id), phase="actual", credits=100.0)
    spend.hook(LITE, 0.30, ctx(glm.id), phase="actual", credits=50.0)
    store.finish_attempt(glm.id, "failed_checks")
    opus = store.add_attempt(t, model="claude-opus", tier=3, trigger="escalation")
    assert spend.hook(OPUS, 0.63, ctx(opus.id), phase="estimate")
    spend.hook(OPUS, 0.63, ctx(opus.id), phase="actual")
    # Claude's review of the GLM attempt.
    call(store, clock, at(4), 0.05, model="claude-opus", ticket_id=t, plan=False, credits=None)
    call(store, clock, at(5), 3.00, ticket_id=other, credits=850.0)  # most of the plan
    got = price(store, store.spend_entries(since=NOV, until=DEC))
    cost = got.tickets[t]
    assert cost.usd == pytest.approx(30.0 * 150 / 1000 + 0.63 + 0.05)  # plan part + Claude part
    assert (cost.plan_calls, cost.calls, cost.credits, cost.unpriced) == (2, 4, 150.0, 0)
    assert cost.list_usd == pytest.approx(1.58)
    assert got.tickets[other].usd == pytest.approx(30.0 * 850 / 1000)
    assert spend.summary().live_month_usd == pytest.approx(0.68)  # the caps still see metered


def test_costs_add_up_and_keep_each_month_once():
    november = PlanMonth("key", ("glm",), 30.0, NOV, DEC, 1000.0, False, 42_857.0)
    one = Cost(usd=3.0, list_usd=0.60, credits=100.0, calls=1, plan_calls=1, months=(november,))
    two = Cost(usd=0.63, list_usd=0.63, calls=1)
    both = one + two + Cost(usd=27.0, list_usd=2.00, credits=900.0, unpriced=1, months=(november,))
    assert (both.usd, both.list_usd) == pytest.approx((30.63, 3.23))
    assert both.credits == 1000.0
    assert (both.calls, both.plan_calls, both.unpriced, both.months) == (2, 1, 1, (november,))
    assert not two.partial and not (one + two).partial
