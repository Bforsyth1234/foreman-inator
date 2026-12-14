"""#205: one-off money paid for a flat-fee plan (`fman plan-purchase`), such as a $9 GLM
Coding Plan limit reset. It is kept in its own table (never a ledger row, so never in
the spend caps), a bought limit reset also lifts the plan's pause with ``--reset``, and
the month's cost of a plan is its fee plus that month's purchases wherever the fee is
shown or amortised (`fman status`, `fman metrics`, ``PlanQuota.prices``)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from foreman_inator.config import Config, ModelEndpoint, SpendCaps, default_models, plan_account
from foreman_inator.db.rows import Ticket
from foreman_inator.db.store import NotFoundError, Store
from foreman_inator.plan_quota import PlanQuota
from foreman_inator.proxy.pricing import PLAN_LIMITS, plan_allowance
from foreman_inator.proxy.server import CallContext
from foreman_inator.proxy.zai_quota import ZAI_TZ, parse_quota_error
from foreman_inator.spend import Spend, SpendError

NOW = datetime(2026, 11, 25, 6, 0, tzinfo=UTC)
OCT = datetime(2026, 10, 1, tzinfo=UTC)
NOV = datetime(2026, 11, 1, tzinfo=UTC)
DEC = datetime(2026, 12, 1, tzinfo=UTC)
SAT_RESET = datetime(2026, 11, 27, 16, 19, tzinfo=UTC)  # "Saturday 00:19 +08:00" after NOW

#: glm on a Lite subscription of $18 a month (paid per plan, not per token).
PLAN = replace(Config().model("glm"), plan_usd_month=18.0, plan_tier="lite")
ACCOUNT = plan_account(PLAN)
#: Another z.ai key is another subscription: its own account, its own cost.
WORK = replace(PLAN, name="glm-work", api_key_ref="keychain:foreman-inator/glm-work")
CASH = Config().model("claude-opus")  # pay per token, capped

GLM_ACCOUNT = "keychain:foreman-inator/glm"  # the account of the config.toml below


def plan_config(*models: ModelEndpoint) -> Config:
    """The default config with ``PLAN`` in place of ``glm`` and each of ``models`` added
    (as ``test_plan_quota.plan_config``)."""
    extra = {m.name: m for m in (PLAN, *models)}
    kept = tuple(extra.pop(m.name, m) for m in default_models())
    return Config(spend_caps=SpendCaps(), models=kept + tuple(extra.values()))


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


@pytest.fixture
def clock() -> Clock:
    return Clock(NOW)


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> Store:
    s = Store(tmp_path / "fman.db", clock=clock)
    yield s
    s.close()


def ctx(attempt_id: int | None = None) -> CallContext:
    kind = "attempt" if attempt_id is not None else "none"
    return CallContext(kind=kind, attempt_id=attempt_id)  # type: ignore[arg-type]


def quota_body(code: str | int, message: str) -> bytes:
    return json.dumps({"error": {"code": code, "message": message}}).encode()


def call(spend: Spend, clock: Clock, plan: ModelEndpoint, at: datetime, credits: float) -> None:
    """A finished plan call on the ledger at ``at`` (the clock is left there)."""
    clock.at = at
    spend.hook(plan, 0.5, ctx(), phase="actual", credits=credits)


def paused(
    spend: Spend, store: Store, clock: Clock, plan: ModelEndpoint = PLAN
) -> tuple[int, Ticket]:
    """A ticket whose plan call z.ai refused at NOW with code 1308 (the 5-hour limit,
    resetting at NOW + 2h) after a 100-credit call an hour before: the plan is paused
    and the ticket carries the flag the worker gives it. Its id and flagged ticket."""
    t = store.create_ticket(
        repo="me/toy", issue_number=1, title="t", request="r", base_branch="main"
    )
    aid = store.add_attempt(t.id, model="glm", tier=3, trigger="first").id
    call(spend, clock, plan, NOW - timedelta(hours=1), 100.0)
    clock.at = NOW
    reset = (NOW + timedelta(hours=2)).astimezone(ZAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    hit = parse_quota_error(
        429,
        quota_body("1308", f"Usage limit reached for 5 hour. Your limit will reset at {reset}"),
    )
    spend.hook(plan, 0.0, ctx(aid), phase="quota", quota=hit)
    refusal = spend.refusal_for_attempt(aid)
    assert refusal is not None
    return t.id, replace(store.get_ticket(t.id), flag_reason=refusal.flag_reason)


# =========================================================================== the store


def test_the_store_keeps_purchases_in_their_own_table(store: Store, clock: Clock) -> None:
    clock.at = NOW
    first = store.record_plan_purchase(ACCOUNT, 9.0, note="limit reset")
    clock.at = NOW + timedelta(days=1)
    second = store.record_plan_purchase(
        plan_account(WORK), 6.0, purchased_at=NOW - timedelta(days=40)
    )
    third = store.record_plan_purchase(ACCOUNT, 4.5)
    assert third.id == 3
    assert (first.id, first.account, first.usd, first.purchased_at, first.note) == (
        1,
        ACCOUNT,
        9.0,
        NOW,
        "limit reset",
    )
    assert (second.id, second.account, second.note) == (2, plan_account(WORK), None)
    assert [p.id for p in store.plan_purchases()] == [1, 2, 3]  # in the order recorded
    assert [p.id for p in store.plan_purchases(account=ACCOUNT)] == [1, 3]
    assert [p.id for p in store.plan_purchases(since=NOW)] == [1, 3]
    assert [p.id for p in store.plan_purchases(until=NOW)] == [2]
    assert [p.id for p in store.plan_purchases(account=ACCOUNT, until=NOW + timedelta(days=1))] == [
        1
    ]
    # Never a ledger row: the caps, which read the ledger, cannot see it.
    assert [r["n"] for r in store.query("SELECT COUNT(*) AS n FROM spend_ledger")] == [0]
    store.delete_plan_purchase(1)
    assert [p.id for p in store.plan_purchases()] == [2, 3]
    with pytest.raises(NotFoundError, match="no plan purchase 1"):
        store.delete_plan_purchase(1)


def test_the_amount_must_be_a_positive_finite_number(store: Store, clock: Clock) -> None:
    clock.at = NOW
    spend = Spend(store, plan_config(), tz="UTC")
    for amount, message in [
        (0, "positive number of USD"),
        (-9, "positive number of USD"),
        (float("nan"), "positive number of USD"),
        (float("inf"), "positive number of USD"),
        ("x", "not a USD amount"),  # type: ignore[list-item]
        (None, "not a USD amount"),  # type: ignore[list-item]
    ]:
        with pytest.raises(SpendError, match=message):
            spend.plan_purchase("glm", amount)
    assert store.plan_purchases() == []


def test_the_plan_must_be_configured_and_the_date_not_in_the_future(
    store: Store, clock: Clock
) -> None:
    clock.at = NOW
    spend = Spend(store, plan_config(), tz="UTC")
    for name in (CASH.name, plan_account(CASH), "nope"):
        with pytest.raises(SpendError, match="is not a model on a flat-fee plan"):
            spend.plan_purchase(name, 9.0)
    with pytest.raises(SpendError, match="in the future"):
        spend.plan_purchase("glm", 9.0, at=NOW + timedelta(minutes=1))
    assert store.plan_purchases() == []


def test_a_purchase_is_taken_by_model_or_by_account_and_dated(store: Store, clock: Clock) -> None:
    clock.at = NOW
    spend = Spend(store, plan_config(), tz="UTC")
    by_name = spend.plan_purchase("glm", 9.0, note="limit reset")
    by_account = spend.plan_purchase(ACCOUNT, 6.0)
    backdated = spend.plan_purchase("glm", 3.0, at=datetime(2026, 10, 21, 12, 0))  # naive: UTC
    assert (by_name.account, by_name.usd, by_name.note) == (ACCOUNT, 9.0, "limit reset")
    assert by_name.purchased_at == by_account.purchased_at == NOW  # now, by default
    assert backdated.purchased_at == datetime(2026, 10, 21, 12, 0, tzinfo=UTC)
    assert backdated.note is None
    assert spend.quota.paused(PLAN, NOW) is None  # recording one pauses nothing


# =========================================================================== --reset


def test_reset_lifts_the_pause_and_starts_the_windows_afresh(store: Store, clock: Clock) -> None:
    spend = Spend(store, plan_config(), tz="UTC")
    tid, flagged = paused(spend, store, clock)
    assert spend.summary().credits[0].paused is not None
    spend.plan_purchase("glm", 9.0, note="limit reset", reset=True)
    (c,) = spend.summary().credits
    # The 5-hour window open at the reset ended there and a new one runs from it; the
    # week too (no weekly reset is configured: it is the 7 days from the reset).
    assert (c.used_5h, c.resets_5h) == (0.0, NOW + timedelta(hours=5))
    assert (c.used_week, c.resets_week) == (0.0, NOW + timedelta(days=7))
    assert c.paused is None
    assert spend.plan_gate(PLAN, tid) is None
    assert spend.resume_reason(flagged) == "cap_clear"
    line = spend.summary().status_line()
    assert "(paused:" not in line
    assert "; plan top-ups this month: $9.00 (1);" in line
    # Kept in the store: the same after a restart, and the new window holds later calls.
    again = Spend(store, plan_config(), tz="UTC")
    (c,) = again.summary().credits
    assert (c.used_5h, c.resets_5h, c.used_week) == (0.0, NOW + timedelta(hours=5), 0.0)
    call(again, clock, PLAN, NOW + timedelta(hours=2, minutes=30), 30.0)
    (c,) = again.summary().credits
    assert (c.used_5h, c.resets_5h) == (30.0, NOW + timedelta(hours=5))
    assert (c.used_week, c.resets_week) == (30.0, NOW + timedelta(days=7))
    clock.at = NOW + timedelta(hours=5)
    (c,) = again.summary().credits
    assert (c.used_5h, c.resets_5h) == (0.0, None)  # the reset's window is over


def test_reset_starts_the_plan_week_there_and_keeps_its_weekly_reset(
    store: Store, clock: Clock
) -> None:
    plan = replace(PLAN, plan_week_reset="Saturday 00:19 +08:00")
    spend = Spend(store, plan_config(plan), tz="UTC")
    paused(spend, store, clock, plan)
    (c,) = spend.summary().credits
    assert (c.used_week, c.resets_week) == (100.0, SAT_RESET)
    spend.plan_purchase("glm", 9.0, reset=True)
    (c,) = spend.summary().credits
    # The week now counts from the reset, and still ends at the plan's weekly reset.
    assert (c.used_week, c.resets_week) == (0.0, SAT_RESET)
    clock.at = SAT_RESET + timedelta(hours=1)
    (c,) = spend.summary().credits
    assert (c.used_week, c.resets_week) == (0.0, SAT_RESET + timedelta(days=7))


def test_without_reset_the_pause_stands(store: Store, clock: Clock) -> None:
    spend = Spend(store, plan_config(), tz="UTC")
    tid, flagged = paused(spend, store, clock)
    spend.plan_purchase("glm", 9.0)
    (c,) = spend.summary().credits
    assert c.paused is not None
    assert (c.used_5h, c.resets_5h) == (100.0, NOW + timedelta(hours=2))
    assert spend.plan_gate(PLAN, tid) is not None
    assert spend.resume_reason(flagged) is None
    assert "(paused: z.ai code 1308" in spend.summary().status_line()
    # The money is still the plan's cost this month.
    (p,) = spend.summary().plans
    assert (p.fee_usd_month, p.purchases_usd, p.purchases, p.cost_usd) == (18.0, 9.0, 1, 27.0)


# =========================================================================== the caps


def test_a_purchase_never_touches_the_caps_or_a_cash_priced_model(
    store: Store, clock: Clock
) -> None:
    clock.at = NOW
    store.record_spend("live", 1.25, model=CASH.name)
    spend = Spend(store, plan_config(), tz="UTC")
    before = spend.summary()
    assert (before.live_today_usd, before.live_month_usd, before.live_blocked) == (
        1.25,
        1.25,
        False,
    )
    assert spend.blocked(estimate_usd=1.0) is None  # room for one more metered call
    spend.plan_purchase("glm", 1000.0, reset=True)
    after = spend.summary()
    for field in (
        "live_today_usd",
        "live_month_usd",
        "experiments_month_usd",
        "remaining_today_usd",
        "remaining_month_usd",
        "remaining_experiments_usd",
        "live_blocked",
        "experiments_blocked",
    ):
        assert getattr(after, field) == getattr(before, field), field
    assert spend.blocked(estimate_usd=1.0) is None
    assert after.plans[0].purchases_usd == 1000.0
    assert [r["n"] for r in store.query("SELECT COUNT(*) AS n FROM spend_ledger")] == [1]
    # A cap that is reached stays reached: the purchase buys metered calls no room.
    tight = Spend(store, replace(plan_config(), spend_caps=SpendCaps(daily_usd=1.0)), tz="UTC")
    assert tight.blocked() is not None
    tight.plan_purchase("glm", 1000.0, reset=True)
    assert tight.blocked() is not None
    assert tight.summary().live_blocked


# =========================================================================== the month's cost


def test_the_status_line_shows_the_months_top_ups_after_the_plan(
    store: Store, clock: Clock
) -> None:
    spend = Spend(store, plan_config(), tz="UTC")
    clock.at = NOW
    spend.hook(PLAN, 0.3, ctx(), phase="actual", credits=10.0)
    spend.hook(PLAN, 0.2, ctx(), phase="actual", credits=5.0)
    line = spend.summary().status_line()
    assert "; glm plan $18.00/month, not capped: 2 calls this month, $0.50 at list price;" in line
    assert "plan top-ups" not in line
    spend.plan_purchase("glm", 9.0, note="limit reset")
    spend.plan_purchase("glm", 4.5)
    line = spend.summary().status_line()
    assert "; glm plan $18.00/month, not capped: 2 calls this month, $0.50 at list price;" in line
    assert "; plan top-ups this month: $13.50 (2);" in line
    (p,) = spend.summary().plans
    assert (p.fee_usd_month, p.purchases_usd, p.purchases, p.cost_usd) == (18.0, 13.5, 2, 31.5)
    assert p.saved_usd == pytest.approx(0.5 - 31.5)


def test_each_plan_counts_its_own_purchases(store: Store, clock: Clock) -> None:
    clock.at = NOW
    spend = Spend(store, plan_config(WORK), tz="UTC")
    spend.plan_purchase("glm-work", 9.0)
    glm, work = spend.plan_uses(spend.month_window())
    assert (glm.models, glm.cost_usd, glm.purchases) == (("glm",), 18.0, 0)
    assert (work.models, work.cost_usd, work.purchases_usd, work.purchases) == (
        ("glm-work",),
        27.0,
        9.0,
        1,
    )


def test_only_the_months_own_purchases_are_its_cost(store: Store, clock: Clock) -> None:
    spend = Spend(store, plan_config(), tz="UTC")
    call(spend, clock, PLAN, datetime(2026, 10, 20, tzinfo=UTC), 100.0)
    call(spend, clock, PLAN, datetime(2026, 11, 20, tzinfo=UTC), 200.0)
    clock.at = NOW
    spend.plan_purchase("glm", 6.0, at=datetime(2026, 10, 21, tzinfo=UTC), note="limit reset")
    spend.plan_purchase("glm", 9.0, at=datetime(2026, 11, 21, tzinfo=UTC), note="limit reset")
    (p,) = spend.plan_uses((OCT, NOV))
    assert (p.purchases_usd, p.purchases, p.cost_usd) == (6.0, 1, 24.0)
    (p,) = spend.plan_uses((NOV, DEC))
    assert (p.purchases_usd, p.purchases, p.cost_usd) == (9.0, 1, 27.0)
    # The amortised price spreads each month's cost over that month's credits only.
    october_call, november_call = store.spend_entries(since=OCT)
    got = PlanQuota(store, (PLAN,), tz=UTC).prices([october_call, november_call], now=NOW)
    october, november = got.months
    assert (october.purchases_usd, october.cost_usd) == (6.0, 24.0)
    assert (november.purchases_usd, november.cost_usd) == (9.0, 27.0)
    assert october.amortised_rate == pytest.approx(24.0 / 100)  # USD per credit used
    assert november.amortised_rate == pytest.approx(27.0 / 200)
    allowance = plan_allowance(PLAN_LIMITS["lite"][1], 30)  # Lite: 10,000 a week over 30 days
    assert november.allowance_rate == pytest.approx(27.0 / allowance)
    assert got.calls[october_call.id].usd == pytest.approx(24.0)  # each month's only call
    assert got.calls[november_call.id].usd == pytest.approx(27.0)


# =========================================================================== the metrics page


def test_the_metrics_page_shows_the_plan_cost_and_its_top_ups(foreman_home: Path) -> None:
    from foreman_inator import paths
    from foreman_inator.metrics import web

    cfg = plan_config()
    db = paths.db_path()
    with Store(db):  # an empty database: nothing was ever bought or spent
        pass
    app = web.full_app(db, recordings_dir=paths.recordings_dir(), traces_dir=None, config=cfg)
    page = TestClient(app, base_url="http://127.0.0.1:8642").get("/").text
    assert "<td>glm plan, this month (not capped)</td><td>$18.00</td>" in page
    assert "Plan top-ups this month" not in page
    with Store(db) as s:
        Spend(s, cfg, tz="UTC").plan_purchase("glm", 9.0, note="limit reset")
    app = web.full_app(db, recordings_dir=paths.recordings_dir(), traces_dir=None, config=cfg)
    page = TestClient(app, base_url="http://127.0.0.1:8642").get("/").text
    assert "<td>glm plan, this month (not capped)</td><td>$27.00</td>" in page
    assert "$18.00/month + $9.00 of top-ups; 0 calls this month, $0.00 at list price" in page
    assert "<td>Plan top-ups this month</td><td>$9.00 (1)</td>" in page
    # The cap figures above it are the ledger's: the purchase is not in them.
    assert "<td>Live total (what the daily and monthly caps count)</td><td>$0.00</td>" in page


# =========================================================================== the CLI

CONFIG_TOML = """
reviewer_models = ["glm"]

