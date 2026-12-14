"""``router_model`` (#179): the ``[[models]]`` entry the rules router asks first to size an
issue (small / normal / large), before the local ``classifier_model``.

Every sizing call goes through a real ``ModelProxy`` on a loopback socket, with
``FakeModels`` behind it and the real spend caps (``Spend``) as the proxy's hook. The last
section runs a whole worker on ``fakes.worker_env``. No real model, network or Keychain is
touched.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from fakes.models import FakeModels
from fakes.worker_env import REPO, Env, passing
from foreman_inator import config as cfgmod
from foreman_inator import tracing
from foreman_inator.config import (
    Config,
    ConfigError,
    ModelEndpoint,
    default_models,
    local_tier2_models,
)
from foreman_inator.db.store import Store
from foreman_inator.proxy.server import CallContext, ModelProxy
from foreman_inator.proxy.zai_quota import ZAI_TZ, parse_quota_error
from foreman_inator.routing import rules
from foreman_inator.routing.rules import (
    FALLBACK_TIER,
    ROUTER_MODEL_MAX_TOKENS,
    Override,
    load_router_template,
    route,
)
from foreman_inator.spend import Spend

INKLING, GLM, OPUS, FABLE = default_models()
#: GLM on a flat-fee plan: its calls cost nothing extra, so the spend caps skip them.
PLAN_GLM = replace(GLM, plan_usd_month=18.0, plan_tier="lite")
QWEN = local_tier2_models()[1]  # tier 2, local
REPO_ = "me/toy"


class Ticket:
    id = 7
    title = "Add a cache to the client"
    request = "It re-fetches the config on every call."
    repo = REPO_


def with_glm(glm: ModelEndpoint, **kw) -> Config:
    """The default ladder with ``glm`` in place of GLM, plus the other config keys."""
    return Config(models=(INKLING, glm, OPUS, FABLE), **kw)


ON_PLAN = with_glm(PLAN_GLM, router_model="glm")  # a cloud plan model sizes the issue
METERED = with_glm(GLM, router_model="glm")  # the same model, pay per token
UNSET = with_glm(PLAN_GLM)  # the setting left out


# --------------------------------------------------------------------------- the setting


def test_the_setting_round_trips_and_is_off_by_default():
    assert Config().router_model is None and "router_model" not in cfgmod.to_dict(Config())
    cfgmod.save(ON_PLAN)
    assert cfgmod.load() == ON_PLAN
    assert cfgmod.from_dict(cfgmod.to_dict(ON_PLAN)) == ON_PLAN


def test_a_local_entry_is_allowed_too():
    cfg = Config(models=local_tier2_models(), router_model=QWEN.name)
    assert cfg.router_model == QWEN.name and rules._router_model(cfg) == QWEN


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("no-such-model", "router_model names unknown model 'no-such-model'"),
        ("inkling-2", "router_model names unknown model 'inkling-2'"),  # a prefix is not a name
        ("", "router_model must be a model name or left unset"),
        ("   ", "router_model must be a model name or left unset"),
        (3, "router_model must be a model name"),
    ],
)
def test_a_bad_value_is_a_config_error(value, message):
    with pytest.raises(ConfigError, match=message):
        with_glm(PLAN_GLM, router_model=value)


def test_an_unknown_name_is_refused_when_the_file_is_read(foreman_home: Path):
    path = foreman_home / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("router_model = 'no-such-model'\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="router_model names unknown model"):
        cfgmod.load(path)
    with pytest.raises(ConfigError, match="router_model"):
        cfgmod.from_dict({"router_model": 3})


def test_the_routing_keys_are_not_on_the_settings_page():
    """The issue asks for the settings page only if the other routing settings are there;
    they are not (the page holds spend caps, timeouts, repos and plans)."""
    from foreman_inator.metrics import settings_ui

    shown = {keys for _, _, keys in settings_ui.NUMBER_FIELDS}
    assert not shown & {"router_timeout_seconds", "knn_threshold", "explore_rate"}
    assert "router_model" not in settings_ui.form_values(ON_PLAN)


# --------------------------------------------------------------------------- the cloud check


def _broken_check(repo: str) -> bool:
    raise OSError("the database is locked")


@pytest.mark.parametrize(
    ("check", "why"),
    [
        (None, "no cloud check was given"),
        (lambda repo: False, f"{REPO_} is local-only"),
        (lambda repo: None, f"{REPO_} is local-only"),  # anything falsy fails closed
        (_broken_check, "the cloud check failed"),
    ],
)
def test_cloud_refusal_says_why_a_cloud_router_model_is_not_asked(check, why):
    assert rules._cloud_refusal(check, REPO_) == why


def test_cloud_refusal_is_none_when_the_repo_may_use_cloud_models():
    asked: list[str] = []

    def check(repo: str) -> bool:
        asked.append(repo)
        return 1  # anything truthy

    assert rules._cloud_refusal(check, REPO_) is None
    assert asked == [REPO_]  # asked about this repo, once


def test_cloud_refusal_is_what_the_router_uses_for_a_local_only_store(tmp_path: Path):
    """The worker passes ``store.repo_allows_cloud``; a cloud ``router_model`` is asked
    for a repo that may use cloud models and skipped for a local-only one."""
    store = Store(tmp_path / "fman.db")
    try:
        store.set_cloud(REPO_, False)
        check = store.repo_allows_cloud
        assert rules._cloud_refusal(check, REPO_) == f"{REPO_} is local-only"
        assert rules._cloud_refusal(check, "me/open") is None
    finally:
        store.close()


# --------------------------------------------------------------------------- the proxy


@pytest.fixture
def store(tmp_path: Path):
    s = Store(tmp_path / "fman.db")
    yield s
    s.close()


@pytest.fixture
def fake() -> FakeModels:
    return FakeModels()


@pytest.fixture
def spans():
    with tracing.capture_spans() as exporter:
        yield exporter


def chat_requests(fake: FakeModels):
    return [r for r in fake.requests if r.url.endswith("/chat/completions")]


class Rig:
    """A real proxy on a loopback socket in front of ``fake``, with the real spend caps
    (on ``store``) as its hook. ``refuse_route``: the caps refuse every cloud sizing call."""

    def __init__(self, config: Config, fake: FakeModels, store: Store, *, transport=None):
        self.config, self.fake, self.store = config, fake, store
        self.spend = Spend(store, config, tz="UTC")
        self.refuse_route = False
        self.seen: list[tuple[str, str, str | None, str | None]] = []  # the hook's calls
        key = "fake-" + secrets.token_hex(8)  # generated at test time (invariant 7d)
        self.proxy = ModelProxy(
            config.proxy_models(),
            transport=transport or fake.transport,
            key_resolver=lambda ep: key,
            spend_hook=self.hook,
        ).start()

    def hook(self, endpoint, cost_usd, context, *, phase, **extra):
        self.seen.append((endpoint.name, phase, context.label, context.prompt_version))
        if phase == "estimate" and self.refuse_route and endpoint.is_cloud:
            return False  # what ``Spend`` answers at a cap (HTTP 429 spend_cap_reached)
        return self.spend.hook(endpoint, cost_usd, context, phase=phase, **extra)

    def route(self, allowed: bool | None = True, **kw):
        """Route ``Ticket``; ``allowed`` is what the repo's cloud check answers (None: the
        worker passed no check at all)."""
        check = None if allowed is None else (lambda repo: allowed)
        return route(Ticket(), config=self.config, proxy=self.proxy, cloud_allowed=check, **kw)

    def close(self) -> None:
        self.proxy.stop()


@pytest.fixture
def rig(fake, store):
    r = Rig(ON_PLAN, fake, store)
    yield r
    r.close()


# ---------------------------------------------------------------- sized by the router model


def test_the_cloud_plan_model_sizes_the_issue_through_the_proxy_and_the_reason_names_it(rig):
    rig.fake.queue_reply("large")
    r = rig.route()
    assert (r.tier, r.label, r.source, r.classifier) == (3, "large", "classifier", "glm")
    assert r.reason == "rules: router-v1 classified the issue as large -> tier 3 (classifier glm)"
    ref = load_router_template()
    assert (r.prompt_name, r.prompt_hash, r.raw_label) == ("router-v1", ref.sha256, "large")
    # One call, to that model, sent by the proxy: its upstream id at its URL.
    (req,) = chat_requests(rig.fake)
    assert req.url == f"{GLM.base_url}/chat/completions"
    assert req.json["model"] == GLM.model
    assert req.json["max_tokens"] == ROUTER_MODEL_MAX_TOKENS  # room to think
    assert (req.json["temperature"], req.json["stream"]) == (0, False)
    assert "reasoning_effort" not in req.json  # an Ollama knob, not sent for this call
    system, user = req.json["messages"]
    assert "small, normal or large" in system["content"] and Ticket.title in user["content"]


def test_the_sizing_call_is_inside_the_spend_checks_and_on_the_ledger(rig):
    rig.fake.queue_reply("normal")
    r = rig.route()
    assert r.tier == 2
    # The proxy's hook was asked before anything was sent, then told the actual cost.
    assert rig.seen[0] == ("glm", "estimate", "route", r.prompt_version)
    assert [s[1] for s in rig.seen if s[0] == "glm"] == ["estimate", "actual"]
    # On the ledger as a plan call: credits, not spend counted toward the caps.
    (row,) = rig.store.query("SELECT model, plan, ticket_id, attempt_id FROM spend_ledger")
    assert (row["model"], row["plan"]) == ("glm", 1)
    assert row["ticket_id"] is None and row["attempt_id"] is None  # no attempt is behind it


def test_the_sizing_call_is_a_traced_llm_call_under_the_route_span(rig, spans):
    rig.fake.queue_reply("small")
    with tracing.ticket_span(7, title="t"):
        r = rig.route()
    assert (r.tier, r.classifier) == (1, "glm")
    done = {s.name: s for s in spans.get_finished_spans()}
    route_s, call = done["route"], done["llm.call"]
    assert len([s for s in done.values() if s.name == "llm.call"]) == 1
    assert call.parent.span_id == route_s.context.span_id
    assert call.attributes["llm.model_name"] == "glm"
    assert call.attributes["llm.prompt_version"] == r.prompt_version
    assert route_s.attributes["route.classifier"] == "glm"
    assert route_s.attributes["route.tier"] == 1


def test_a_local_router_model_is_asked_with_no_cloud_check(fake, store):
    """A local entry needs no cloud check (nothing leaves the Mac)."""
    config = Config(models=(INKLING, QWEN, PLAN_GLM, OPUS, FABLE), router_model=QWEN.name)
    r_ = Rig(config, fake, store)
    try:
        fake.queue_reply("small")
        r = r_.route(allowed=None)
    finally:
        r_.close()
    assert (r.tier, r.classifier) == (1, QWEN.name)
    (req,) = chat_requests(fake)
    assert req.url == f"{QWEN.base_url}/chat/completions" and req.json["model"] == QWEN.model
    assert "reasoning_effort" not in req.json  # it may think; the answer has room
    assert req.json["max_tokens"] == ROUTER_MODEL_MAX_TOKENS


# --------------------------------------------------------------------------- a local-only repo

NOT_ASKED = "; router model glm is a cloud model ({why}); not asked"


def _route_with_store_check(rig: Rig) -> rules.Route:
    """What the worker's route job does: the repo's cloud setting is the check."""
    return route(
        Ticket(), config=rig.config, proxy=rig.proxy, cloud_allowed=rig.store.repo_allows_cloud
    )


def test_a_local_only_repo_still_uses_the_local_classifier(fake, store):
    store.set_cloud(REPO_, False)  # `fman repo set-cloud me/toy off`
    rig = Rig(ON_PLAN, fake, store)
    try:
        fake.queue_reply("normal")
        r = _route_with_store_check(rig)
    finally:
        rig.close()
    assert (r.tier, r.label, r.source) == (2, "normal", "classifier")
    assert r.classifier == INKLING.name  # the reason names the model that sized the issue
    assert r.reason == (
        "rules: router-v1 classified the issue as normal -> tier 2 (classifier inkling-2-mini)"
        + NOT_ASKED.format(why=f"{REPO_} is local-only")
    )
    # The issue went to the local classifier only: nothing was sent to a cloud URL.
    assert [req.url for req in fake.requests] == [f"{INKLING.base_url}/chat/completions"]


def test_the_same_repo_with_cloud_on_is_asked(rig):
    """Control for the test above: only the repo's cloud setting differs."""
    rig.fake.queue_reply("normal")
    r = _route_with_store_check(rig)
    assert r.classifier == "glm" and "not asked" not in r.reason


