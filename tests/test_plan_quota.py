"""#85: GLM Coding Plan credits (estimated locally) and pauses at z.ai's 429 quota codes."""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from fakes.models import FakeModels
from fakes.worker_env import Env, passing
from foreman_inator.config import Config, ConfigError, ModelEndpoint, SpendCaps, default_models
from foreman_inator.config import from_dict as config_from_dict
from foreman_inator.config import to_dict as config_to_dict
from foreman_inator.db.store import Store
from foreman_inator.plan_quota import week_anchor, week_window
from foreman_inator.proxy import ModelProxy
from foreman_inator.proxy.pricing import is_peak, plan_credits
from foreman_inator.proxy.server import CallContext
from foreman_inator.proxy.zai_quota import ZAI_TZ, parse_quota_error, plausible_reset, reset_time
from foreman_inator.spend import FLAG_PLAN_QUOTA, Spend

# Tuesday 2026-11-24: 07:00 UTC is 15:00 in UTC+8 (peak); 12:00 UTC is 20:00 (off-peak).
PEAK = datetime(2026, 11, 24, 7, 0, tzinfo=UTC)
OFF_PEAK = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)


# =========================================================================== credit math


def test_uncached_call_at_peak_is_full_rate():
    # (10,000 x 6.9 + 1,000 x 24) / 10,000
    assert plan_credits("glm-5.3", 10_000, 1_000, at=PEAK) == pytest.approx(9.3)


def test_cached_input_uses_the_cached_multiplier():
    # (2,000 x 6.9 + 8,000 x 1.7 + 1,000 x 24) / 10,000
    got = plan_credits("glm-5.3", 10_000, 1_000, cache_read=8_000, at=PEAK)
    assert got == pytest.approx(5.14)


def test_off_peak_is_half_rate():
    assert plan_credits("glm-5.3", 10_000, 1_000, at=OFF_PEAK) == pytest.approx(4.65)
    saturday_afternoon = datetime(2026, 11, 28, 7, 0, tzinfo=UTC)  # 15:00 UTC+8, Saturday
    assert plan_credits("glm-5.3", 10_000, 1_000, at=saturday_afternoon) == pytest.approx(4.65)


def test_peak_hours_are_14_to_18_utc8_weekdays():
    assert is_peak(datetime(2026, 11, 24, 6, 0, tzinfo=UTC))  # 14:00
    assert not is_peak(datetime(2026, 11, 24, 5, 59, tzinfo=UTC))  # 13:59
    assert not is_peak(datetime(2026, 11, 24, 10, 0, tzinfo=UTC))  # 18:00
    assert not is_peak(datetime(2026, 11, 29, 7, 0, tzinfo=UTC))  # Sunday


def test_other_models_and_unknown_model():
    assert plan_credits("glm-5.4", 10_000, 1_000, at=PEAK) == pytest.approx(6.2)
    assert plan_credits("GLM-5.3-Flash", 10_000, 1_000, at=PEAK) == pytest.approx(1.55)
    assert plan_credits("glm-4.5", 10_000, 1_000, at=PEAK) is None


# =========================================================================== error parsing

NOW = datetime(2026, 11, 25, 6, 0, tzinfo=UTC)
#: #175: a ``plan_week_reset`` as z.ai's dashboard shows it (UTC+8), and the next reset
#: it names after ``NOW``: Saturday 2026-11-28 00:19 there, the Friday before in UTC.
SAT_0019_UTC8 = "Saturday 00:19 +08:00"
SAT_RESET = datetime(2026, 11, 27, 16, 19, tzinfo=UTC)


def quota_body(code: str | int, message: str) -> bytes:
    return json.dumps({"error": {"code": code, "message": message}}).encode()


def test_1308_reset_time_without_a_zone_is_utc8():
    msg = "Usage limit reached for 5 hour. Your limit will reset at 2026-11-25 18:30:00"
    hit = parse_quota_error(429, quota_body("1308", msg))
    assert (hit.code, hit.kind) == (1308, "five_hour")
    assert hit.resets_at == datetime(2026, 11, 25, 10, 30, tzinfo=UTC)


