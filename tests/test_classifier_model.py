"""``classifier_model``: a local model that routes, checks clarity and labels failures
without being a writer rung, so every tier can be cloud."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import httpx
import pytest

from fakes.models import FakeModels
from foreman_inator import config as cfgmod
from foreman_inator.config import Config, ConfigError
from foreman_inator.proxy.server import ModelProxy
from foreman_inator.routing import escalation, profile, rules
from foreman_inator.setup import deps
from foreman_inator.tickets import clarify
from foreman_inator.worker import ollama_watch_for
from foreman_inator.worker_status import local_ollama_host

_INKLING, GLM, *CLAUDE = cfgmod.default_models()
CLOUD = (dataclasses.replace(GLM, name="glm-small", tier=1), GLM, *CLAUDE)
CFG = Config(models=CLOUD, classifier_model="inkling-2-mini")
TICKET = SimpleNamespace(id=1, title="Fix a typo", request="In the README.", repo="you/p")


def test_it_round_trips_and_is_served_but_never_a_rung():
    cfgmod.save(CFG)
    assert cfgmod.load() == CFG
    clf = CFG.classifier()
    assert clf is not None and clf.kind == "local" and clf in CFG.proxy_models()
    assert "inkling-2-mini" not in {r.model for r in escalation.build_ladder(CFG.models)}
    assert rules.default_classifier(CFG) == clf
    assert rules.default_classifier(Config(models=CLOUD)) is None


def test_a_configured_local_model_is_used_as_it_is():
    cfg = Config(classifier_model="inkling-2-mini")
    assert cfg.classifier() is cfg.models[0]
    assert len(cfg.proxy_models()) == len(cfg.models) + 1  # only the embedder is added


@pytest.mark.parametrize(
    "kw",
    [
        {"classifier_model": "glm"},
        {"classifier_model": " "},
        {"classifier_model": "embeddinggemma"},
        {"classifier_base_url": "https://example.com/v1"},
    ],
)
def test_bad_values_are_refused(kw):
    with pytest.raises(ConfigError, match="classifier_"):
        Config(**kw)


def test_route_and_clarify_call_it_when_every_tier_is_cloud():
    fake = FakeModels()
    proxy = ModelProxy(CFG.proxy_models(), transport=fake.transport).start()
    try:
        fake.queue_reply("small")
        r = rules.route(TICKET, config=CFG, proxy=proxy)
        assert (r.tier, r.source, r.classifier) == (1, "classifier", "inkling-2-mini")
        fake.queue_reply("clear")
        c = clarify.assess(TICKET, config=CFG, proxy=proxy)
        assert isinstance(c, clarify.Clear) and "fallback" not in c.reason
        assert {q.json["model"] for q in fake.requests} == {"inkling-2-mini"}
        assert all(q.url.startswith(cfgmod.OLLAMA_URL) for q in fake.requests)
    finally:
        proxy.stop()


def test_setup_and_status_look_at_its_ollama():
    cfg = dataclasses.replace(CFG, classifier_base_url="http://127.0.0.1:9999/v1")
    assert local_ollama_host(cfg) == cfg.classifier_base_url
    assert "9999" in ollama_watch_for(cfg).host
    checks = deps.check_models(
        CFG, transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"models": []}))
    )
    assert "classifier model: inkling-2-mini" in {c.name for c in checks if not c.ok}


def test_explore_rate_zero_turns_exploring_off_for_every_profile():
    thrifty = profile.Limits(explore_rate=profile.EXPLORE_RATE_THRIFTY)
    assert profile.explore_rate(thrifty, 0.0) == 0.0
    assert profile.explore_rate(thrifty, 0.1) == profile.EXPLORE_RATE_THRIFTY