@pytest.mark.parametrize(
    ("allowed", "why"),
    [(None, "no cloud check was given"), (_broken_check, "the cloud check failed")],
)
def test_without_a_working_cloud_check_the_cloud_router_model_is_not_asked(rig, allowed, why):
    """Fail closed: no check at all, or one that raises, sends nothing."""
    rig.fake.queue_reply("small")
    r = (
        rig.route(allowed=None)
        if allowed is None
        else route(Ticket(), config=ON_PLAN, proxy=rig.proxy, cloud_allowed=allowed)
    )
    assert (r.tier, r.classifier) == (1, INKLING.name)
    assert r.reason == (
        "rules: router-v1 classified the issue as small -> tier 1 (classifier inkling-2-mini)"
        + NOT_ASKED.format(why=why)
    )
    assert [req.url for req in rig.fake.requests] == [f"{INKLING.base_url}/chat/completions"]


def test_a_local_only_repo_with_no_local_classifier_falls_back_to_tier_2(fake, store):
    """Every tier cloud (a hand-built ladder, as ``test_routing_rules.py`` does): nothing
    can size the issue, so the start is the fallback tier and nothing was sent."""
    store.set_cloud(REPO_, False)
    cloud_only = (PLAN_GLM, OPUS, FABLE)
    rig = Rig(ON_PLAN, fake, store)
    try:
        r = route(
            Ticket(),
            config=cloud_only,
            proxy=rig.proxy,
            router=PLAN_GLM,
            cloud_allowed=store.repo_allows_cloud,
        )
    finally:
        rig.close()
    assert (r.tier, r.source) == (FALLBACK_TIER, "fallback")
    assert r.reason == (
        "router fallback: no local model configured to classify with"
        + NOT_ASKED.format(why=f"{REPO_} is local-only")
        + "; using tier 2"
    )
    assert fake.requests == []


