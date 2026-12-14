"""The per-attempt budget's expected cost and per-model budgets.

The caps' worst-case estimate (prompt chars/3 at the full input rate plus the whole
``max_tokens`` at the output rate) priced a live Claude Opus 5.5 writer call at $0.83
when it cost about $0.06, so every Claude-tier attempt was refused at about half its
$1.50 budget (and every Fable 5.2 attempt on its second call). The per-attempt check now
uses an expected cost; the daily and monthly caps keep the worst case."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from fakes.models import FakeModels
from foreman_inator import config
from foreman_inator.config import Config, ConfigError, ModelEndpoint, SpendCaps
from foreman_inator.db.store import Store
from foreman_inator.proxy import ModelProxy
from foreman_inator.proxy.server import CallContext
from foreman_inator.spend import FLAG_ATTEMPT_BUDGET, Spend

OPUS = ModelEndpoint(
    "opus", 3, "cloud", "claude-opus-5-5", "https://api.anthropic.com/v1", "claude"
)
FABLE = ModelEndpoint(
    "fable", 3, "cloud", "claude-fable-5-2", "https://api.anthropic.com/v1", "claude"
)
CLOUD = ModelEndpoint("claude", 3, "cloud", "claude-x", "https://api.anthropic.com/v1", "claude")


@pytest.fixture
def store(tmp_path: Path):
    s = Store(tmp_path / "fman.db")
    yield s
    s.close()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def attempt(store: Store, model: str = "opus") -> int:
    n = store.query("SELECT COUNT(*) AS n FROM tickets")[0]["n"] + 1
    t = store.create_ticket(repo="me/toy", issue_number=n, title="t", request="r",
                            base_branch="main")  # fmt: skip
    return store.add_attempt(t.id, model=model, tier=3, trigger="first").id


def ctx(attempt_id: int, **kw) -> CallContext:
    return CallContext(kind="attempt", attempt_id=attempt_id, **kw)


async def writer_calls(
    store: Store,
    spend: Spend,
    ep: ModelEndpoint,
    *,
    prompt_chars: int,
    tokens: tuple[int, int],
    most: int = 60,
) -> tuple[int, int]:
    """Writer calls through the proxy, as OpenCode sends them (``max_tokens`` 32,000),
    until one is refused; the fake upstream bills ``tokens`` (in, out) per call. Returns
    (the attempt id, calls that went through)."""
    fake = FakeModels()
    proxy = ModelProxy(
        (ep,),
        store=store,
        spend_hook=spend.hook,
        transport=fake.transport,
        key_resolver=lambda _ep: "sk-fake-test",
    )
    aid = attempt(store, ep.name)
    body = {
        "model": ep.name,
        "max_tokens": 32_000,
        "messages": [{"role": "user", "content": "x" * prompt_chars}],
    }
    sent = 0
    transport = httpx.ASGITransport(app=proxy.app)
    async with httpx.AsyncClient(transport=transport, base_url=proxy.url) as c:
        for _ in range(most):
            fake.queue_reply("ok", tokens=tokens)
            r = await c.post(f"/a/{aid}/v1/chat/completions", json=body)
            if r.status_code != 200:
                assert r.status_code == 429
                break
            sent += 1
    assert len(fake.requests) == sent  # the refused call never left the machine
    return aid, sent


# --------------------------------------------------------------------------- the live cases


@pytest.mark.anyio
async def test_an_opus_attempt_runs_to_near_its_budget_not_half_of_it(store):
    # The live case: budget $1.50, max_tokens 32,000, a ~47,000-token prompt (estimated
    # at $0.83 a call), calls that really cost $0.06 (13,500 in + 300 out at $4/$20).
    spend = Spend(store, Config(), attempt_budget_usd=1.50)
    aid, sent = await writer_calls(store, spend, OPUS, prompt_chars=142_000, tokens=(13_500, 300))
    spent = store.get_attempt(aid).cost_usd
    assert sent == 24 and spent == pytest.approx(1.44)  # was 12 calls, $0.72
    stop = spend.budget_stop(aid)
    assert stop is not None and stop.cap == "attempt" and stop.cap_usd == 1.50
    # The flag names the expected figure the check used (prompt at the $0.20 cache-read
    # rate + 4,096 output tokens), not the $0.83 worst case.
    assert stop.estimate_usd == pytest.approx(47_400 * 0.20e-6 + 4_096 * 20e-6, rel=1e-3)
    assert stop.flag_reason == (
        f"{FLAG_ATTEMPT_BUDGET}: spent $1.44 of $1.50 (next call estimated at $0.09)"
    )


@pytest.mark.anyio
async def test_a_fable_attempt_is_not_refused_on_its_second_call(store):
    # The live case: a call estimated at $1.39 (32,000 output tokens at $40/MTok) after a
    # first call that cost $0.14 (15,000 in + 400 out at $8/$40).
    spend = Spend(store, Config(), attempt_budget_usd=1.50)
    aid, sent = await writer_calls(store, spend, FABLE, prompt_chars=41_000, tokens=(15_000, 400))
    assert sent >= 8  # was 1
    assert store.get_attempt(aid).cost_usd == pytest.approx(sent * 0.136)
    assert spend.budget_stop(aid).spent_usd > 1.50 - 0.17  # refused only near the budget


# --------------------------------------------------------------------------- the rule


def test_the_expected_cost_floors_at_the_dearest_settled_call(store):
    spend = Spend(store, Config(), attempt_budget_usd=0.70)
    aid = attempt(store)
    c = ctx(aid, expected_usd=0.05, expected_cold_usd=0.05)

    def call(actual: float) -> bool:
        if not spend.hook(OPUS, 0.9, c, phase="estimate"):
            return False
        store.add_attempt_usage(aid, cost_usd=actual)
        spend.hook(OPUS, actual, c, phase="actual")
        return True

    assert call(0.30)  # one dear call: from now on each call is expected to cost $0.30
    assert call(0.05) and call(0.05)  # $0.40 spent
    assert call(0.05)  # 0.40 + 0.30 <= 0.70
    assert not call(0.05)  # 0.45 + 0.30 > 0.70, though 0.45 + 0.05 would fit
    assert spend.budget_stop(aid).estimate_usd == pytest.approx(0.30)


def test_a_first_call_is_expected_at_the_plain_input_rate(store):
    # Nothing is in the prompt cache before an attempt's first call.
    spend = Spend(store, Config(), attempt_budget_usd=0.10)
    aid = attempt(store)
    c = ctx(aid, expected_usd=0.02, expected_cold_usd=0.15)
    assert not spend.hook(OPUS, 0.9, c, phase="estimate")
    assert spend.budget_stop(aid).estimate_usd == pytest.approx(0.15)


def test_the_expected_cost_is_never_above_the_worst_case(store):
    spend = Spend(store, Config(), attempt_budget_usd=1.0)
    aid = attempt(store)
    assert spend.hook(OPUS, 0.5, ctx(aid, expected_usd=2.0), phase="estimate")


def test_no_call_goes_once_the_attempt_has_spent_its_budget(store):
    # One call can cost more than expected, so an attempt can end above its budget by one
    # call; after that nothing more is sent, even a call expected to cost nothing.
    spend = Spend(store, Config(), attempt_budget_usd=1.0)
    aid = attempt(store)
    c = ctx(aid, expected_usd=0.0, expected_cold_usd=0.0)
    assert spend.hook(CLOUD, 2.0, c, phase="estimate")
    store.add_attempt_usage(aid, cost_usd=1.0)
    spend.hook(CLOUD, 1.0, c, phase="actual")  # exactly the budget
    # A call to another model: no dearest call on it, so its expected cost is $0 and
    # $1.00 + $0 fits; it is refused because nothing is left.
    assert not spend.hook(OPUS, 2.0, c, phase="estimate")
    stop = spend.budget_stop(aid)
    assert stop.flag_reason.startswith(f"{FLAG_ATTEMPT_BUDGET}: spent $1.00 of $1.00")


def test_the_daily_cap_still_reserves_the_worst_case(store):
    caps = SpendCaps(daily_usd=1.0, monthly_usd=50.0)
    spend = Spend(store, Config(spend_caps=caps), attempt_budget_usd=5.0)
    aid = attempt(store)
    c = ctx(aid, expected_usd=0.05, expected_cold_usd=0.05)
    assert not spend.hook(OPUS, 1.2, c, phase="estimate")  # expected 0.05 would fit
    assert spend.refusal_for_attempt(aid).cap == "daily"
    assert spend.budget_stop(aid) is None
    # And an allowed call reserves its worst case against the cap, not its expected cost.
    assert spend.hook(OPUS, 0.8, ctx(aid, token="a", expected_usd=0.05), phase="estimate")
    assert not spend.hook(OPUS, 0.3, ctx(aid, token="b", expected_usd=0.05), phase="estimate")
    assert spend.refusal_for_attempt(aid).cap == "daily"


# --------------------------------------------------------------------------- per-model budget


def test_a_model_with_its_own_budget_uses_it(store):
    roomy = ModelEndpoint(
        "roomy", 3, "cloud", "claude-x", "https://api.anthropic.com/v1", "claude",
        attempt_budget_usd=3.0,
    )  # fmt: skip
    spend = Spend(store, Config(), attempt_budget_usd=1.0)
    aid = attempt(store, "roomy")
    for _ in range(5):  # $2.50: past the global $1.00, inside its own $3.00
        assert spend.hook(roomy, 0.5, ctx(aid), phase="estimate")
        store.add_attempt_usage(aid, cost_usd=0.5)
        spend.hook(roomy, 0.5, ctx(aid), phase="actual")
    assert not spend.hook(roomy, 0.6, ctx(aid), phase="estimate")
    assert spend.budget_stop(aid).cap_usd == 3.0
    other = attempt(store, "claude")  # no budget of its own: the global one
    assert not spend.hook(CLOUD, 1.1, ctx(other), phase="estimate")
    assert spend.budget_stop(other).cap_usd == 1.0
    assert spend.attempt_budget_for(roomy) == 3.0 and spend.attempt_budget_for(CLOUD) == 1.0


def _models(**extra) -> dict:
    """The default config's models, with an Opus model (``extra`` keys on it) added."""
    data = config.to_dict(Config())
    data["models"].append(
        {"name": "opus", "tier": 3, "kind": "cloud", "model": "claude-opus-5-5",
         "base_url": "https://api.anthropic.com/v1", "family": "claude",
         "api_key_ref": "keychain:foreman-inator/anthropic", **extra}
    )  # fmt: skip
    return data