def test_1310_weekly_and_other_reset_formats():
    hit = parse_quota_error(
        429, quota_body(1310, "Weekly/Monthly Limit Exhausted. Your limit will reset at "
                        "2026-11-28T00:00:00Z")
    )  # fmt: skip
    assert (hit.kind, hit.resets_at) == ("weekly", datetime(2026, 11, 28, tzinfo=UTC))
    epoch_ms = int(datetime(2026, 11, 25, 9, 0, tzinfo=UTC).timestamp() * 1000)
    assert reset_time(f"resets at {epoch_ms}") == datetime(2026, 11, 25, 9, tzinfo=UTC)
    assert reset_time("Your limit will reset at soon") is None
    past = reset_time("reset at 2026-11-20 10:00:00")
    assert past is not None and plausible_reset(past, NOW) is None  # in the past
    far = datetime(2026, 12, 25, tzinfo=UTC)
    assert plausible_reset(far, NOW) is None  # more than 8 days ahead


def test_non_quota_errors_are_ignored():
    assert parse_quota_error(429, quota_body("1302", "rate limit")) is None
    assert parse_quota_error(400, quota_body("1308", "x")) is None
    assert parse_quota_error(429, b"not json") is None
    hit = parse_quota_error(429, quota_body("1309", "Your GLM Coding Plan has expired"))
    assert (hit.kind, hit.resets_at) == ("expired", None)


# =========================================================================== config


def with_glm(**kw) -> dict:
    data = config_to_dict(Config())
    data["models"] = [dict(m, **kw) if m["name"] == "glm" else m for m in data["models"]]
    return data


def test_plan_tier_config():
    cfg = config_from_dict(with_glm(plan_usd_month=18.0, plan_tier="lite"))
    assert cfg.model("glm").plan_tier == "lite"
    with pytest.raises(ConfigError, match="plan_tier must be one of"):
        config_from_dict(with_glm(plan_usd_month=18.0, plan_tier="ultra"))
    with pytest.raises(ConfigError, match="plan_tier needs plan_usd_month"):
        config_from_dict(with_glm(plan_tier="lite"))


def test_plan_week_reset_config():
    """#175: ``plan_week_reset`` is read, written back out as it was, and checked."""
    cfg = config_from_dict(
        with_glm(plan_usd_month=18.0, plan_tier="lite", plan_week_reset=SAT_0019_UTC8)
    )
    assert cfg.model("glm").plan_week_reset == SAT_0019_UTC8
    again = config_from_dict(config_to_dict(cfg))
    assert again.model("glm").plan_week_reset == SAT_0019_UTC8
    with pytest.raises(ConfigError, match="plan_week_reset must be a weekday, a time and a UTC"):
        config_from_dict(with_glm(plan_usd_month=18.0, plan_week_reset="Saturday 00:19"))
    with pytest.raises(ConfigError, match="plan_week_reset needs plan_usd_month"):
        config_from_dict(with_glm(plan_week_reset=SAT_0019_UTC8))


# =========================================================================== spend + store


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


PLAN = replace(Config().model("glm"), plan_usd_month=18.0, plan_tier="lite")
#: A second model on the same plan (the same ``api_key_ref``), a smaller GLM.
SMALL = replace(PLAN, name="glm-small", tier=1, model="glm-4.7")


def plan_config(*models: ModelEndpoint) -> Config:
    """The default config with ``PLAN`` in place of ``glm`` and each of ``models`` added:
    one that has a default's name replaces it, any other is one more model on its key."""
    extra = {m.name: m for m in (PLAN, *models)}
    kept = tuple(extra.pop(m.name, m) for m in default_models())
    return Config(spend_caps=SpendCaps(), models=kept + tuple(extra.values()))


@pytest.fixture
def clock() -> Clock:
    return Clock(NOW)


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> Store:
    s = Store(tmp_path / "fman.db", clock=clock)
    yield s
    s.close()


@pytest.fixture
def local_tz():
    """Set the Mac's time zone for a test from a POSIX ``TZ`` string (``"EST5"`` is
    UTC-5, ``"CST-8"`` UTC+8), and put the real one back afterwards."""
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    saved = os.environ.get("TZ")

    def set_tz(name: str) -> None:
        os.environ["TZ"] = name
        time.tzset()

    yield set_tz
    if saved is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = saved
    time.tzset()


def ctx(attempt_id: int | None = None) -> CallContext:
    kind = "attempt" if attempt_id is not None else "none"
    return CallContext(kind=kind, attempt_id=attempt_id)  # type: ignore[arg-type]


