"""Model proxy (#9): passthrough, tracing, recording, usage, pricing, fail-closed."""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from fakes.models import FakeModels
from foreman_inator import config as config_mod
from foreman_inator import tracing
from foreman_inator.config import ModelEndpoint, key_ref
from foreman_inator.db.store import Store
from foreman_inator.proxy import CONSERVATIVE_DEFAULT, ModelProxy, pricing
from foreman_inator.proxy.server import CallContext, CallUsage

pytestmark = pytest.mark.anyio

OLLAMA = "http://127.0.0.1:11434/v1"
MODELS = (
    ModelEndpoint("qwen-small", 1, "local", "qwen3.6:35b-a3b", OLLAMA, "qwen"),
    ModelEndpoint(
        "glm", 3, "cloud", "glm-5.3", "https://api.z.ai/api/coding/paas/v4", "glm", key_ref("glm")
    ),
    ModelEndpoint(
        "claude",
        3,
        "cloud",
        "claude-sonnet-5-5",
        "https://api.anthropic.com/v1",
        "claude",
        key_ref("anthropic"),
    ),
    ModelEndpoint("mystery", 3, "cloud", "mystery-1", "https://llm.example.com/v1", "x", None),
    # Built directly (Config would reject it): a "local" model that is not on this Mac.
    ModelEndpoint("sneaky", 1, "local", "qwen3.6:35b-a3b", "http://10.1.2.3:11434/v1", "qwen"),
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def fake_keychain(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    """Keys generated at test time; the real Keychain is never touched."""
    store: dict[tuple[str, str], str] = {
        ("foreman-inator", "anthropic"): "sk-fake-" + secrets.token_hex(16),
    }
    monkeypatch.setattr(config_mod.keyring, "get_password", lambda s, n: store.get((s, n)))
    monkeypatch.setattr(
        config_mod.keyring, "set_password", lambda s, n, v: store.__setitem__((s, n), v)
    )
    return store


@pytest.fixture
def spans():
    with tracing.capture_spans() as exporter:
        yield exporter


@pytest.fixture
def fake() -> FakeModels:
    return FakeModels()


def make_proxy(fake: FakeModels, **kw) -> ModelProxy:
    return ModelProxy(MODELS, transport=fake.transport, **kw)


def client_for(proxy: ModelProxy) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy.app), base_url=proxy.url)


def llm_spans(exporter):
    return [s for s in exporter.get_finished_spans() if s.name == "llm.call"]


def chat(model: str = "qwen-small", **extra) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "add a test"}], **extra}


# --------------------------------------------------------------------------- passthrough


async def test_non_streaming_passes_through_byte_for_byte(fake, spans):
    fake.queue_reply("done it", tokens=(120, 30))
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post("/a/42/v1/chat/completions", json=chat())
    assert r.status_code == 200
    assert r.content == fake.sent[-1]  # byte-for-byte
    up = fake.requests[-1]
    assert up.url == f"{OLLAMA}/chat/completions"
    assert up.json["model"] == "qwen3.6:35b-a3b"  # config name rewritten to the upstream id
    assert "authorization" not in up.headers  # local: no key
    (s,) = llm_spans(spans)
    assert s.attributes["llm.token_count.prompt"] == 120
    assert s.attributes["llm.token_count.completion"] == 30
    assert s.attributes["llm.cost_usd"] == 0.0


async def test_streaming_passes_through_byte_for_byte(fake, spans):
    fake.queue_reply(
        "streamed answer here",
        tool_calls=[{"id": "call_1", "name": "read", "arguments": '{"path": "a.py"}'}],
        tokens=(200, 40),
    )
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post("/a/42/v1/chat/completions", json=chat(stream=True))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.content == fake.sent[-1]  # byte-for-byte
    assert r.content.endswith(b"data: [DONE]\n\n")
    # usage requested upstream so real counts arrive
    assert fake.requests[-1].json["stream_options"] == {"include_usage": True}
    (s,) = llm_spans(spans)
    assert s.attributes["llm.token_count.prompt"] == 200
    assert s.attributes["llm.token_count.completion"] == 40
    assert s.attributes["output.value"] == "streamed answer here"
    assert s.status.is_ok


async def test_client_stream_options_are_left_alone(fake, spans):
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post(
            "/v1/chat/completions",
            json=chat(stream=True, stream_options={"include_usage": False}),
        )
    assert r.content == fake.sent[-1]
    assert fake.requests[-1].json["stream_options"] == {"include_usage": False}
    (s,) = llm_spans(spans)  # no usage reported: estimated from the text, still a span
    assert s.attributes["llm.token_count.completion"] > 0


async def test_models_endpoint_lists_config_without_upstream(fake):
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.get("/a/1/v1/models")
    assert r.status_code == 200
    assert {m["id"] for m in r.json()["data"]} == {m.name for m in MODELS}
    assert fake.requests == []


async def test_embeddings_pass_through_and_are_traced(fake, spans):
    proxy = make_proxy(fake)
    with proxy.context(label="embed") as ctx:
        async with client_for(proxy) as c:
            r = await c.post(
                ctx.base_url.removeprefix(proxy.url) + "/embeddings",
                json={"model": "qwen-small", "input": ["one", "two"]},
            )
    assert r.content == fake.sent[-1]
    assert fake.requests[-1].url == f"{OLLAMA}/embeddings"
    (s,) = llm_spans(spans)
    assert s.attributes["llm.token_count.prompt"] == 10
    assert s.attributes["llm.token_count.completion"] == 0


# --------------------------------------------------------------------------- attempt context


async def test_call_under_attempt_42_is_traced_recorded_and_counted(fake, spans, tmp_path):
    usage: list[CallUsage] = []
    fake.queue_reply(
        "patched it",
        tool_calls=[{"id": "c1", "name": "edit", "arguments": '{"file": "x.py"}'}],
        tokens=(50, 9),
    )
    proxy = make_proxy(fake, on_usage=usage.append)
    with (
        tracing.ticket_span(7, title="t") as tt,
        tracing.attempt_span(42, variant_id="v", model="qwen-small", tier=1, trigger="first"),
        tracing.Recorder(tmp_path / "rec", 7, 42, trace_id=tt.trace_id) as rec,
    ):
        async with client_for(proxy) as c:
            r = await c.post(
                "/a/42/v1/chat/completions",
                json=chat(stream=True),
                headers={"x-fman-prompt-version": "writer-v1@abcd1234"},
            )
        assert r.status_code == 200
    s = llm_spans(spans)[0]
    attempt = next(x for x in spans.get_finished_spans() if x.name == "attempt")
    assert s.attributes["attempt.id"] == 42
    assert s.attributes["ticket.id"] == 7
    assert s.attributes["llm.prompt_version"] == "writer-v1@abcd1234"
    assert s.parent.span_id == attempt.context.span_id
    tracing.load_recording(rec.path)  # fde-kit can read it back
    raw = [t for t in _raw_rows(rec.path) if t["kind"] == "llm"]
    assert raw[0]["usage"] == {"input_tokens": 50, "output_tokens": 9}
    assert raw[0]["text"] == "patched it"
    assert raw[0]["tool_calls"] == [{"id": "c1", "name": "edit", "input": {"file": "x.py"}}]
    assert raw[0]["stop_reason"] == "tool_use"
    assert raw[0]["model"] == "qwen-small"
    assert usage[0].context.attempt_id == 42 and usage[0].context.bucket == "live"
    assert (usage[0].tokens_in, usage[0].tokens_out) == (50, 9)