def test_a_model_budget_loads_and_round_trips():
    cfg = config.from_dict(_models(attempt_budget_usd=3))
    assert cfg.model("opus").attempt_budget_usd == 3.0
    assert config.from_dict(config.to_dict(cfg)).model("opus").attempt_budget_usd == 3.0
    plain = config.from_dict(_models())
    assert plain.model("opus").attempt_budget_usd is None  # the global one applies
    assert "attempt_budget_usd" not in config.to_dict(plain)["models"][-1]


@pytest.mark.parametrize(
    ("value", "match"),
    [(0, "must be > 0"), (-1.5, "must be > 0"), (float("nan"), "must be > 0"),
     ("2", "number of USD"), (True, "number of USD")],
)  # fmt: skip
def test_an_invalid_model_budget_is_a_config_error(value, match):
    with pytest.raises(ConfigError, match=match):
        config.from_dict(_models(attempt_budget_usd=value))


# --------------------------------------------------------------------------- calls in flight


def test_calls_in_flight_together_count_at_their_worst_case(store):
    # OpenCode's task subagents and title calls share the attempt and can be in flight at
    # once. Each new call is taken at its expected cost ($0.03), but the calls already in
    # flight at their worst case ($0.83): at $1.30 of $1.50 one goes, not five.
    spend = Spend(store, Config(), attempt_budget_usd=1.50)
    aid = attempt(store)
    store.add_attempt_usage(aid, cost_usd=1.30)
    allowed = [
        bool(
            spend.hook(
                OPUS, 0.83, ctx(aid, token=f"t{i}", expected_usd=0.03, expected_cold_usd=0.03),
                phase="estimate",
            )
        )
        for i in range(5)
    ]  # fmt: skip
    assert allowed == [True, False, False, False, False]
    assert spend.budget_stop(aid).reserved_usd == pytest.approx(0.83)