# --------------------------------------------------------------------------- failures

LOCAL_SIZED = "rules: router-v1 classified the issue as small -> tier 1 (classifier inkling-2-mini)"


def _quota_hit():
    """z.ai's 429 for a plan over its 5-hour quota (code 1308), reset in two hours."""
    reset = (datetime.now(UTC) + timedelta(hours=2)).astimezone(ZAI_TZ)
    msg = f"Usage limit reached. Reset at {reset:%Y-%m-%d %H:%M:%S}"
    body = json.dumps({"error": {"code": "1308", "message": msg}}).encode()
    hit = parse_quota_error(429, body)
    assert hit is not None
    return hit


def _pause_plan(fake, spend):
    """z.ai refused a plan call for quota: the plan is paused."""
    spend.hook(PLAN_GLM, 0.0, CallContext(kind="none"), phase="quota", quota=_quota_hit())


FAILURES = [
    (lambda fake, spend: fake.fail_next(500), "HTTP 500", "http-error"),
    (lambda fake, spend: fake.raise_next(httpx.ConnectError("refused")), "HTTP 502", "unreachable"),
    (
        lambda fake, spend: fake.queue_reply("huge"),
        'unparseable classifier answer "huge"',
        "bad-word",
    ),
    (
        lambda fake, spend: fake.queue_reply("small, I think"),
        "unparseable classifier answer",
        "prose",
    ),
    (
        lambda fake, spend: fake.queue_reply("<think>still thinking"),
        "unparseable",
        "unfinished-think",
    ),
    (_pause_plan, "HTTP 429 spend_cap_reached", "plan-paused"),
]
#: The upstreams ``FakeModels`` sees for each case: a paused plan is refused by the proxy
#: before anything is sent, so only the classifier's call arrives.
SEEN = {
    **{f[2]: [GLM.base_url, INKLING.base_url] for f in FAILURES},
    "plan-paused": [INKLING.base_url],
}
CASES = [(f[0], f[1], SEEN[f[2]]) for f in FAILURES]
CASE_IDS = [f[2] for f in FAILURES]