def _raw_rows(path: Path) -> list[dict]:
    import gzip

    with gzip.open(path, "rt") as fh:
        return [json.loads(line) for line in fh if line.strip()]


async def test_usage_is_added_to_the_attempt_in_the_store(fake, spans, tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.migrate()
    ticket = store.create_ticket(
        repo="o/r", issue_number=1, title="t", request="r", base_branch="main"
    )
    attempt = store.add_attempt(ticket.id, model="claude", tier=3, trigger="first")
    fake.queue_reply("ok", tokens=(1_000_000, 100_000))
    proxy = make_proxy(fake, store=store)
    async with client_for(proxy) as c:
        r = await c.post(f"/a/{attempt.id}/v1/chat/completions", json=chat("claude"))
    assert r.status_code == 200
    got = store.get_attempt(attempt.id)
    assert (got.tokens_in, got.tokens_out) == (1_000_000, 100_000)
    assert got.cost_usd == pytest.approx(2.0 + 1.0)  # Sonnet 5.5: $2 in, $10 out per MTok
    store.close()


# --------------------------------------------------------------------------- route / review


async def test_registered_context_parents_to_the_route_span(fake, spans):
    proxy = make_proxy(fake)
    with (
        tracing.ticket_span(3),
        tracing.route_span(1, "rules"),
        proxy.context(label="route") as ctx,
    ):
        assert ctx.base_url.startswith(f"{proxy.url}/c/")
        async with client_for(proxy) as c:
            r = await c.post(
                ctx.base_url.removeprefix(proxy.url) + "/chat/completions", json=chat()
            )
        assert r.status_code == 200
    route = next(s for s in spans.get_finished_spans() if s.name == "route")
    (s,) = llm_spans(spans)
    assert s.parent.span_id == route.context.span_id
    assert s.attributes["ticket.id"] == 3
    # the token stops working once the block exits
    async with client_for(proxy) as c:
        r = await c.post(ctx.base_url.removeprefix(proxy.url) + "/chat/completions", json=chat())
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "unknown_context"


async def test_review_call_attaches_to_review_span_and_review_recorder(fake, spans, tmp_path):
    proxy = make_proxy(fake)
    with (
        tracing.ticket_span(5),
        tracing.review_span(9, attempt_id=4, reviewer_model="claude", variant_id="r"),
        tracing.Recorder(tmp_path / "rec", 5, 4, role="review") as rec,
        proxy.context(review_id=9, attempt_id=4, label="review") as ctx,
    ):
        async with client_for(proxy) as c:
            r = await c.post(
                ctx.base_url.removeprefix(proxy.url) + "/chat/completions", json=chat("claude")
            )
        assert r.status_code == 200
    review = next(s for s in spans.get_finished_spans() if s.name == "review")
    (s,) = llm_spans(spans)
    assert s.parent.span_id == review.context.span_id
    assert s.attributes["review.id"] == 9
    assert [r["kind"] for r in _raw_rows(rec.path)].count("llm") == 1


async def test_experiment_prefix_and_context_use_experiments_bucket(fake):
    seen: list[tuple[str, float, CallContext, str]] = []

    def hook(ep, cost, ctx, *, phase):
        seen.append((ep.name, cost, ctx, phase))
        return True

    proxy = make_proxy(fake, spend_hook=hook)
    assert proxy.base_url(8, bucket="experiments").endswith("/x/8/v1")
    async with client_for(proxy) as c:
        await c.post("/x/8/v1/chat/completions", json=chat())
    assert [(n, p, ctx.bucket, ctx.attempt_id) for n, _, ctx, p in seen] == [
        ("qwen-small", "estimate", "experiments", 8),
        ("qwen-small", "actual", "experiments", 8),
    ]


# --------------------------------------------------------------------------- fail closed


async def test_cloud_model_without_key_fails_closed(fake, spans):
    proxy = make_proxy(fake)  # no "glm" key in the fake Keychain
    async with client_for(proxy) as c:
        r = await c.post("/a/1/v1/chat/completions", json=chat("glm"))
    assert r.status_code == 403
    err = r.json()["error"]
    assert err["code"] == "cloud_key_missing"
    assert "glm" in err["message"]
    assert fake.requests == []  # nothing left the machine
    assert llm_spans(spans) == []


async def test_cloud_model_whose_key_lookup_raises_fails_closed(fake, monkeypatch):
    def boom(service, name):
        raise RuntimeError("keychain locked")

    monkeypatch.setattr(config_mod.keyring, "get_password", boom)
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post("/a/1/v1/chat/completions", json=chat("claude"))
    assert r.status_code == 403
    assert fake.requests == []


async def test_unknown_model_is_refused_and_not_forwarded(fake):
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post("/a/1/v1/chat/completions", json=chat("gpt-9"))
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "model_not_found"
    assert fake.requests == []


async def test_local_model_off_loopback_is_refused(fake):
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post("/a/1/v1/chat/completions", json=chat("sneaky"))
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "local_endpoint_not_loopback"
    assert fake.requests == []


async def test_spend_hook_can_refuse_before_sending(fake, spans):
    calls = []

    def hook(ep, cost, ctx, *, phase):
        calls.append((phase, cost))
        return False

    proxy = make_proxy(fake, spend_hook=hook)
    async with client_for(proxy) as c:
        r = await c.post("/a/1/v1/chat/completions", json=chat("claude", max_tokens=1000))
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "spend_cap_reached"
    assert fake.requests == []
    assert calls[0][0] == "estimate" and calls[0][1] >= 1000 * 10 / 1_000_000
    assert len(calls) == 1  # nothing sent, so no "actual" call


async def test_spend_hook_that_raises_refuses(fake):
    def hook(ep, cost, ctx, *, phase):
        raise RuntimeError("db down")

    proxy = make_proxy(fake, spend_hook=hook)
    async with client_for(proxy) as c:
        r = await c.post("/a/1/v1/chat/completions", json=chat())
    assert r.status_code == 429
    assert fake.requests == []


async def test_key_never_leaks(fake, spans, tmp_path, caplog, fake_keychain):
    caplog.set_level(logging.DEBUG)
    key = fake_keychain[("foreman-inator", "anthropic")]
    fake.queue_reply("cloud answer", tokens=(10, 5))
    fake.fail_next(401, {"error": {"message": "bad key"}})
    proxy = make_proxy(fake)
    bodies = []
    with (
        tracing.ticket_span(1),
        tracing.attempt_span(2, variant_id="v", model="claude", tier=3, trigger="first"),
        tracing.Recorder(tmp_path / "rec", 1, 2) as rec,
    ):
        async with client_for(proxy) as c:
            for _ in range(2):
                r = await c.post(
                    "/a/2/v1/chat/completions",
                    json=chat("claude", stream=True),
                    headers={"authorization": "Bearer client-supplied"},
                )
                bodies.append(r.content)
            # refused calls too
            bodies.append((await c.post("/a/2/v1/chat/completions", json=chat("glm"))).content)
    # the key goes upstream as a bearer token, and only there
    assert fake.requests[0].headers["authorization"] == f"Bearer {key}"
    assert fake.requests[0].url == "https://api.anthropic.com/v1/chat/completions"
    everything = [json.dumps(dict(s.attributes), default=str) for s in spans.get_finished_spans()]
    everything += [s.status.description or "" for s in spans.get_finished_spans()]
    everything += [b.decode() for b in bodies]
    everything += [rec.path.read_bytes().hex(), json.dumps(_raw_rows(rec.path))]
    everything += [r.getMessage() for r in caplog.records]
    assert not any(key in text for text in everything)
    assert not any(key.encode().hex() in text for text in everything)


async def test_upstream_unreachable_gives_error_and_span(fake, spans):
    fake.raise_next(httpx.ConnectError("connection refused"))
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post("/a/1/v1/chat/completions", json=chat())
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "upstream_unreachable"
    (s,) = llm_spans(spans)
    assert not s.status.is_ok


async def test_upstream_error_status_passes_through(fake, spans):
    fake.fail_next(500, {"error": {"message": "model crashed"}})
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post("/a/1/v1/chat/completions", json=chat(stream=True))
    assert r.status_code == 500
    assert r.content == fake.sent[-1]
    (s,) = llm_spans(spans)
    assert not s.status.is_ok


# --------------------------------------------------------------------------- real socket


def _wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_start_stop_and_disconnect_mid_stream(fake, spans, tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    fake.hold_stream = threading.Event()
    fake.queue_reply("a long streamed answer that never finishes", tokens=(30, 8))
    proxy = ModelProxy(MODELS, transport=fake.transport, port=0)
    with (
        tracing.ticket_span(11),
        tracing.attempt_span(12, variant_id="v", model="qwen-small", tier=1, trigger="first"),
        tracing.Recorder(tmp_path / "rec", 11, 12) as rec,
        proxy,
    ):
        assert proxy.port != 0
        base = proxy.base_url(12)
        assert base == f"http://127.0.0.1:{proxy.port}/a/12/v1"
        # a full call over the socket first
        fake.queue_reply("full", tokens=(1, 1))
        with httpx.Client() as c:
            assert c.get(f"{base}/models").status_code == 200
        # then a stream the client abandons after the first chunk
        with (
            httpx.Client(timeout=5) as c,
            c.stream("POST", f"{base}/chat/completions", json=chat(stream=True)) as r,
        ):
            first = next(r.iter_raw())
            assert first.startswith(b"data: ")
        assert _wait_for(lambda: len(llm_spans(spans)) == 1), "no span after disconnect"
        fake.hold_stream.set()

        def llm_rows():
            return [x for x in _partial_rows(rec) if x["kind"] == "llm"]

        # The span ends just before the recorder row is written: wait for the row too.
        assert _wait_for(llm_rows), "no recorded call after disconnect"
        assert llm_rows()[0]["stop_reason"] == "incomplete"
    (s,) = llm_spans(spans)
    assert s.attributes["attempt.id"] == 12
    assert "incomplete" in (s.status.description or "")
    assert proxy._thread is None
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == [], [r.getMessage() for r in errors]


def _abandon_after_first_chunk(base: str) -> None:
    with (
        httpx.Client(timeout=5) as c,
        c.stream("POST", f"{base}/chat/completions", json=chat(stream=True)) as r,
    ):
        next(r.iter_raw())


def test_last_call_stalled_is_a_cut_off_reply_with_no_output(fake, spans):
    """Seen live (issue 123): GLM sent nothing for minutes, OpenCode gave up on the
    stream and ended the session as if the model were done. The proxy says so; a
    finished reply or another attempt's call does not."""
    fake.hold_stream = threading.Event()
    proxy = ModelProxy(MODELS, transport=fake.transport, port=0)
    with proxy:
        base = proxy.base_url(21)
        assert proxy.last_call_stalled(21) is False  # no call yet
        fake.queue_reply("", tokens=(40, 0))
        _abandon_after_first_chunk(base)
        assert _wait_for(lambda: proxy.last_call_stalled(21)), "stall not seen"
        assert proxy.last_call_stalled(22) is False
        fake.hold_stream.set()
        fake.hold_stream = None
        fake.queue_reply("done", tokens=(5, 2))
        with httpx.Client(timeout=5) as c:
            c.post(f"{base}/chat/completions", json=chat()).raise_for_status()
        assert _wait_for(lambda: not proxy.last_call_stalled(21)), "a finished reply resets it"


def test_a_cut_off_compaction_call_is_never_the_stalled_call(fake, spans):
    """The OpenCode driver aborts the session when OpenCode starts compacting after the
    writer's final answer, which cuts OpenCode's summary call off with no output. That
    is not a stalled writer: the attempt keeps its result."""
    from foreman_inator.proxy.budget_notice import COMPACTION_PROMPTS

    fake.hold_stream = threading.Event()
    proxy = ModelProxy(MODELS, transport=fake.transport, port=0)
    with proxy:
        base = proxy.base_url(23)
        fake.queue_reply("", tokens=(40, 0))
        summary = chat(stream=True)
        summary["messages"] = [{"role": "user", "content": COMPACTION_PROMPTS[0]}]
        with (
            httpx.Client(timeout=5) as c,
            c.stream("POST", f"{base}/chat/completions", json=summary) as r,
        ):
            next(r.iter_raw())
        assert _wait_for(lambda: any(s.name == "llm.call" for s in spans.get_finished_spans()))
        assert proxy.last_call_stalled(23) is False
        fake.hold_stream.set()
        fake.hold_stream = None


async def test_the_compaction_call_is_marked_in_the_recording(fake, spans, tmp_path):
    """Trace views can tell OpenCode's summary call from the writer's own turns."""
    from foreman_inator.proxy.budget_notice import COMPACTION_PROMPTS

    proxy = make_proxy(fake)
    summary = chat()
    summary["messages"] = [{"role": "user", "content": COMPACTION_PROMPTS[0]}]
    with tracing.Recorder(tmp_path / "rec", 7, 43) as rec:
        async with client_for(proxy) as c:
            fake.queue_reply("editing", tokens=(10, 2))
            assert (await c.post("/a/43/v1/chat/completions", json=chat())).status_code == 200
            fake.queue_reply("## Objective", tokens=(10, 2))
            assert (await c.post("/a/43/v1/chat/completions", json=summary)).status_code == 200
    rows = [r for r in _raw_rows(rec.path) if r["kind"] == "llm"]
    assert [r.get("compaction") for r in rows] == [None, True]
    tracing.load_recording(rec.path)  # fde-kit still reads it


def _partial_rows(rec) -> list[dict]:
    with rec.partial_path.open() as fh:
        return [json.loads(line) for line in fh if line.strip()]


# --------------------------------------------------------------------------- pricing


def test_pricing_local_free_known_cloud_and_conservative_default():
    local, glm, claude, mystery, _ = MODELS
    assert pricing.cost_usd(local, 10**6, 10**6) == 0.0
    assert pricing.price_for(glm).input_per_mtok == 1.4
    assert pricing.cost_usd(claude, 10**6, 10**6) == pytest.approx(12.0)
    dated = ModelEndpoint("d", 3, "cloud", "claude-sonnet-4-5-20250929", "https://x.io", "c")
    assert pricing.price_for(dated).input_per_mtok == 3
    unknown = pricing.price_for(mystery)
    assert unknown is CONSERVATIVE_DEFAULT and unknown.conservative
    assert unknown.input_per_mtok >= max(p.input_per_mtok for p in pricing.PRICES.values())
    for p in pricing.PRICES.values():
        assert p.source.startswith("https://") and p.as_of == "2026-11-25"
    haiku = pricing.PRICES["claude-haiku-5-5"]
    assert haiku.cost(200_000, 0) == pytest.approx(0.1)  # long-prompt rate


# --------------------------------------------------------------------------- refused parameters

DEPRECATED = {
    "error": {
        "code": "invalid_request_error",
        "message": "`temperature` is deprecated for this model.",
        "type": "invalid_request_error",
        "param": None,
    }
}


def _prefix(proxy: ModelProxy, kind: str, stack) -> str:
    if kind == "c":
        return stack.enter_context(proxy.context(label="review")).base_url.removeprefix(proxy.url)
    return {"a": "/a/5/v1", "x": "/x/5/v1", "none": "/v1"}[kind]


@pytest.mark.parametrize("kind", ["a", "x", "c", "none"])
async def test_refused_temperature_is_dropped_resent_once_and_learned(fake, spans, caplog, kind):
    import contextlib

    caplog.set_level(logging.INFO)
    fake.refuse_param("temperature", times=None, body=DEPRECATED)
    proxy = make_proxy(fake)
    body = chat("claude", temperature=0, max_tokens=1500, stream=False)
    with contextlib.ExitStack() as stack:
        base = _prefix(proxy, kind, stack)
        async with client_for(proxy) as c:
            r = await c.post(f"{base}/chat/completions", json=body)
            assert r.status_code == 200
            assert r.content == fake.sent[-1]  # the successful body, byte for byte
            assert r.headers["x-fman-dropped-params"] == "temperature"
            first, second = fake.requests
            assert first.json["temperature"] == 0 and "temperature" not in second.json
            assert {k: v for k, v in first.json.items() if k != "temperature"} == second.json
            (s,) = llm_spans(spans)
            assert s.attributes["llm.dropped_params"] == "temperature"
            assert s.attributes["llm.resends"] == 1
            assert s.status.is_ok and "llm.error.message" not in s.attributes
            # the second call drops it up front: one upstream request, no temperature
            r2 = await c.post(f"{base}/chat/completions", json=body)
    assert r2.status_code == 200 and r2.headers["x-fman-dropped-params"] == "temperature"
    assert len(fake.requests) == 3 and "temperature" not in fake.requests[2].json
    s2 = llm_spans(spans)[-1]
    assert s2.attributes["llm.dropped_params"] == "temperature"
    assert "llm.resends" not in s2.attributes
    assert proxy.refused_params(MODELS[2]) == {"temperature"}
    learned = [x for x in caplog.records if "refuses 'temperature'" in x.getMessage()]
    assert len(learned) == 1  # one log line, the first time the pair is learned


async def test_learned_drop_is_per_endpoint(fake, spans):
    fake.refuse_param("temperature", times=1, body=DEPRECATED)
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        await c.post("/v1/chat/completions", json=chat("claude", temperature=0))
        r = await c.post("/v1/chat/completions", json=chat("qwen-small", temperature=0))
    assert fake.requests[-1].json["temperature"] == 0  # the local model was never refused
    assert "x-fman-dropped-params" not in r.headers


async def test_resend_reserves_and_settles_spend_once_and_records_one_row(fake, spans, tmp_path):
    from foreman_inator.config import Config, SpendCaps
    from foreman_inator.spend import Spend

    store = Store(tmp_path / "db.sqlite")
    store.migrate()
    ticket = store.create_ticket(
        repo="o/r", issue_number=1, title="t", request="r", base_branch="main"
    )
    attempt = store.add_attempt(ticket.id, model="claude", tier=3, trigger="first")
    spend = Spend(store, Config(spend_caps=SpendCaps(daily_usd=5.0, monthly_usd=50.0)))
    phases: list[tuple[str, float]] = []
    usage: list[CallUsage] = []

    def hook(ep, cost, ctx, *, phase):
        phases.append((phase, cost))
        return spend.hook(ep, cost, ctx, phase=phase)

    fake.refuse_param("temperature", times=None, body=DEPRECATED)
    fake.queue_reply("cloud answer", tokens=(1000, 100))
    proxy = make_proxy(fake, spend_hook=hook, store=store, on_usage=usage.append)
    with (
        tracing.ticket_span(ticket.id),
        tracing.attempt_span(attempt.id, variant_id="v", model="claude", tier=3, trigger="first"),
        tracing.Recorder(tmp_path / "rec", ticket.id, attempt.id) as rec,
    ):
        async with client_for(proxy) as c:
            r = await c.post(
                f"/a/{attempt.id}/v1/chat/completions",
                json=chat("claude", temperature=0, max_tokens=1500),
            )
    assert r.status_code == 200 and len(fake.requests) == 2
    assert [p for p, _ in phases] == ["estimate", "actual"]  # no second estimate
    assert spend._state.reservations == {}  # nothing left reserved
    assert store.query("SELECT COUNT(*) AS n FROM spend_ledger")[0]["n"] == 1
    expected = 1000 * 2 / 1e6 + 100 * 10 / 1e6  # only the answered try is billed
    assert phases[1][1] == pytest.approx(expected)
    assert len(usage) == 1 and usage[0].status_code == 200
    assert store.get_attempt(attempt.id).tokens_in == 1000
    assert len(llm_spans(spans)) == 1
    rows = [x for x in _raw_rows(rec.path) if x["kind"] == "llm"]
    assert len(rows) == 1 and rows[0]["text"] == "cloud answer"
    assert rows[0]["request"]["temperature"] == 0  # the call as the client made it
    store.close()


async def test_streaming_refusal_is_resent_and_streamed_unchanged(fake, spans):
    fake.refuse_param("temperature", times=1, body=DEPRECATED)
    fake.queue_reply("streamed after the resend", tokens=(20, 4))
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post(
            "/a/3/v1/chat/completions", json=chat("claude", temperature=0, stream=True)
        )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["x-fman-dropped-params"] == "temperature"
    # the refusal arrived as a plain JSON 400 before any stream bytes
    assert json.loads(fake.sent[0]) == DEPRECATED
    assert r.content == fake.sent[-1] and r.content.endswith(b"data: [DONE]\n\n")
    assert len(fake.requests) == 2 and "temperature" not in fake.requests[1].json
    assert fake.requests[1].json["stream_options"] == {"include_usage": True}
    (s,) = llm_spans(spans)
    assert s.attributes["output.value"] == "streamed after the resend"
    assert s.attributes["llm.resends"] == 1 and s.status.is_ok


@pytest.mark.parametrize(
    "error",
    [
        # vague
        {"message": "Invalid request.", "type": "invalid_request_error"},
        # a parameter that changes what is asked
        {"message": "`max_tokens` is deprecated for this model.", "code": "invalid_request_error"},
        {"message": "'stop' is not supported with this model.", "code": "unsupported_parameter"},
        # structured param not on the allow-list wins over a message naming temperature
        {
            "message": "`temperature` is not supported here.",
            "param": "stop",
            "code": "unsupported_parameter",
        },
        # a bad value, not a refused parameter
        {"message": "`temperature` must be between 0 and 1.", "code": "invalid_request_error"},
        # several sent parameters named: ambiguous
        {"message": "`temperature` and `top_p` are not supported together.", "param": None},
        # a parameter the client did not send
        {"message": "`seed` is not supported for this model.", "param": None},
    ],
)
async def test_other_400s_pass_through_unchanged_without_resend(fake, spans, error):
    fake.fail_next(400, {"error": error})
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post(
            "/a/1/v1/chat/completions",
            json=chat("claude", temperature=0, top_p=1, stop=["x"], max_tokens=10),
        )
    assert r.status_code == 400 and r.content == fake.sent[-1]
    assert len(fake.requests) == 1
    assert "x-fman-dropped-params" not in r.headers
    assert proxy.refused_params(MODELS[2]) == frozenset()


async def test_a_refusal_that_is_not_a_400_is_not_resent(fake, spans):
    fake.refuse_param("temperature", status=500, body=DEPRECATED)
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post("/v1/chat/completions", json=chat("claude", temperature=0))
    assert r.status_code == 500 and len(fake.requests) == 1


@pytest.mark.parametrize("code", ["unsupported_parameter", "unsupported_value"])
async def test_structured_refusal_is_matched_on_param_and_code(fake, spans, code):
    body = {
        "error": {
            "message": "Unsupported value: 'top_p' does not support 0.5 with this model.",
            "type": "invalid_request_error",
            "param": "top_p",
            "code": code,
        }
    }
    fake.refuse_param("top_p", body=body)
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post("/v1/chat/completions", json=chat("claude", top_p=0.5))
    assert r.status_code == 200 and r.headers["x-fman-dropped-params"] == "top_p"
    assert "top_p" not in fake.requests[1].json


async def test_resends_are_capped_per_call(fake, spans):
    for p in ("temperature", "top_p", "seed"):
        fake.refuse_param(
            p,
            times=None,
            body={"error": {"message": f"`{p}` is not supported for this model."}},
        )
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post(
            "/v1/chat/completions", json=chat("claude", temperature=0, top_p=1, seed=7)
        )
    assert len(fake.requests) == 3  # the first try and two resends, then pass through
    assert r.status_code == 400 and r.content == fake.sent[-1]
    assert r.headers["x-fman-dropped-params"] == "temperature,top_p"
    (s,) = llm_spans(spans)
    assert s.attributes["llm.resends"] == 2 and not s.status.is_ok


# --------------------------------------------------------------------------- reviewer effort (#165)

EFFORT_HEADER = "x-fman-effort"
EFFORT_PARAM = "output_config"
#: What ``review.reviewer.ProxyReviewModel`` asks for, besides the model and messages.
REVIEW_CALL = {"max_tokens": 16_000, "temperature": 0, "stream": False}


def opus_on_anthropic_wire() -> ModelEndpoint:
    """Built directly: a model on the Anthropic wire. The proxy does not route on ``wire``
    and translates nothing, so the reviewer's ``chat/completions`` call goes to
    ``<base_url>/chat/completions`` like any other."""
    return ModelEndpoint(
        "opus-wire",
        3,
        "cloud",
        "claude-opus-5-5",
        "https://api.anthropic.com/v1",
        "claude",
        key_ref("anthropic"),
        wire="anthropic",
    )


async def test_a_review_reaches_an_anthropic_wire_model_with_high_effort_and_its_max_tokens(
    fake, spans
):
    """(1) A call that asks with the header: for a model on the Anthropic wire the proxy
    carries the level in ``output_config.effort`` and changes nothing else. The same model
    called without the header (a writer's call) gets its body as it came."""
    opus = opus_on_anthropic_wire()
    proxy = ModelProxy((opus,), transport=fake.transport)
    body = chat("opus-wire", **REVIEW_CALL)
    with proxy.context(review_id=9, attempt_id=4, label="review") as ctx:
        path = ctx.base_url.removeprefix(proxy.url) + "/chat/completions"
        async with client_for(proxy) as c:
            r = await c.post(path, json=body, headers={EFFORT_HEADER: "high"})
            assert r.status_code == 200 and r.content == fake.sent[-1]
            r2 = await c.post(path, json=chat("opus-wire", **REVIEW_CALL))
            assert r2.status_code == 200
    review, writer = fake.requests
    assert review.json["output_config"] == {"effort": "high"}
    assert review.json["max_tokens"] == 16_000  # the larger output limit, passed on
    assert {k: v for k, v in review.json.items() if k != EFFORT_PARAM} == writer.json
    assert writer.json == {**body, "model": "claude-opus-5-5"}
    assert EFFORT_PARAM not in writer.json  # no header asked for it
    assert "x-fman-dropped-params" not in r.headers
    for sent in fake.requests:  # between the client and the proxy; never the provider's
        assert EFFORT_HEADER not in sent.headers
    first, second = llm_spans(spans)
    assert first.status.is_ok and second.status.is_ok
    assert "llm.resends" not in first.attributes


async def test_an_openai_wire_model_is_sent_no_effort_field_whatever_the_header_says(fake, spans):
    """(2) No OpenAI-compatible provider is known to take the field, so a model on the
    OpenAI wire gets the request exactly as it came."""
    fake.queue_reply("ok", tokens=(120, 30))
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post(
            "/v1/chat/completions",
            json=chat("claude", **REVIEW_CALL),
            headers={EFFORT_HEADER: "high"},
        )
    assert r.status_code == 200
    (up,) = fake.requests
    assert set(up.json) == {"model", "messages", "max_tokens", "temperature", "stream"}
    assert EFFORT_HEADER not in up.headers


@pytest.mark.parametrize("asked", ["max", "HIGH", ""])
async def test_an_effort_level_the_api_does_not_have_is_ignored(fake, asked):
    proxy = ModelProxy((opus_on_anthropic_wire(),), transport=fake.transport)
    async with client_for(proxy) as c:
        r = await c.post(
            "/v1/chat/completions",
            json=chat("opus-wire", **REVIEW_CALL),
            headers={EFFORT_HEADER: asked},
        )
    assert r.status_code == 200 and EFFORT_PARAM not in fake.requests[0].json


async def test_an_output_config_the_client_sent_itself_is_left_alone(fake):
    proxy = ModelProxy((opus_on_anthropic_wire(),), transport=fake.transport)
    body = chat("opus-wire", output_config={"effort": "low"}, max_tokens=100)
    async with client_for(proxy) as c:
        r = await c.post("/v1/chat/completions", json=body, headers={EFFORT_HEADER: "high"})
    assert r.status_code == 200
    assert fake.requests[0].json[EFFORT_PARAM] == {"effort": "low"}  # not overwritten


EFFORT_REFUSED = [
    # the provider names the proxy's own addition
    {
        "error": {
            "message": "Unknown parameter: 'output_config'.",
            "param": "output_config",
            "type": "invalid_request_error",
        }
    },
    # a provider that says nothing useful
    {"error": {"message": "Invalid request.", "type": "invalid_request_error"}},
]


@pytest.mark.parametrize("error", EFFORT_REFUSED)
async def test_a_provider_that_refuses_the_effort_field_still_gets_the_review_answered(
    fake, spans, caplog, error
):
    """(2) A rejected field must not break reviews. Nothing of the client's is to blame
    (the strict rule finds no parameter to drop), so the proxy's own addition comes off
    and the call is sent once more; learned, like a refused parameter."""
    opus = opus_on_anthropic_wire()
    proxy = ModelProxy((opus,), transport=fake.transport)
    fake.refuse_param(EFFORT_PARAM, times=None, body=error)
    fake.queue_reply('{"verdict": "approve"}', tokens=(900, 40))
    fake.queue_reply('{"verdict": "approve"}', tokens=(800, 30))
    async with client_for(proxy) as c:
        r = await c.post(
            "/v1/chat/completions",
            json=chat("opus-wire", **REVIEW_CALL),
            headers={EFFORT_HEADER: "high"},
        )
        assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == (
            '{"verdict": "approve"}'
        )
        assert "x-fman-dropped-params" not in r.headers  # nothing of the client's went without
        first, second = fake.requests
        assert first.json[EFFORT_PARAM] == {"effort": "high"}
        assert {k: v for k, v in first.json.items() if k != EFFORT_PARAM} == second.json
        # learned: the next call sends no effort, in one request
        r2 = await c.post(
            "/v1/chat/completions",
            json=chat("opus-wire", **REVIEW_CALL),
            headers={EFFORT_HEADER: "high"},
        )
    assert r2.status_code == 200 and len(fake.requests) == 3
    assert EFFORT_PARAM not in fake.requests[2].json
    assert proxy.refused_params(opus) == {EFFORT_PARAM}
    learned = [x for x in caplog.records if "refuses 'output_config'" in x.getMessage()]
    assert len(learned) == 1  # one log line, the first time it is learned
    s, s2 = llm_spans(spans)
    assert s.attributes["llm.resends"] == 1 and s.status.is_ok
    assert "llm.dropped_params" not in s.attributes
    assert "llm.resends" not in s2.attributes


async def test_a_review_near_a_spend_cap_is_not_refused_over_its_max_tokens(fake, spans, tmp_path):
    """(4) The same 16,000-token request, against the real caps: over the cap as an
    ordinary call, under it as a review, which is reserved 4,096 output tokens for."""
    from foreman_inator.config import Config, SpendCaps
    from foreman_inator.spend import Spend

    opus = opus_on_anthropic_wire()
    raw = json.dumps(chat("opus-wire", **REVIEW_CALL)).encode()
    tokens_in = pricing.estimate_tokens(raw)
    as_review = pricing.cost_usd(opus, tokens_in, pricing.REVIEW_OUT_TOKENS)
    as_any_call = pricing.cost_usd(opus, tokens_in, 16_000)
    assert pricing.REVIEW_OUT_TOKENS == 4_096 and as_review < as_any_call
    store = Store(tmp_path / "db.sqlite")
    store.migrate()
    spend = Spend(
        store,
        Config(spend_caps=SpendCaps(daily_usd=(as_review + as_any_call) / 2, monthly_usd=50.0)),
    )
    estimates: list[tuple[str | None, float]] = []

    def hook(ep, cost, ctx, *, phase):
        if phase == "estimate":
            estimates.append((ctx.label, cost))
        return spend.hook(ep, cost, ctx, phase=phase)

    proxy = ModelProxy((opus,), transport=fake.transport, spend_hook=hook, store=store)
    headers = {"content-type": "application/json", EFFORT_HEADER: "high"}
    async with client_for(proxy) as c:
        refused = await c.post("/a/1/v1/chat/completions", content=raw, headers=headers)
        assert refused.status_code == 429
        assert refused.json()["error"]["code"] == "spend_cap_reached"
        with proxy.context(review_id=9, attempt_id=4, label="review") as ctx:
            r = await c.post(
                ctx.base_url.removeprefix(proxy.url) + "/chat/completions",
                content=raw,
                headers=headers,
            )
    assert r.status_code == 200 and len(fake.requests) == 1  # only the review was sent
    assert estimates[0][0] != "review" and estimates[0][1] == pytest.approx(as_any_call)
    assert estimates[1] == ("review", pytest.approx(as_review))
    assert spend._state.reservations == {}  # settled
    store.close()


# --------------------------------------------------------------------------- provider error text


async def test_provider_error_text_is_on_the_span_and_recording_and_bounded(fake, spans, tmp_path):
    long = "This model is overloaded right now. " + "x" * 3000
    fake.fail_next(529, {"type": "error", "error": {"type": "overloaded_error", "message": long}})
    proxy = make_proxy(fake)
    with (
        tracing.ticket_span(1),
        tracing.attempt_span(2, variant_id="v", model="claude", tier=3, trigger="first"),
        tracing.Recorder(tmp_path / "rec", 1, 2) as rec,
    ):
        async with client_for(proxy) as c:
            r = await c.post("/a/2/v1/chat/completions", json=chat("claude"))
    assert r.status_code == 529 and r.content == fake.sent[-1]  # passed through unchanged
    (s,) = llm_spans(spans)
    msg = s.attributes["llm.error.message"]
    assert msg.startswith("This model is overloaded right now.") and len(msg) <= 500
    assert s.status.description == f"upstream HTTP 529: {msg}"
    assert "output.value" not in s.attributes or s.attributes["output.value"] == ""
    (row,) = [x for x in _raw_rows(rec.path) if x["kind"] == "llm"]
    assert row["stop_reason"] == "error" and row["text"] == ""
    assert row["raw_content"] == [{"type": "error", "text": msg}]


async def test_non_json_error_body_is_kept_as_text(fake, spans):
    async def html(request):
        return httpx.Response(502, content=b"<html>Bad gateway\n</html>")

    proxy = ModelProxy(MODELS, transport=httpx.MockTransport(html))
    async with client_for(proxy) as c:
        r = await c.post("/v1/chat/completions", json=chat())
    assert r.status_code == 502 and r.content == b"<html>Bad gateway\n</html>"
    (s,) = llm_spans(spans)
    assert s.attributes["llm.error.message"] == "<html>Bad gateway </html>"


async def test_upstream_echoing_the_key_leaks_it_nowhere(
    fake, spans, tmp_path, caplog, fake_keychain
):
    caplog.set_level(logging.DEBUG)
    key = fake_keychain[("foreman-inator", "anthropic")]
    other = "sk-ant-other-" + secrets.token_hex(12)
    echo = (
        f"invalid x-api-key: {key}. You sent Authorization: Bearer {key} "
        f'(headers {{"authorization": "Bearer {other}", "x-api-key": "{other}"}})'
    )
    fake.fail_next(401, {"error": {"type": "authentication_error", "message": echo}})
    fake.fail_next(400, {"error": {"message": f"`temperature` bad for key {key}"}})
    proxy = make_proxy(fake)
    bodies = []
    with (
        tracing.ticket_span(1),
        tracing.attempt_span(2, variant_id="v", model="claude", tier=3, trigger="first"),
        tracing.Recorder(tmp_path / "rec", 1, 2) as rec,
    ):
        async with client_for(proxy) as c:
            for stream in (False, True):
                r = await c.post("/a/2/v1/chat/completions", json=chat("claude", stream=stream))
                bodies.append(r.content)
    assert fake.requests[0].headers["authorization"] == f"Bearer {key}"
    assert b"[redacted]" in bodies[0]  # the rest of the error still reaches the client
    everything = [json.dumps(dict(s.attributes), default=str) for s in spans.get_finished_spans()]
    everything += [s.status.description or "" for s in spans.get_finished_spans()]
    everything += [b.decode() for b in bodies]
    everything += [rec.path.read_bytes().hex(), json.dumps(_raw_rows(rec.path))]
    everything += [r.getMessage() for r in caplog.records]
    assert not any(key in text for text in everything)
    # anything else that looks like a credential is scrubbed from what the proxy stores
    # (the client's own copy of the error body is the provider's, minus our key)
    stored = [t for t in everything if t not in {b.decode() for b in bodies}]
    assert not any(other in text for text in stored)
    msgs = [s.attributes["llm.error.message"] for s in llm_spans(spans)]
    assert "invalid x-api-key: [redacted]" in msgs[0]


def test_refused_param_matcher_rules():
    from foreman_inator.proxy.server import DROPPABLE_PARAMS, refused_param

    sent = {"model": "m", "messages": [], "temperature": 0, "max_tokens": 5}
    assert refused_param(400, DEPRECATED, sent) == "temperature"
    assert refused_param(400, DEPRECATED, {"model": "m"}) is None  # not sent
    assert refused_param(422, DEPRECATED, sent) is None
    assert refused_param(400, {"error": "temperature unsupported"}, sent) is None
    assert DROPPABLE_PARAMS.isdisjoint(
        {"model", "messages", "tools", "max_tokens", "max_completion_tokens", "stop"}
    )


# --------------------------------------------------------------------------- a shared model id

ZAI = "https://api.z.ai/api/coding/paas/v4"


def _glm(name: str, tier: int, **kw) -> ModelEndpoint:
    return ModelEndpoint(name, tier, "cloud", "glm-5.4", ZAI, "glm", kw.pop("ref", key_ref("glm")),
                         plan_usd_month=18.0, plan_tier="lite", **kw)  # fmt: skip


async def test_a_model_id_two_interchangeable_names_share_is_forwarded(fake, fake_keychain):
    """Seen live (2026-12-04): with "glm-small" (tier 1) and "glm" (tier 2) both glm-5.4,
    OpenCode asked for "glm-5.4" and every call was refused as not configured."""
    fake_keychain[("foreman-inator", "glm")] = key = "zai-fake-" + secrets.token_hex(8)
    proxy = ModelProxy((_glm("glm-small", 1), _glm("glm", 2)), transport=fake.transport)
    async with client_for(proxy) as c:
        r = await c.post("/a/1/v1/chat/completions", json=chat("glm-5.4"))
    assert r.status_code == 200, r.text
    (sent,) = fake.requests
    assert sent.url == f"{ZAI}/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {key}"
    assert sent.json["model"] == "glm-5.4"


@pytest.mark.parametrize(
    "other",
    [
        _glm("glm-b", 2, ref=key_ref("glm-other")),  # another key
        ModelEndpoint("glm-b", 2, "cloud", "glm-5.4", "https://other.example/v1", "glm",
                      key_ref("glm"), plan_usd_month=18.0, plan_tier="lite"),  # elsewhere
        ModelEndpoint("glm-b", 2, "cloud", "glm-5.4", ZAI, "glm", key_ref("glm")),  # metered
    ],
)  # fmt: skip
async def test_a_shared_model_id_is_refused_when_the_names_differ_in_routing_key_or_billing(
    fake, fake_keychain, other
):
    fake_keychain[("foreman-inator", "glm")] = "zai-fake-" + secrets.token_hex(8)
    proxy = ModelProxy((_glm("glm-small", 1), other), transport=fake.transport)
    async with client_for(proxy) as c:
        r = await c.post("/a/1/v1/chat/completions", json=chat("glm-5.4"))
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "model_not_found"
    assert fake.requests == []


async def test_a_local_and_an_off_mac_model_sharing_an_id_stay_refused(fake):
    """MODELS lists "qwen-small" (loopback) and "sneaky" (another host) with one id."""
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        r = await c.post("/a/1/v1/chat/completions", json=chat("qwen3.6:35b-a3b"))
    assert r.status_code == 404 and fake.requests == []


async def test_opencode_2_5s_output_cap_also_goes_as_max_tokens(fake, spans):
    """OpenCode 2.5 sends only ``max_completion_tokens`` on the OpenAI wire (seen on the
    real 2.5.0 server); z.ai and Ollama document only ``max_tokens``. The proxy forwards
    both with the same value, and leaves a request that already names ``max_tokens``."""
    proxy = make_proxy(fake)
    async with client_for(proxy) as c:
        fake.queue_reply("ok", tokens=(5, 2))
        r = await c.post("/a/42/v1/chat/completions", json=chat(max_completion_tokens=64000))
        assert r.status_code == 200
        up = fake.requests[-1].json
        assert (up["max_tokens"], up["max_completion_tokens"]) == (64000, 64000)
        fake.queue_reply("ok", tokens=(5, 2))
        await c.post("/a/42/v1/chat/completions", json=chat(max_tokens=100))
        assert "max_completion_tokens" not in fake.requests[-1].json
        assert fake.requests[-1].json["max_tokens"] == 100


# --------------------------------------------------------------------------- reasoning effort


def _with_effort(effort: str = "high") -> tuple[ModelEndpoint, ...]:
    return tuple(replace(m, reasoning_effort=effort) if m.name == "claude" else m for m in MODELS)


async def test_a_models_reasoning_effort_goes_on_its_writer_and_chat_calls(fake, spans):
    """#187: reasoning is billed as output and glm-5.4 defaults to ``max``. A model's
    configured ``reasoning_effort`` is added to what is forwarded for a writer run."""
    proxy = ModelProxy(_with_effort(), transport=fake.transport)
    async with client_for(proxy) as c:
        fake.queue_reply("ok", tokens=(5, 2))
        r = await c.post("/a/42/v1/chat/completions", json=chat("claude"))
        assert r.status_code == 200
        assert fake.requests[-1].json["reasoning_effort"] == "high"
        # what the client itself asked for wins
        fake.queue_reply("ok", tokens=(5, 2))
        await c.post("/a/42/v1/chat/completions", json=chat("claude", reasoning_effort="low"))
        assert fake.requests[-1].json["reasoning_effort"] == "low"
        # a model without the setting gets nothing new
        fake.queue_reply("ok", tokens=(5, 2))
        await c.post("/a/42/v1/chat/completions", json=chat("qwen-small"))
        assert "reasoning_effort" not in fake.requests[-1].json
    (first, *_rest) = llm_spans(spans)
    assert "reasoning_effort" not in first.attributes.get("input.value", "")  # the client's body


async def test_router_review_and_other_one_shot_calls_never_get_the_effort(fake):
    proxy = ModelProxy(_with_effort(), transport=fake.transport)
    async with client_for(proxy) as c:
        fake.queue_reply("ok", tokens=(5, 2))
        r = await c.post("/v1/chat/completions", json=chat("claude"))  # no attempt context
        assert r.status_code == 200 and "reasoning_effort" not in fake.requests[-1].json
        with proxy.context(attempt_id=42, review_id=7, label="review") as ctx:
            fake.queue_reply("ok", tokens=(5, 2))
            r = await c.post(f"{ctx.base_url}/chat/completions", json=chat("claude"))
            assert r.status_code == 200 and "reasoning_effort" not in fake.requests[-1].json


async def test_a_model_that_refuses_the_effort_still_gets_the_call(fake, caplog):
    """The proxy added the field, so it may drop it (a client's own is never dropped)."""
    refusal = {"error": {"message": "Unsupported parameter: 'reasoning_effort' is not supported."}}
    fake.refuse_param("reasoning_effort", times=None, body=refusal)
    proxy = ModelProxy(_with_effort(), transport=fake.transport)
    async with client_for(proxy) as c:
        r = await c.post("/a/42/v1/chat/completions", json=chat("claude"))
        assert r.status_code == 200
        first, second = fake.requests
        assert first.json["reasoning_effort"] == "high" and "reasoning_effort" not in second.json
        r2 = await c.post("/a/42/v1/chat/completions", json=chat("claude"))  # dropped up front
        assert r2.status_code == 200 and len(fake.requests) == 3
        assert "reasoning_effort" not in fake.requests[2].json
    assert len([x for x in caplog.records if "refuses 'reasoning_effort'" in x.getMessage()]) == 1


async def test_a_dropped_effort_is_named_on_the_call_span_and_the_response_header(fake, spans):
    """#206: the attempt's recording says what the model was configured with, so a call
    the proxy dropped it for says so: ``llm.dropped_params`` on the span (the resend, then
    the calls that drop it up front) and ``x-fman-dropped-params`` on the response."""
    refusal = {"error": {"message": "Unsupported parameter: 'reasoning_effort' is not supported."}}
    fake.refuse_param("reasoning_effort", times=None, body=refusal)
    proxy = ModelProxy(_with_effort(), transport=fake.transport)
    async with client_for(proxy) as c:
        r = await c.post("/a/42/v1/chat/completions", json=chat("claude"))  # sent, refused, resent
        r2 = await c.post("/a/42/v1/chat/completions", json=chat("claude"))  # dropped up front
    assert r.status_code == 200 and r.headers["x-fman-dropped-params"] == "reasoning_effort"
    assert r2.status_code == 200 and r2.headers["x-fman-dropped-params"] == "reasoning_effort"
    s, s2 = llm_spans(spans)
    assert s.attributes["llm.dropped_params"] == "reasoning_effort"
    assert s.attributes["llm.resends"] == 1 and s.status.is_ok
    assert s2.attributes["llm.dropped_params"] == "reasoning_effort"
    assert "llm.resends" not in s2.attributes


async def test_a_call_that_kept_the_models_effort_drops_nothing(fake, spans):
    proxy = ModelProxy(_with_effort(), transport=fake.transport)
    async with client_for(proxy) as c:
        fake.queue_reply("ok", tokens=(5, 2))
        r = await c.post("/a/42/v1/chat/completions", json=chat("claude"))
    assert r.status_code == 200 and fake.requests[-1].json["reasoning_effort"] == "high"
    assert "x-fman-dropped-params" not in r.headers
    (s,) = llm_spans(spans)
    assert "llm.dropped_params" not in s.attributes


async def test_a_clients_own_refused_effort_is_not_dropped(fake):
    refusal = {"error": {"message": "Unsupported parameter: 'reasoning_effort' is not supported."}}
    fake.refuse_param("reasoning_effort", times=None, body=refusal)
    proxy = make_proxy(fake)  # no model sets it: the client sent it
    async with client_for(proxy) as c:
        r = await c.post("/a/42/v1/chat/completions", json=chat("claude", reasoning_effort="high"))
    assert r.status_code == 400 and len(fake.requests) == 1