# --------------------------------------------------------------------------- shared model id


def _shared_id_config() -> Config:
    """Two entries with one model id: the proxy hands over the first for a request that
    names the id; only the second has its own budget."""
    first = ModelEndpoint("opus-a", 3, "cloud", "claude-opus-5-5",
                          "https://api.anthropic.com/v1", "claude",
                          "keychain:foreman-inator/anthropic")  # fmt: skip
    second = ModelEndpoint("opus-b", 3, "cloud", "claude-opus-5-5",
                           "https://api.anthropic.com/v1", "claude",
                           "keychain:foreman-inator/anthropic",
                           attempt_budget_usd=3.0)  # fmt: skip
    return Config(models=(*Config().models, first, second))


def test_an_attempt_gets_its_own_entrys_budget_when_entries_share_a_model_id(store):
    cfg = _shared_id_config()
    first = cfg.model("opus-a")
    spend = Spend(store, cfg, attempt_budget_usd=1.0)
    on_b, on_a = attempt(store, "opus-b"), attempt(store, "opus-a")
    # The proxy resolves "claude-opus-5-5" to opus-a for both attempts.
    assert spend.hook(first, 2.5, ctx(on_b), phase="estimate")  # opus-b's own $3.00
    assert not spend.hook(first, 1.5, ctx(on_a), phase="estimate")  # the global $1.00
    assert spend.budget_stop(on_a).cap_usd == 1.0
    assert (cfg.attempt_budget_for("opus-b"), cfg.attempt_budget_for("opus-a")) == (3.0, 1.5)
    assert cfg.attempt_budget_for("not-configured") == cfg.attempt_budget_usd