@pytest.mark.parametrize(("break_router_model", "why", "sent"), CASES, ids=CASE_IDS)
def test_a_failing_router_model_falls_back_to_the_local_classifier(
    rig, break_router_model, why, sent
):
    break_router_model(rig.fake, rig.spend)
    rig.fake.queue_reply("small")
    r = rig.route()
    assert (r.tier, r.label, r.source, r.classifier) == (1, "small", "classifier", INKLING.name)
    assert r.reason.startswith(f"{LOCAL_SIZED}; router model glm failed ({why}")
    assert "not asked" not in r.reason  # it was asked; only then did the classifier size it
    bases = [req.url[: -len("/chat/completions")] for req in chat_requests(rig.fake)]
    assert bases == sent


CASES2 = [(c[0], c[1]) for c in CASES]


@pytest.mark.parametrize(("break_router_model", "why"), CASES2, ids=CASE_IDS)
def test_when_the_classifier_fails_too_the_start_is_tier_2(rig, break_router_model, why):
    break_router_model(rig.fake, rig.spend)
    rig.fake.queue_reply("no idea")  # the local classifier's answer is not a label either
    r = rig.route()
    assert (r.tier, r.source, r.label, r.classifier) == (2, "fallback", None, INKLING.name)
    assert r.raw_label == "no idea"  # kept for audits, as ever
    assert r.reason.startswith(
        f'router fallback: unparseable classifier answer "no idea"; router model glm failed ({why}'
    )
    assert r.reason.endswith("; using tier 2")