def ticket_attempt(store: Store) -> tuple[int, int]:
    t = store.create_ticket(
        repo="me/toy", issue_number=1, title="t", request="r", base_branch="main"
    )
    return t.id, store.add_attempt(t.id, model="glm", tier=2, trigger="first").id


def call(store: Store, clock: Clock, model: ModelEndpoint, at: datetime, credits: float):
    """A finished plan call on the ledger at ``at`` (the clock is left there)."""
    clock.at = at
    Spend(store, plan_config(model), tz="UTC").hook(
        model, 0.5, ctx(), phase="actual", credits=credits
    )


def test_status_line_shows_credits_against_the_plan_limits(store, clock, local_tz):
    local_tz("UTC")
    spend = Spend(store, plan_config(), tz="UTC")
    clock.at = NOW - timedelta(days=2)  # in the week, not in the 5h window
    spend.hook(PLAN, 0.5, ctx(), phase="actual", credits=100.0)
    clock.at = NOW - timedelta(hours=1)
    spend.hook(PLAN, 0.2, ctx(), phase="actual", credits=20.0)
    spend.hook(PLAN, 0.1, ctx(), phase="actual", credits=10.0)
    clock.at = NOW
    (c,) = spend.summary().credits
    assert (c.used_5h, c.limit_5h, c.used_week, c.limit_week) == (30.0, 2_000, 130.0, 10_000)
    line = spend.summary().status_line()
    # The window opened at the call an hour ago, and ends five hours after that.
    assert (
        "GLM credits (glm, lite, estimates): 30 of 2,000 in the 5h window (resets 10:00 local)"
        in line
    )
    assert (
        "130 of 10,000 in the last 7 days (rolling; set the reset time for the plan's own week)"
        in line
    )


# =================================================================== the plan's two windows (#175)


def test_week_anchor_reads_the_reset_time_off_the_dashboard():
    saturday = datetime(2024, 1, 5, 16, 19, tzinfo=UTC)  # the Saturday 00:19 of UTC+8
    assert week_anchor("Saturday 00:19 +08:00") == saturday
    assert week_anchor("Sat 00:19 +0800") == saturday
    assert week_anchor("saturday 0:19:00 +08:00") == saturday
    assert week_anchor("Saturday 00:19") is None  # no zone: not one moment
    assert week_anchor("Someday 00:19 +08:00") is None
    assert week_anchor("Saturday 25:00 +08:00") is None
    week = timedelta(days=7)
    # The anchor is every seventh day around it: the week holding ``now`` runs to the
    # first of them at or after ``now``.
    assert week_window(saturday, SAT_RESET - timedelta(minutes=1)) == (SAT_RESET - week, SAT_RESET)
    assert week_window(saturday, SAT_RESET) == (SAT_RESET, SAT_RESET + week)


def test_the_week_runs_from_the_plans_reset_to_the_next_one(store, clock, local_tz):
    local_tz("UTC")
    plan = replace(PLAN, plan_week_reset="Wednesday 13:00 +08:00")  # 05:00 UTC
    call(store, clock, plan, datetime(2026, 11, 24, 23, 0, tzinfo=UTC), 70.0)  # last week
    call(store, clock, plan, datetime(2026, 11, 25, 5, 30, tzinfo=UTC), 30.0)
    spend = Spend(store, plan_config(plan), tz="UTC")
    clock.at = NOW
    (c,) = spend.summary().credits
    # Only the call after Wednesday 05:00 UTC is in the week; it ends a week later.
    assert (c.used_week, c.resets_week) == (30.0, datetime(2026, 12, 2, 5, 0, tzinfo=UTC))
    assert "30 of 10,000 this week (resets Wed 05:00 local)" in spend.summary().status_line()
    # Without the setting the same calls are the last 7 days.
    (c,) = Spend(store, plan_config(), tz="UTC").summary().credits
    assert (c.used_week, c.resets_week) == (100.0, None)
    # At the reset a new, empty week begins.
    clock.at = datetime(2026, 12, 2, 5, 0, tzinfo=UTC)
    (c,) = spend.summary().credits
    assert (c.used_week, c.resets_week) == (0.0, datetime(2026, 12, 9, 5, 0, tzinfo=UTC))