# --------------------------------------------------------------------------- displays


def _two_attempts(store: Store) -> tuple[int, int]:
    """One attempt on opus-b (own budget $3.00, $2.10 spent), one on opus-a ($0.40)."""
    t = store.create_ticket(repo="me/toy", issue_number=99, title="t", request="r",
                            base_branch="main")  # fmt: skip
    a = store.add_attempt(t.id, model="opus-a", tier=3, trigger="first").id
    store.add_attempt_usage(a, tokens_in=10, cost_usd=0.40)
    b = store.add_attempt(t.id, model="opus-b", tier=3, trigger="escalation").id
    store.add_attempt_usage(b, tokens_in=10, cost_usd=2.10)
    return t.id, b


def test_status_shows_each_attempt_against_its_models_budget(store):
    from foreman_inator.metrics import activity_ui
    from foreman_inator.worker_status import render_status

    cfg = _shared_id_config()
    _two_attempts(store)
    assert "$2.10 of $3.00" in render_status(store, config=cfg)
    html, _ = activity_ui._columns(store, cfg, 5)
    assert "$2.10 of $3.00" in html


def _effort_config(effort: str | None) -> Config:
    """The shared-id pair with ``opus-b`` reasoning at ``effort``."""
    second = ModelEndpoint("opus-b", 3, "cloud", "claude-opus-5-5",
                           "https://api.anthropic.com/v1", "claude",
                           "keychain:foreman-inator/anthropic",
                           attempt_budget_usd=3.0, reasoning_effort=effort)  # fmt: skip
    return Config(models=(*Config().models, _shared_id_config().model("opus-a"), second))