def _ticket(store: Store):
    return store.create_ticket(
        repo=REPO_, issue_number=7, title="t", request="r", base_branch="main"
    )


def _untouched(spend: Spend, store: Store, tid: int) -> None:
    """No pause (no spend refusal remembered for the ticket) and no flag."""
    assert spend.refusal_for_ticket(tid) is None
    assert store.get_ticket(tid).flag_reason is None


def test_a_spend_cap_refusal_falls_back_and_pauses_or_flags_no_ticket(fake, store):
    """A metered cloud ``router_model`` at the daily cap: the proxy refuses the sizing
    call before it is sent (HTTP 429 ``spend_cap_reached``)."""
    t = _ticket(store)
    rig = Rig(METERED, fake, store)
    try:
        rig.spend.record(6.0, "live", model="glm")  # over the $5 daily cap
        fake.queue_reply("small")
        r = _route_with_store_check(rig)
    finally:
        rig.close()
    assert (r.tier, r.classifier) == (1, INKLING.name)
    assert "router model glm failed (HTTP 429 spend_cap_reached" in r.reason
    assert [req.url for req in fake.requests] == [f"{INKLING.base_url}/chat/completions"]
    _untouched(rig.spend, store, t.id)


def test_a_paused_plan_pauses_no_ticket(fake, store):
    """The plan stays paused for its writer attempts; the ticket itself is not paused."""
    t = _ticket(store)
    rig = Rig(ON_PLAN, fake, store)
    try:
        _pause_plan(fake, rig.spend)
        fake.queue_reply("small")
        r = _route_with_store_check(rig)
        still_paused = rig.spend.plan_gate(PLAN_GLM, t.id) is not None
    finally:
        rig.close()
    assert (r.tier, r.classifier) == (1, INKLING.name)
    assert "router model glm failed (HTTP 429 spend_cap_reached" in r.reason
    assert still_paused and fake.requests[0].url.startswith(INKLING.base_url)
    _untouched(rig.spend, store, t.id)