def test_the_5h_window_opens_at_the_first_call_and_ends_five_hours_later(store, clock, local_tz):
    local_tz("UTC")
    spend = Spend(store, plan_config(), tz="UTC")
    call(store, clock, PLAN, datetime(2026, 11, 25, 2, 0, tzinfo=UTC), 10.0)
    call(store, clock, PLAN, datetime(2026, 11, 25, 6, 59, tzinfo=UTC), 5.0)  # inside it
    ends = datetime(2026, 11, 25, 7, 0, tzinfo=UTC)
    clock.at = ends - timedelta(minutes=1)
    (c,) = spend.summary().credits
    assert (c.used_5h, c.resets_5h) == (15.0, ends)
    # It ends five hours after it opened, not after the last call: nothing is counted
    # until a call opens the next one.
    clock.at = ends
    (c,) = spend.summary().credits
    assert (c.used_5h, c.resets_5h) == (0.0, None)
    line = spend.summary().status_line()
    assert "0 of 2,000 in the 5h window (none open: the plan's next call starts one)" in line
    call(store, clock, PLAN, datetime(2026, 11, 25, 9, 0, tzinfo=UTC), 20.0)
    clock.at = datetime(2026, 11, 25, 9, 30, tzinfo=UTC)
    (c,) = spend.summary().credits
    # A new window: the earlier calls' credits are not in it.
    assert (c.used_5h, c.resets_5h) == (20.0, datetime(2026, 11, 25, 14, 0, tzinfo=UTC))


def test_a_weekly_quota_error_reset_becomes_the_plans_week(store, clock, local_tz, caplog):
    """z.ai's reset time is the newer word: the week is counted from it, not from the
    setting it disagrees with (which is logged), also after a restart."""
    local_tz("UTC")
    caplog.set_level(logging.WARNING, logger="foreman_inator.plan_quota")
    plan = replace(PLAN, plan_week_reset=SAT_0019_UTC8)
    call(store, clock, plan, NOW - timedelta(hours=2), 30.0)
    spend = Spend(store, plan_config(plan), tz="UTC")
    clock.at = NOW
    # z.ai resets on Friday 18:00 in UTC+8: 6 hours and 19 minutes from the setting.
    hit = parse_quota_error(
        429,
        quota_body(
            "1310", "Weekly/Monthly Limit Exhausted. Your limit will reset at 2026-11-27 18:00:00"
        ),
    )
    spend.hook(plan, 0.0, ctx(), phase="quota", quota=hit)
    assert (
        "z.ai resets the week of glm at 2026-11-27 10:00 local, 6:19:00 from the configured"
        in caplog.text
    )
    call(store, clock, plan, datetime(2026, 11, 27, 12, 0, tzinfo=UTC), 7.0)  # after it
    clock.at = datetime(2026, 11, 27, 14, 0, tzinfo=UTC)
    (c,) = spend.summary().credits
    assert (c.used_week, c.resets_week) == (7.0, datetime(2026, 12, 4, 10, 0, tzinfo=UTC))
    # Kept in the store: after a restart the week still ends when z.ai said.
    (c,) = Spend(store, plan_config(plan), tz="UTC").summary().credits
    assert (c.used_week, c.resets_week) == (7.0, datetime(2026, 12, 4, 10, 0, tzinfo=UTC))


def test_a_weekly_quota_error_reset_that_agrees_with_the_setting_keeps_it(
    store, clock, local_tz, caplog
):
    local_tz("UTC")
    caplog.set_level(logging.WARNING, logger="foreman_inator.plan_quota")
    plan = replace(PLAN, plan_week_reset=SAT_0019_UTC8)
    call(store, clock, plan, NOW - timedelta(hours=2), 30.0)
    spend = Spend(store, plan_config(plan), tz="UTC")
    clock.at = NOW
    # Three minutes from the setting: the same reset, as a dashboard shows it.
    hit = parse_quota_error(
        429,
        quota_body(
            "1310", "Weekly/Monthly Limit Exhausted. Your limit will reset at 2026-11-28 00:22:00"
        ),
    )
    spend.hook(plan, 0.0, ctx(), phase="quota", quota=hit)
    assert "resets the week" not in caplog.text
    (c,) = spend.summary().credits
    assert (c.used_week, c.resets_week) == (30.0, SAT_RESET)


