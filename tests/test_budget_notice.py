"""The wrap-up notice (``proxy.budget_notice``): a writer call made once its attempt has
used 70% of its own budget carries a short notice after the conversation, on both wire
formats, with current numbers; nothing else changes and no other call gets it.

Real proxy, real ``Spend`` hook and store; fake upstreams (``fakes.models`` for
``chat/completions``, ``fakes.anthropic`` for the Messages route).
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path

import httpx
import pytest

from fakes.anthropic import FakeAnthropic
from fakes.models import FakeModels
from foreman_inator import config as config_mod
from foreman_inator import tracing
from foreman_inator.config import Config, ModelEndpoint, key_ref
from foreman_inator.db.store import Store
from foreman_inator.proxy import ModelProxy
from foreman_inator.proxy.budget_notice import COMPACTION_PROMPTS, NOTICE, is_compaction_request
from foreman_inator.spend import Spend

pytestmark = pytest.mark.anyio

ANTHROPIC = "https://api.anthropic.com/v1"
OPUS = ModelEndpoint(  # the Messages route, metered
    "opus", 3, "cloud", "claude-opus-5-5", ANTHROPIC, "claude", key_ref("anthropic"),
    wire="anthropic",
)  # fmt: skip
CLAUDE = ModelEndpoint(  # chat/completions, metered
    "claude", 3, "cloud", "claude-sonnet-5-5", ANTHROPIC, "claude", key_ref("anthropic")
)
GLM = ModelEndpoint(  # chat/completions, a flat-fee plan: never metered
    "glm", 3, "cloud", "glm-5.3", "https://api.z.ai/api/coding/paas/v4", "glm", key_ref("glm"),
    plan_usd_month=10.0,
)  # fmt: skip
QWEN = ModelEndpoint("qwen", 1, "local", "qwen3.6:35b-a3b", "http://127.0.0.1:11434/v1", "qwen")
MODELS = (OPUS, CLAUDE, GLM, QWEN)
MARK = "[Notice from the foreman-inator worker"
TOKENS = {"attempt_max_input_tokens_cloud": 2_000_000}
TOKENS_AND_USD = {**TOKENS, "attempt_budget_usd": 100.0}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def fake_keychain(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = {
        ("foreman-inator", "anthropic"): "sk-ant-fake-" + secrets.token_hex(16),
        ("foreman-inator", "glm"): "glm-fake-" + secrets.token_hex(16),
    }
    monkeypatch.setattr(config_mod.keyring, "get_password", lambda s, n: keys.get((s, n)))


@pytest.fixture
def store(tmp_path: Path):
    s = Store(tmp_path / "fman.db")
    yield s
    s.close()


@pytest.fixture
def spans():
    with tracing.capture_spans() as exporter:
        yield exporter


def attempt(store: Store, model: str, *, tokens_in: int = 0, cost_usd: float = 0.0) -> int:
    n = store.query("SELECT COUNT(*) AS n FROM tickets")[0]["n"] + 1
    t = store.create_ticket(repo="me/toy", issue_number=n, title="t", request="r",
                            base_branch="main")  # fmt: skip
    aid = store.add_attempt(t.id, model=model, tier=3, trigger="first").id
    if tokens_in or cost_usd:
        store.add_attempt_usage(aid, tokens_in=tokens_in, cost_usd=cost_usd)
    return aid


def proxy_for(store: Store, transport, **limits) -> ModelProxy:
    spend = Spend(store, Config(), **limits)
    return ModelProxy(MODELS, store=store, spend_hook=spend.hook, transport=transport)


def client_for(proxy: ModelProxy) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy.app), base_url=proxy.url)


def notice(usage: str) -> str:
    return NOTICE.format(usage=usage)


def llm_spans(exporter) -> list:
    return [s for s in exporter.get_finished_spans() if s.name == "llm.call"]


# --------------------------------------------------------------------------- shapes

TOOL_CALL = {"id": "call_1", "type": "function",
             "function": {"name": "read", "arguments": "{\"path\": \"a.py\"}"}}  # fmt: skip
OPENAI_LAST = {
    "user text": {"role": "user", "content": "add a test"},
    "user blocks": {"role": "user", "content": [{"type": "text", "text": "add a test"}]},
    "tool result": {"role": "tool", "tool_call_id": "call_1", "content": "def a(): ..."},
}
TOOL_USE = {"type": "tool_use", "id": "tu_1", "name": "read", "input": {"path": "a.py"}}
ANTHROPIC_LAST = {
    "user text": {"role": "user", "content": "add a test"},
    "user blocks": {"role": "user", "content": [
        {"type": "text", "text": "add a test", "cache_control": {"type": "ephemeral"}}]},
    "tool result": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "tu_1", "content": "def a(): ...",
         "cache_control": {"type": "ephemeral"}}]},
}  # fmt: skip


def openai_body(last: dict, model: str = "claude", **extra) -> dict:
    return {
        "model": model,
        "max_tokens": 64,
        "messages": [
            {"role": "system", "content": "You are a writer."},
            {"role": "user", "content": "fix the bug"},
            {"role": "assistant", "content": None, "tool_calls": [TOOL_CALL]},
            {"role": "tool", "tool_call_id": "call_1", "content": "x = 1"},
            {"role": "assistant", "content": "Looking."},
            last,
        ],
        **extra,
    }


def anthropic_body(last: dict, **extra) -> bytes:
    """Odd spacing kept, so a byte-for-byte passthrough can be told apart."""
    body = {
        "model": "claude-opus-5-5",
        "max_tokens": 64,
        "system": [{"type": "text", "text": "You are a writer.",
                    "cache_control": {"type": "ephemeral"}}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "fix the bug"}]},
            {"role": "assistant", "content": [TOOL_USE]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1",
                                          "content": "x = 1"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "Looking."}]},
            last,
        ],
        **extra,
    }  # fmt: skip
    return json.dumps(body, indent=1).encode()


async def post_openai(proxy: ModelProxy, aid: int, body: dict) -> httpx.Response:
    async with client_for(proxy) as c:
        return await c.post(f"/a/{aid}/v1/chat/completions", json=body)


async def post_messages(proxy: ModelProxy, aid: int, raw: bytes) -> httpx.Response:
    async with client_for(proxy) as c:
        return await c.post(
            f"/a/{aid}/v1/messages", content=raw, headers={"content-type": "application/json"}
        )


def expect_openai(sent: dict, upstream: dict, text: str) -> None:
    """Upstream = what the client sent (model id and all), plus one user message."""
    assert upstream["messages"][:-1] == sent["messages"]
    assert upstream["messages"][-1] == {"role": "user", "content": text}
    assert {k: v for k, v in upstream.items() if k != "messages"} == {
        k: v for k, v in sent.items() if k != "messages"
    }


def expect_anthropic(raw: bytes, upstream: dict, text: str) -> None:
    """Upstream = what the client sent, the last user message's blocks unchanged and in
    order (a string as the text block it stands for), plus one text block after them."""
    sent = json.loads(raw)
    assert {k: v for k, v in upstream.items() if k != "messages"} == {
        k: v for k, v in sent.items() if k != "messages"
    }
    assert upstream["messages"][:-1] == sent["messages"][:-1]
    last, up_last = sent["messages"][-1], upstream["messages"][-1]
    blocks = last["content"]
    if isinstance(blocks, str):
        blocks = [{"type": "text", "text": blocks}]
    assert up_last == {**last, "content": [*blocks, {"type": "text", "text": text}]}


# --------------------------------------------------------------------------- below 70%


async def test_below_70_percent_the_upstream_gets_exactly_what_the_client_sent(store, spans):
    models, anth = FakeModels(), FakeAnthropic()
    aid = attempt(store, "claude", tokens_in=1_399_999)  # 69.99999%
    body = openai_body(OPENAI_LAST["tool result"])
    r = await post_openai(proxy_for(store, models.transport, **TOKENS_AND_USD), aid, body)
    assert r.status_code == 200
    assert models.requests[-1].json == {**body, "model": "claude-sonnet-5-5"}

    aid = attempt(store, "opus", tokens_in=1_399_999)
    raw = anthropic_body(ANTHROPIC_LAST["tool result"])
    r = await post_messages(proxy_for(store, anth.transport, **TOKENS_AND_USD), aid, raw)
    assert r.status_code == 200
    assert anth.requests[-1].content == raw  # byte for byte
    assert [s.attributes.get("llm.budget_notice") for s in llm_spans(spans)] == [None, None]


# --------------------------------------------------------------------------- token cap


@pytest.mark.parametrize("shape", list(OPENAI_LAST))
async def test_chat_completions_writer_past_70_percent_of_its_tokens_gets_the_notice(store, shape):
    models = FakeModels()
    proxy = proxy_for(store, models.transport, **TOKENS)
    aid = attempt(store, "claude", tokens_in=1_400_000)
    body = openai_body(OPENAI_LAST[shape])
    models.queue_reply("editing", tokens=(200_000, 5))
    r = await post_openai(proxy, aid, body)
    assert r.status_code == 200
    expect_openai(
        {**body, "model": "claude-sonnet-5-5"},
        models.requests[-1].json,
        notice("1,400,000 of 2,000,000 uncached input tokens, 70%"),
    )
    # The next call says where the attempt is now (the reply above counted 200,000).
    r = await post_openai(proxy, aid, body)
    assert r.status_code == 200
    expect_openai(
        {**body, "model": "claude-sonnet-5-5"},
        models.requests[-1].json,
        notice("1,600,000 of 2,000,000 uncached input tokens, 80%"),
    )


@pytest.mark.parametrize("shape", list(ANTHROPIC_LAST))
async def test_messages_writer_past_70_percent_of_its_tokens_gets_the_notice(store, shape):
    anth = FakeAnthropic()
    proxy = proxy_for(store, anth.transport, **TOKENS)
    aid = attempt(store, "opus", tokens_in=1_430_000)
    raw = anthropic_body(ANTHROPIC_LAST[shape])
    anth.queue_reply("editing", usage={"input_tokens": 100, "cache_read_input_tokens": 99_900})
    assert (await post_messages(proxy, aid, raw)).status_code == 200
    expect_anthropic(
        raw, anth.requests[-1].json, notice("1,430,000 of 2,000,000 uncached input tokens, 71%")
    )
    # The reply above sent 100,000 input tokens, 99,900 of them read from the prompt
    # cache: the row keeps all of them, and only the other 100 count toward the limit.
    a = store.get_attempt(aid)
    assert (a.tokens_in, a.tokens_cached) == (1_530_000, 99_900)
    assert (await post_messages(proxy, aid, raw)).status_code == 200
    expect_anthropic(
        raw, anth.requests[-1].json, notice("1,430,100 of 2,000,000 uncached input tokens, 71%")
    )


async def test_the_messages_route_keeps_the_model_id_rewrite_and_streams_unchanged(store, spans):
    anth = FakeAnthropic()
    proxy = proxy_for(store, anth.transport, **TOKENS)
    aid = attempt(store, "opus", tokens_in=1_500_000)
    sent = json.loads(anthropic_body(ANTHROPIC_LAST["tool result"], stream=True))
    sent["model"] = "opus"  # the config name: the proxy sends the upstream id
    anth.queue_reply("streamed answer", usage={"input_tokens": 20})
    r = await post_messages(proxy, aid, json.dumps(sent).encode())
    assert r.status_code == 200
    assert r.content == anth.sent[-1]  # the client's stream, byte for byte
    up = anth.requests[-1].json
    assert up["model"] == "claude-opus-5-5"
    expect_anthropic(
        json.dumps({**sent, "model": "claude-opus-5-5"}).encode(),
        up,
        notice("1,500,000 of 2,000,000 uncached input tokens, 75%"),
    )
    (s,) = llm_spans(spans)
    assert s.attributes["llm.budget_notice"] is True
    assert MARK not in s.attributes["input.value"]  # the span shows what the client sent


# --------------------------------------------------------------------------- dollar cap


async def test_metered_writer_past_70_percent_of_its_dollars_gets_the_notice(store):
    models = FakeModels()
    proxy = proxy_for(store, models.transport, attempt_budget_usd=1.0)
    aid = attempt(store, "claude", cost_usd=0.69)
    body = openai_body(OPENAI_LAST["user text"])
    models.queue_reply("editing", tokens=(10_000, 5))  # Sonnet: $0.03 in
    await post_openai(proxy, aid, body)
    assert MARK not in json.dumps(models.requests[-1].json)  # 69%: not yet
    used = store.get_attempt(aid).cost_usd
    assert 0.70 <= used < 0.73
    await post_openai(proxy, aid, body)
    expect_openai(
        {**body, "model": "claude-sonnet-5-5"},
        models.requests[-1].json,
        notice(f"${used:.2f} of $1.00, {int(used * 100)}%"),
    )


async def test_with_both_caps_the_one_further_along_is_named(store):
    models = FakeModels()
    proxy = proxy_for(store, models.transport, attempt_budget_usd=1.0, **TOKENS)
    aid = attempt(store, "claude", tokens_in=200_000, cost_usd=0.9)
    await post_openai(proxy, aid, openai_body(OPENAI_LAST["user text"]))
    assert models.requests[-1].json["messages"][-1]["content"] == notice("$0.90 of $1.00, 90%")


# --------------------------------------------------------------------------- who gets it


async def test_reviewer_router_experiment_and_chat_calls_never_get_it(store):
    models = FakeModels()
    spend = Spend(store, Config(), attempt_budget_usd=1.0,
                  attempt_max_input_tokens_cloud=10_000,
                  attempt_max_input_tokens_local=10_000)  # fmt: skip
    proxy = ModelProxy(MODELS, store=store, spend_hook=spend.hook, transport=models.transport)
    # 90% of the dollar budget and of the token limits
    aid = attempt(store, "claude", tokens_in=9_000, cost_usd=0.9)
    rid = store.record_review(aid, reviewer_model="claude", verdict="approve").id
    spend.register_chat_session(7, repo="me/toy", model="qwen")
    spend.start_chat_turn(7)
    body = openai_body(OPENAI_LAST["user text"])
    async with client_for(proxy) as c:
        with proxy.context(attempt_id=aid, review_id=rid, label="review") as review:
            assert (await c.post(review.base_url + "/chat/completions", json=body)).is_success
        with proxy.context(label="route") as route:
            assert (await c.post(route.base_url + "/chat/completions", json=body)).is_success
        r = await c.post(f"/x/{aid}/v1/chat/completions", json=body)  # experiments
        assert r.is_success
        with proxy.context(chat_session_id=7) as chat:
            r = await c.post(chat.base_url + "/chat/completions", json={**body, "model": "qwen"})
            assert r.is_success
        assert (await c.post("/v1/chat/completions", json=body)).is_success  # no context
    assert len(models.requests) == 5
    assert all(MARK not in json.dumps(req.json) for req in models.requests)
    # The same attempt's own writer call does get it.
    assert (await post_openai(proxy, aid, body)).is_success
    assert MARK in models.requests[-1].json["messages"][-1]["content"]


async def test_no_notice_without_a_cap_for_the_model_kind(store):
    models = FakeModels()
    # A cloud token limit only: a local attempt has no cap at all.
    proxy = proxy_for(store, models.transport, attempt_max_input_tokens_cloud=100)
    aid = attempt(store, "qwen", tokens_in=10_000_000)
    body = openai_body(OPENAI_LAST["user text"], model="qwen")
    assert (await post_openai(proxy, aid, body)).is_success
    # A dollar budget only: a flat-fee plan model is not metered, so it has no cap.
    proxy = proxy_for(store, models.transport, attempt_budget_usd=1.0)
    aid = attempt(store, "glm", cost_usd=0.99)
    body = openai_body(OPENAI_LAST["user text"], model="glm")
    assert (await post_openai(proxy, aid, body)).is_success
    assert all(MARK not in json.dumps(req.json) for req in models.requests)


async def test_an_unsafe_last_message_is_forwarded_untouched(store):
    models, anth = FakeModels(), FakeAnthropic()
    aid = attempt(store, "claude", tokens_in=1_900_000)
    body = openai_body({"role": "assistant", "content": "Partial"})  # a prefill
    await post_openai(proxy_for(store, models.transport, **TOKENS), aid, body)
    assert models.requests[-1].json == {**body, "model": "claude-sonnet-5-5"}
    aid = attempt(store, "opus", tokens_in=1_900_000)
    raw = anthropic_body({"role": "user", "content": []})
    await post_messages(proxy_for(store, anth.transport, **TOKENS), aid, raw)
    assert anth.requests[-1].content == raw


# --------------------------------------------------------------------------- the client


async def test_the_client_gets_the_usual_response_and_the_span_is_marked(store, spans):
    models = FakeModels()
    proxy = proxy_for(store, models.transport, **TOKENS)
    aid = attempt(store, "claude", tokens_in=1_800_000)
    body = openai_body(OPENAI_LAST["tool result"])
    models.queue_reply("plain answer", tokens=(50, 5))
    r = await post_openai(proxy, aid, body)
    assert r.status_code == 200 and r.content == models.sent[-1]
    models.queue_reply("streamed answer", tokens=(50, 5))
    r = await post_openai(proxy, aid, {**body, "stream": True})
    assert r.status_code == 200 and r.content == models.sent[-1]
    assert all(MARK in req.json["messages"][-1]["content"] for req in models.requests)
    a, b = llm_spans(spans)
    assert a.attributes["llm.budget_notice"] is True and b.attributes["llm.budget_notice"]
    assert MARK not in a.attributes["input.value"]
    assert store.get_attempt(aid).tokens_in == 1_800_100  # counted as the upstream said


async def test_a_refused_parameter_resend_keeps_the_notice(store, spans):
    models = FakeModels()
    models.refuse_param("temperature")
    proxy = proxy_for(store, models.transport, **TOKENS)
    aid = attempt(store, "claude", tokens_in=1_500_000)
    body = openai_body(OPENAI_LAST["user text"], temperature=0.2)
    r = await post_openai(proxy, aid, body)
    assert r.status_code == 200 and r.headers["x-fman-dropped-params"] == "temperature"
    first, resent = models.requests
    want = notice("1,500,000 of 2,000,000 uncached input tokens, 75%")
    assert first.json["messages"][-1]["content"] == want
    expect_openai(
        {k: v for k, v in body.items() if k != "temperature"} | {"model": "claude-sonnet-5-5"},
        resent.json,
        want,
    )
    (s,) = llm_spans(spans)
    assert s.attributes["llm.budget_notice"] is True and s.attributes["llm.resends"] == 1


# --------------------------------------------------------------------------- compaction

#: OpenCode 2.5.0's compaction call, as a real ``opencode serve`` sent it (2026-12-10): the
#: system prompt, the tools and the history as before, then this user text.
SUMMARY_ASK = COMPACTION_PROMPTS[0] + " that will be given to another agent to resume the work."
TOOLS = [{"type": "function", "function": {"name": "read"}}]


async def test_opencodes_compaction_call_never_gets_the_notice_and_is_marked(store, spans):
    """The summary the writer goes on from must not be told to stop exploring and be
    short. Detected by its own prompt (2.5's keeps its tools), on both wires; any other
    call past 70% (a title call, a normal turn) still gets the notice."""
    models, anth = FakeModels(), FakeAnthropic()
    proxy = proxy_for(store, models.transport, **TOKENS)
    aid = attempt(store, "claude", tokens_in=1_800_000)
    summary = openai_body({"role": "user", "content": SUMMARY_ASK}, tools=TOOLS)
    models.queue_reply("## Objective", tokens=(50, 5))
    assert (await post_openai(proxy, aid, summary)).status_code == 200
    assert models.requests[-1].json["messages"] == summary["messages"]
    title = openai_body({"role": "user", "content": "Generate a title for this conversation"})
    models.queue_reply("A title", tokens=(50, 5))
    assert (await post_openai(proxy, aid, title)).status_code == 200
    assert MARK in models.requests[-1].json["messages"][-1]["content"]
    turn = openai_body(OPENAI_LAST["user text"], tools=TOOLS)
    models.queue_reply("ok", tokens=(50, 5))
    assert (await post_openai(proxy, aid, turn)).status_code == 200
    assert MARK in models.requests[-1].json["messages"][-1]["content"]

    aproxy = proxy_for(store, anth.transport, **TOKENS)
    oid = attempt(store, "opus", tokens_in=1_800_000)
    raw = anthropic_body({"role": "user", "content": [{"type": "text", "text": SUMMARY_ASK}]})
    anth.queue_reply("## Objective", usage={"input_tokens": 50})
    assert (await post_messages(aproxy, oid, raw)).status_code == 200
    assert anth.requests[-1].json["messages"] == json.loads(raw)["messages"]

    marks = [s.attributes.get("llm.compaction") for s in llm_spans(spans)]
    assert marks == [True, None, None, True]


def test_is_compaction_request_shapes():
    ask = {"role": "user", "content": SUMMARY_ASK}
    assert is_compaction_request({"messages": [ask]})
    assert is_compaction_request(
        {"messages": [{"role": "user", "content": " " + COMPACTION_PROMPTS[1] + " <prev>"}]}
    )
    assert is_compaction_request({"messages": [ask], "tools": [{"name": "read"}]})  # 2.5 keeps them
    assert not is_compaction_request({"messages": [{"role": "assistant", "content": SUMMARY_ASK}]})
    assert not is_compaction_request(
        {"messages": [{"role": "user", "content": "x " + SUMMARY_ASK}]}
    )
    # Anthropic wire: the converter merges consecutive user messages, so the summary
    # prompt can be the last text block after a tool result and other text.
    merged = {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "tu_1", "content": "x = 1"},
            {"type": "text", "text": "Continue if you have next steps."},
            {"type": "text", "text": SUMMARY_ASK},
        ],
    }
    assert is_compaction_request({"messages": [merged]})
    first_only = {**merged, "content": [*merged["content"][1:][::-1]]}  # prompt not last
    assert not is_compaction_request({"messages": [first_only]})
    assert not is_compaction_request({"messages": []})
    assert not is_compaction_request({})


def test_the_literal_2_5_summary_prompts_are_detected():
    """The words a real 2.5.0 server sent (2026-12-10), not the constant itself."""
    first = (
        "You MUST summarize the conversation above into a structured summary that will be "
        "given to another agent to resume the work.\n\nSummarize only what the user and ..."
    )
    retry = (
        "The previous response did not fill in the required summary template. Do not call tools."
    )
    for text in (first, retry):
        assert is_compaction_request({"messages": [{"role": "user", "content": text}]}), text