def test_a_slow_router_model_times_out_and_the_classifier_sizes_the_issue(fake, store):
    async def slow(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("model") == GLM.model:
            await asyncio.sleep(3.0)  # the reply would come long after the 0.3 s timeout
        return await fake.handle(request)

    rig = Rig(ON_PLAN, fake, store, transport=httpx.MockTransport(slow))
    try:
        fake.queue_reply("small")
        t0 = time.monotonic()
        r = rig.route(timeout=0.3)  # the router's own timeout, as the worker passes it
        elapsed = time.monotonic() - t0
    finally:
        rig.close()
    assert (r.tier, r.classifier) == (1, INKLING.name)
    # The router's own timeout gave the sizing call up. Which of its two messages says
    # so is a race, both being set to ``timeout``: httpx's read timeout in the request
    # thread and the wall-clock deadline beside it. ``test_routing_rules`` allows both
    # for the classifier's call too.
    assert any(
        f"router model glm failed (timed out {how})" in r.reason
        for how in ("after 0.3s", "(ReadTimeout)")
    )
    assert elapsed < 2.5  # gave up at the timeout; margin for a loaded (parallel) run


# --------------------------------------------------------------------------- unset, precedence


def test_with_the_setting_unset_nothing_changes(fake, store):
    rig = Rig(UNSET, fake, store)
    try:
        assert UNSET.router_model is None and rules._router_model(UNSET) is None
        fake.queue_reply("small")
        r = _route_with_store_check(rig)  # a cloud check is given; it makes no call
    finally:
        rig.close()
    assert (r.tier, r.classifier) == (1, INKLING.name)
    assert r.reason == LOCAL_SIZED  # no note about any router model
    (req,) = chat_requests(fake)
    assert req.url == f"{INKLING.base_url}/chat/completions"  # the local classifier, alone
    assert (req.json["max_tokens"], req.json["reasoning_effort"]) == (rules.MAX_TOKENS, "none")


def test_a_tier_label_wins_and_no_model_is_asked(rig):
    """A ``tier:N`` label keeps precedence over the rules router, as before."""
    rig.fake.queue_reply("large")  # the router model would disagree
    r = rig.route(override=Override(3, "alice"))
    assert (r.tier, r.source) == (3, "override")
    assert r.reason == "override: tier:3 label by alice; router not asked"
    assert rig.fake.requests == []


def test_without_a_proxy_the_router_model_is_not_asked(fake):
    """The ``fman sweep`` preview calls the router on the classifier's loopback URL: a
    ``router_model`` is asked through the proxy only, so the preview never reaches it."""
    r = route(Ticket(), config=ON_PLAN, base_url="http://127.0.0.1:9/v1", timeout=1)
    assert (r.tier, r.source) == (FALLBACK_TIER, "fallback")
    assert r.reason == (
        "router fallback: proxy unreachable (ConnectError);"
        " router model glm not asked (no model proxy); using tier 2"
    )
    assert fake.requests == []


# --------------------------------------------------------------------------- the whole worker

GLM_URL = GLM.base_url
OLLAMA_URL = INKLING.base_url


def _env(tmp_path: Path, **kw) -> Env:
    """The usual scenario Env, with GLM (tier 3 there) on a flat-fee plan naming it as
    ``router_model``. The router model's calls are counted and answered by ``answer``."""
    models = tuple(
        replace(m, plan_usd_month=18.0, plan_tier="lite") if m.name == "glm" else m
        for m in local_tier2_models()
    )
    e = Env(tmp_path, models=models, router_model="glm", **kw)
    e.router_model_calls = 0
    inner = e.models.responder

    def responder(body):
        if body.get("max_tokens") == ROUTER_MODEL_MAX_TOKENS:  # only the router model's
            e.router_model_calls += 1
            return e.router_model_reply
        return inner(body)

    e.models.responder = responder
    e.router_model_reply = "normal"
    return e


def test_the_worker_sizes_the_issue_with_the_cloud_plan_model(tmp_path: Path):
    e = _env(tmp_path)
    try:
        n = e.label()
        e.once(passing())
        t = e.ticket(n)
        (sizing,) = [
            r
            for r in e.models.requests
            if r.url.endswith("/chat/completions")
            and r.json.get("max_tokens") == ROUTER_MODEL_MAX_TOKENS
        ]
        rows = e.store.query("SELECT model, plan, attempt_id FROM spend_ledger")
    finally:
        e.close()
    assert (t.routed_tier, t.column, t.flag_reason) == (2, "testing", None)
    assert t.route_reason.startswith(
        "rules: router-v1 classified the issue as normal -> tier 2 (classifier glm)"
    )
    assert e.router_model_calls == 1 and e.route_calls == 0  # the classifier was not asked
    assert sizing.url.startswith(GLM_URL) and sizing.json["model"] == GLM.model
    (plan_row,) = [r for r in rows if r["plan"] == 1 and r["attempt_id"] is None]
    assert plan_row["model"] == "glm"  # the sizing call went through the proxy's spend hook


def test_a_local_only_repo_is_sized_by_the_local_classifier(tmp_path: Path):
    """`fman repo set-cloud acme/widgets off`: the cloud ``router_model`` is skipped, so
    the issue never leaves the Mac."""
    e = _env(tmp_path)
    try:
        e.store.set_cloud(REPO, False)
        n = e.label()
        e.once(passing())
        t = e.ticket(n)
        urls = [r.url for r in e.models.requests]
    finally:
        e.close()
    assert (t.routed_tier, t.column, t.flag_reason) == (1, "testing", None)
    assert t.route_reason.startswith(
        f"rules: router-v1 classified the issue as small -> tier 1 (classifier inkling-2-mini);"
        f" router model glm is a cloud model ({REPO} is local-only); not asked"
    )
    assert e.router_model_calls == 0 and e.route_calls == 1
    assert all(url.startswith(OLLAMA_URL) for url in urls)  # clarify, route, writer, review


def _pause_glm_plan(e: Env) -> str:
    e.spend.hook(
        e.config.model("glm"), 0.0, CallContext(kind="none"), phase="quota", quota=_quota_hit()
    )
    return "HTTP 429 spend_cap_reached"


def _answer_gibberish(e: Env) -> str:
    e.router_model_reply = "Sure! The issue looks big to me."
    return "unparseable classifier answer"


@pytest.mark.parametrize(
    ("break_router_model", "why"),
    [(_pause_glm_plan, "HTTP 429 spend_cap_reached"), (_answer_gibberish, "unparseable")],
    ids=["plan-paused", "not-a-label"],
)
def test_a_failing_sizing_call_pauses_or_flags_no_ticket_and_the_ticket_is_worked(
    tmp_path: Path, break_router_model, why
):
    e = _env(tmp_path)
    try:
        why = break_router_model(e)
        n = e.label()
        e.once(passing())
        t = e.ticket(n)
        attempts = e.attempts(n)
        paused = e.spend.plan_gate(e.config.model("glm"), t.id) is not None
    finally:
        e.close()
    # The local classifier sized it, the attempt ran, and nothing paused or flagged it.
    assert (t.routed_tier, t.column, t.flag_reason) == (1, "testing", None)
    assert [a.model for a in attempts] == ["inkling-2-mini"]
    assert e.router_model_calls == (0 if why.startswith("HTTP") else 1)
    assert e.route_calls == 1
    assert t.route_reason.startswith(
        f"rules: router-v1 classified the issue as small -> tier 1 (classifier inkling-2-mini)"
        f"; router model glm failed ({why}"
    )
    assert e.spend.refusal_for_ticket(t.id) is None  # not a spend pause
    assert paused == why.startswith("HTTP")  # the plan pause itself is untouched