def test_status_names_a_models_reasoning_effort_when_it_has_one(store):
    """GH #207: ``tier N, reasoning effort <it>`` on a model with one; nothing without."""
    from foreman_inator.worker_status import render_status

    attempt(store, "opus-a")
    attempt(store, "opus-b")
    text = render_status(store, config=_effort_config("high"))
    assert "(first, opus-a, tier 3): running" in text
    assert "(first, opus-b, tier 3, reasoning effort high): running" in text
    assert "reasoning effort" not in render_status(store, config=_effort_config(None))


def test_the_pr_summary_names_the_limit_of_the_attempt_with_the_max(store):
    from foreman_inator.pr.summary import summary_line

    cfg = _shared_id_config()
    tid, _ = _two_attempts(store)
    line = summary_line(
        store.get_ticket(tid), store.list_attempts(tid), [], [],
        attempt_budget_usd=cfg.attempt_budget_for,
    )  # fmt: skip
    assert "max $2.10 per attempt of $3.00 limit" in line
    plain = summary_line(store.get_ticket(tid), store.list_attempts(tid), [], [],
                         attempt_budget_usd=1.5)  # fmt: skip
    assert "max $2.10 per attempt of $1.50 limit" in plain


def test_the_split_check_uses_the_models_own_budget():
    from foreman_inator.tickets.decompose import budget_refusal

    cfg = _shared_id_config()
    body = {"model": "claude-opus-5-5", "max_tokens": 32_000,
            "messages": [{"role": "user", "content": "split it"}]}  # fmt: skip
    # Worst case: 32,000 output tokens at $20/MTok = $0.64, over $0.50, under $3.00.
    assert budget_refusal(cfg.model("opus-a"), body, attempt_budget_usd=0.5) is not None
    assert budget_refusal(cfg.model("opus-b"), body, attempt_budget_usd=0.5) is None


# --------------------------------------------------------------------------- who gets it


@pytest.mark.anyio
async def test_only_writer_calls_get_the_expected_figure_anthropic_wire_too():
    from fakes.anthropic import FakeAnthropic

    seen: list[tuple[str | None, float | None, float | None]] = []

    def spy(ep, cost, c, *, phase, **extra):
        if phase == "estimate":
            seen.append((c.label, c.expected_usd, c.expected_cold_usd))
        return True

    opus = ModelEndpoint("opus", 3, "cloud", "claude-opus-5-5", "https://api.anthropic.com/v1",
                         "claude", "keychain:foreman-inator/anthropic",
                         wire="anthropic")  # fmt: skip
    fake = FakeAnthropic()
    proxy = ModelProxy((opus,), spend_hook=spy, transport=fake.transport,
                       key_resolver=lambda _ep: "sk-ant-fake-test")  # fmt: skip
    body = {"model": "claude-opus-5-5", "max_tokens": 32_000,
            "messages": [{"role": "user", "content": "x" * 30_000}]}  # fmt: skip
    transport = httpx.ASGITransport(app=proxy.app)
    async with httpx.AsyncClient(transport=transport, base_url=proxy.url) as c:
        fake.queue_reply()
        assert (await c.post("/a/7/v1/messages", json=body)).status_code == 200
        with proxy.context(attempt_id=7, review_id=3, label="review") as rc:
            fake.queue_reply()
            assert (await c.post(f"{rc.base_url}/messages", json=body)).status_code == 200
        with proxy.context(chat_session_id=1) as cc:
            fake.queue_reply()
            assert (await c.post(f"{cc.base_url}/messages", json=body)).status_code == 200
    writer, review, chat = seen
    tokens_in = (len(json.dumps(body, separators=(",", ":"))) + 2) // 3
    assert writer[1] == pytest.approx((tokens_in * 0.20 + 4_096 * 20) / 1e6, rel=0.05)
    assert writer[2] == pytest.approx((tokens_in * 4 + 4_096 * 20) / 1e6, rel=0.05)
    assert review[1:] == (None, None) and chat[1:] == (None, None)