def test_a_5h_quota_error_reset_ends_the_open_window(store, clock, local_tz):
    local_tz("UTC")
    call(store, clock, PLAN, NOW - timedelta(hours=1), 30.0)  # opens one to 10:00
    spend = Spend(store, plan_config(), tz="UTC")
    clock.at = NOW
    hit = parse_quota_error(
        429,
        quota_body(
            "1308", "Usage limit reached for 5 hour. Your limit will reset at 2026-11-25 17:30:00"
        ),
    )
    spend.hook(PLAN, 0.0, ctx(), phase="quota", quota=hit)  # 09:30 UTC: 90 minutes sooner
    ends = datetime(2026, 11, 25, 9, 30, tzinfo=UTC)
    (c,) = spend.summary().credits
    assert (c.used_5h, c.resets_5h) == (30.0, ends)
    (c,) = Spend(store, plan_config(), tz="UTC").summary().credits  # after a restart
    assert (c.used_5h, c.resets_5h) == (30.0, ends)
    clock.at = ends
    (c,) = spend.summary().credits
    assert (c.used_5h, c.resets_5h) == (0.0, None)


def test_models_on_one_plan_share_the_windows_and_the_reset(store, clock, local_tz):
    local_tz("UTC")
    glm = replace(PLAN, plan_week_reset=SAT_0019_UTC8)
    small = replace(SMALL, plan_week_reset="Sat 00:19 +0800")  # the same moment, as written
    call(store, clock, glm, NOW - timedelta(hours=4), 10.0)
    call(store, clock, small, NOW - timedelta(hours=1), 6.0)  # inside glm's window
    (c,) = Spend(store, plan_config(glm, small), tz="UTC").summary().credits
    assert c.models == ("glm", "glm-small")
    assert (c.used_5h, c.resets_5h) == (16.0, NOW + timedelta(hours=1))
    assert (c.used_week, c.resets_week) == (16.0, SAT_RESET)
    # Two different resets on one plan are a config error.
    with pytest.raises(ConfigError, match="is not the weekly reset of model 'glm'"):
        plan_config(glm, replace(SMALL, plan_week_reset="Sunday 00:19 +08:00"))


def test_reset_times_are_shown_in_the_macs_time_zone(store, clock, local_tz):
    local_tz("EST5")  # the Mac is 13 hours behind z.ai's dashboard
    plan = replace(PLAN, plan_week_reset=SAT_0019_UTC8)
    call(store, clock, plan, NOW - timedelta(hours=1), 30.0)
    line = Spend(store, plan_config(plan), tz="UTC").summary().status_line()
    assert "30 of 2,000 in the 5h window (resets 05:00 local)" in line
    assert "30 of 10,000 this week (resets Fri 11:19 local)" in line


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_proxy_stores_credits_and_pauses_the_plan_at_1308(store, clock):
    spend = Spend(store, plan_config(), tz="UTC")
    fake = FakeModels()
    proxy = ModelProxy(
        (PLAN,), spend_hook=spend.hook, transport=fake.transport, key_resolver=lambda ep: "sk-x"
    )
    tid, aid = ticket_attempt(store)
    body = {"model": "glm", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 50}
    reset = (NOW + timedelta(hours=2)).astimezone(ZAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy.app), base_url=proxy.url
    ) as c:
        fake.queue_reply("ok", tokens=(10_000, 1_000))
        r = await c.post(f"/a/{aid}/v1/chat/completions", json=body)
        assert r.status_code == 200
        (credits,) = [row["credits"] for row in store.query("SELECT credits FROM spend_ledger")]
        assert credits > 0  # the call's estimated credits are on its plan row
        fake.fail_next(429, {"error": {"code": "1308", "message": f"reset at {reset}"}})
        r = await c.post(f"/a/{aid}/v1/chat/completions", json=body)
        assert r.status_code == 429 and r.json()["error"]["code"] == "1308"
        sent = len(fake.requests)
        r = await c.post(f"/a/{aid}/v1/chat/completions", json=body)
        assert r.status_code == 429 and r.json()["error"]["code"] == "spend_cap_reached"
        assert len(fake.requests) == sent  # paused: nothing sent
    refusal = spend.refusal_for_attempt(aid)
    assert (refusal.cap, refusal.quota_code, refusal.ticket_id) == ("plan_quota", 1308, tid)
    assert refusal.needs_approval  # the worker pauses the ticket (a spend_cap pause)
    assert refusal.resets_at == NOW + timedelta(hours=2)
    assert refusal.flag_reason.startswith(f"{FLAG_PLAN_QUOTA} glm: 5-hour limit reached")
    # The pause survives a restart (kept in the store), and lifts at the reset time.
    again = Spend(store, plan_config(), tz="UTC")
    assert again.plan_gate(PLAN, tid) is not None
    ticket = replace(store.get_ticket(tid), flag_reason=refusal.flag_reason)
    assert again.resume_reason(ticket) is None
    assert "(paused: z.ai code 1308" in again.summary().status_line()
    clock.at = NOW + timedelta(hours=2, minutes=1)
    assert again.resume_reason(ticket) == "cap_clear"
    assert again.plan_gate(PLAN, tid) is None