[[models]]
name = "small"
tier = 1
kind = "local"
model = "qwen3.6:35b-a3b"
base_url = "http://127.0.0.1:11434/v1"
family = "qwen"

[[models]]
name = "normal"
tier = 2
kind = "local"
model = "qwen3.8:27b"
base_url = "http://localhost:11434/v1"
family = "qwen"

[[models]]
name = "glm"
tier = 3
kind = "cloud"
model = "glm-4.6"
base_url = "https://api.z.ai/api/coding/paas/v4"
family = "glm"
api_key_ref = "keychain:foreman-inator/glm"
plan_usd_month = 18
plan_tier = "lite"
"""


def write_config() -> Config:
    from foreman_inator import config as config_mod
    from foreman_inator import paths

    paths.config_path().write_text(CONFIG_TOML)
    return config_mod.load()


def run(*args: str):
    from foreman_inator.cli import app

    return CliRunner().invoke(app, ["plan-purchase", *args])


def test_cli_records_lists_and_removes_plan_purchases(foreman_home: Path) -> None:
    from foreman_inator import paths

    write_config()
    res = run("glm", "9", "--note", "limit reset")
    assert res.exit_code == 0, res.output
    assert f"Recorded plan purchase #1: $9.00 for {GLM_ACCOUNT} (limit reset)" in res.output
    assert "never toward the spend caps" in res.output
    assert "pause is lifted" not in res.output
    res = run("glm", "6", "--at", "2020-01-15")
    assert res.exit_code == 0, res.output
    assert f"Recorded plan purchase #2: $6.00 for {GLM_ACCOUNT}" in res.output
    res = run("--list")
    assert res.exit_code == 0, res.output
    first, second = res.output.strip().splitlines()
    assert first.startswith(f"#1  {GLM_ACCOUNT}  ") and first.endswith("  $9.00  limit reset")
    assert second == f"#2  {GLM_ACCOUNT}  2020-01-15 00:00 local  $6.00"
    assert run("--remove", "2").output == "Removed plan purchase #2.\n"
    res = run("--remove", "2")
    assert res.exit_code == 1 and "no plan purchase 2" in res.output
    assert [line[:4] for line in run("--list").output.splitlines()] == ["#1  "]
    with Store(paths.db_path(), read_only=True) as s:
        assert [p.id for p in s.plan_purchases()] == [1]


def test_cli_refuses_what_spend_refuses(foreman_home: Path) -> None:
    write_config()
    for args, message in [
        (["glm", "0"], "positive number of USD"),
        (["glm", "nan"], "positive number of USD"),
        (["glm", "inf"], "positive number of USD"),
        (["nope", "9"], "is not a model on a flat-fee plan"),
        (["small", "9"], "is not a model on a flat-fee plan"),  # local, not on a plan
        (["glm", "9", "--at", "2999-01-01"], "in the future"),
        (["glm", "9", "--at", "soon"], "is not a date"),
        (["--list", "glm", "9"], "take no model or amount"),
        (["--remove", "1", "glm", "9"], "take no model or amount"),
        ([], "Give a model and an amount"),
    ]:
        res = run(*args)
        assert res.exit_code == 1, (args, res.output)
        assert message in res.output, (args, res.output)
    assert run("--list").output == "No plan purchases recorded.\n"


def test_cli_reset_lifts_a_plan_pause(foreman_home: Path) -> None:
    from foreman_inator import paths

    cfg = write_config()
    glm = cfg.model("glm")
    with Store(paths.db_path()) as s:
        spend = Spend(s, cfg, tz="UTC")
        t = s.create_ticket(
            repo="me/toy", issue_number=1, title="t", request="r", base_branch="main"
        )
        aid = s.add_attempt(t.id, model="glm", tier=3, trigger="first").id
        # z.ai refused the plan's call now: the 5-hour limit, resetting in two hours.
        reset = (
            (datetime.now(UTC) + timedelta(hours=2))
            .astimezone(ZAI_TZ)
            .strftime("%Y-%m-%d %H:%M:%S")
        )
        hit = parse_quota_error(
            429,
            quota_body("1308", f"Usage limit reached for 5 hour. Your limit will reset at {reset}"),
        )
        spend.hook(glm, 0.0, ctx(aid), phase="quota", quota=hit)
        refusal = spend.refusal_for_attempt(aid)
        assert refusal is not None and spend.plan_gate(glm, t.id) is not None
        flagged = replace(s.get_ticket(t.id), flag_reason=refusal.flag_reason)
    res = run("glm", "9", "--reset")
    assert res.exit_code == 0, res.output
    assert "The plan's pause is lifted" in res.output
    with Store(paths.db_path()) as s:
        again = Spend(s, cfg, tz="UTC")
        assert again.plan_gate(glm, t.id) is None
        assert again.resume_reason(flagged) == "cap_clear"
        (c,) = again.summary().credits
        assert (c.paused, c.used_5h) == (None, 0.0)