def test_expired_plan_waits_for_the_user(store, clock):
    spend = Spend(store, plan_config(), tz="UTC")
    tid, aid = ticket_attempt(store)
    hit = parse_quota_error(429, quota_body("1309", "plan expired"))
    spend.hook(PLAN, 0.0, ctx(aid), phase="quota", quota=hit)
    refusal = spend.refusal_for_attempt(aid)
    ticket = replace(store.get_ticket(tid), flag_reason=refusal.flag_reason)
    clock.at = NOW + timedelta(days=30)
    assert spend.resume_reason(ticket) is None  # no reset time: only the user lifts it
    assert "expired" in spend.approval_comment(ticket, refusal)
    spend.approve(tid)
    assert spend.resume_reason(ticket) == "approved"
    assert spend.plan_gate(PLAN, tid) is None
    assert store.open_spend_approval(tid) is None  # the approval was used to lift it


# =========================================================================== the worker


def plan_env(tmp_path: Path, code: str, reset_in: timedelta) -> tuple[Env, dict[str, int]]:
    """An Env whose tier 2 GLM is a Lite Coding Plan, and whose fake z.ai answers the
    first GLM writer call with a 429 quota error ``code``."""
    models = tuple(
        replace(m, plan_usd_month=18.0, plan_tier="lite") if m.name == "glm" else m
        for m in default_models()
    )
    e = Env(tmp_path, models=models)
    reset = (datetime.now(UTC) + reset_in).astimezone(ZAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    seen = {"glm": 0, "fail": 1}
    inner = e.models.transport.handler

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        if body.get("model") == "glm-5.4":
            seen["glm"] += 1
            if seen["fail"]:
                seen["fail"] -= 1
                msg = f"Usage limit reached. Your limit will reset at {reset}"
                return httpx.Response(429, content=quota_body(code, msg))
        return await inner(request)

    e.models.transport.handler = handler
    return e, seen


@pytest.mark.parametrize(
    ("code", "reset_in", "window"),
    [("1308", timedelta(hours=2), "5-hour"), ("1310", timedelta(days=3), "weekly")],
)
def test_quota_error_pauses_tier2_without_a_failed_attempt_or_escalation(
    tmp_path: Path, code: str, reset_in: timedelta, window: str
) -> None:
    e, seen = plan_env(tmp_path, code, reset_in)
    try:
        n = e.label("Fix it", "Change feature.", "tier:2")
        e.once(passing())
        t = e.ticket(n)
        (a1,) = e.attempts(n)
        assert (a1.model, a1.outcome) == ("glm", "superseded")
        assert t.flag_reason.startswith(f"{FLAG_PLAN_QUOTA} glm: {window} limit reached")
        assert e.worker.uncounted_attempts(t) == {a1.id}
        assert not e.worker.history(t).attempts  # not a failed attempt
        (note,) = [c for c in e.issue_comments(n) if "GLM Coding Plan" in c]
        assert f"{window} limit" in note and f"code {code}" in note
        # Still paused: no new attempt, nothing escalated to Claude, nothing sent to GLM.
        calls = seen["glm"]
        e.once(passing())
        assert len(e.attempts(n)) == 1 and seen["glm"] == calls
        assert "claude-opus" not in e.driver.endpoints
        # Another tier 2 ticket waits too, before any attempt starts.
        m = e.label("Other", "Change feature.", "tier:2")
        e.once(passing())
        assert not e.attempts(m) and e.ticket(m).flag_reason.startswith(FLAG_PLAN_QUOTA)
        assert seen["glm"] == calls
        # The reset passes: the ticket resumes on GLM by itself.
        e.spend._clock = lambda: datetime.now(UTC) + reset_in + timedelta(minutes=1)
        e.once(passing())
        a1, a2 = e.attempts(n)
        assert (a2.model, a2.trigger, a2.outcome) == ("glm", "first", None)
        assert e.ticket(n).flag_reason is None
        assert e.ticket(m).flag_reason is None
    finally:
        e.close()
