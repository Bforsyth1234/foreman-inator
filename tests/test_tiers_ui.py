"""The tiers page: models and providers per tier (todo #74, GH #63)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from foreman_inator import config, paths
from foreman_inator.config import Config, ModelEndpoint, key_ref
from foreman_inator.db.store import Store
from foreman_inator.metrics import forms
from foreman_inator.metrics import tiers_ui as ui
from foreman_inator.metrics.web import LoopbackHostOnly

BASE = "http://127.0.0.1:8642"
TOKEN = "page-token"
LOCAL_URL = "http://127.0.0.1:11434/v1"
CLOUD_URL = "https://a.example.invalid/v1"
SECRET = "fake-" + "k3y-" + "generated-at-test-time-0123456789"


class FakeKeyring:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def set_password(self, service: str, name: str, value: str) -> None:
        self.store[(service, name)] = value

    def get_password(self, service: str, name: str) -> str | None:
        return self.store.get((service, name))


@pytest.fixture(autouse=True)
def fake_keyring(monkeypatch: pytest.MonkeyPatch) -> FakeKeyring:
    fake = FakeKeyring()
    monkeypatch.setattr(config.keyring, "set_password", fake.set_password)
    monkeypatch.setattr(config.keyring, "get_password", fake.get_password)
    return fake


def make_config() -> Config:
    return Config(
        app_id=1,
        allowed_users=("brooks",),
        repos=("acme/widgets",),
        models=(
            ModelEndpoint("w-one", 1, "local", "w-one-up", LOCAL_URL, "fam-w"),
            ModelEndpoint("w-alt", 1, "local", "w-alt-up", LOCAL_URL, "fam-w"),
            ModelEndpoint("w-two", 2, "local", "w-two-up", LOCAL_URL, "fam-w2"),
            ModelEndpoint(
                "rev-x", 3, "cloud", "rev-x-up", "https://x.example.invalid/v1", "fam-x",
                key_ref("x"),
            ),
        ),
        reviewer_models=("rev-x",),
    )  # fmt: skip


@pytest.fixture
def cfg_path() -> Path:
    config.save(make_config())
    return paths.config_path()


def make_client(probe: Any = None, store_key: Any = None) -> TestClient:
    routes = ui.routes(
        paths.db_path(), guard=forms.FormGuard(TOKEN), probe=probe, store_key=store_key
    )
    return TestClient(LoopbackHostOnly(Starlette(routes=routes)), base_url=BASE)


def post(c: TestClient, path: str, data: dict[str, str] | None = None, **kw: Any) -> Any:
    data = {"csrf_token": TOKEN, **(data or {})}
    headers = {"origin": BASE, **kw.pop("headers", {})}
    return c.post(path, data=data, headers=headers, **kw)


def names(cfg: Config, tier: int) -> list[str]:
    return [m.name for m in cfg.models_for_tier(tier)]


NEW = {
    "original": "",
    "name": "glm-b",
    "tier": "2",
    "kind": "cloud",
    "model": "glm-5.3",
    "base_url": config.GLM_URL,
    "wire": "openai",
    "family": "glm",
    "key_name": "glm-b",
    "api_key": "",
}


# =========================================================================== round trips


def test_add_reorder_and_remove_round_trip_through_config_load(cfg_path: Path) -> None:
    c = make_client()
    r = post(c, "/tiers/endpoint", {**NEW, "api_key": SECRET, "vision": "1"})
    assert r.status_code == 200, r.text
    cfg = config.load()
    assert names(cfg, 2) == ["w-two", "glm-b"]
    added = cfg.model("glm-b")
    assert (added.kind, added.wire, added.family, added.vision) == ("cloud", "openai", "glm", True)
    assert added.api_key_ref == key_ref("glm-b")

    assert post(c, "/tiers/endpoint/move", {"name": "glm-b", "dir": "up"}).status_code == 200
    assert names(config.load(), 2) == ["glm-b", "w-two"]
    assert names(config.load(), 1) == ["w-one", "w-alt"]  # other tiers untouched
    post(c, "/tiers/endpoint/move", {"name": "w-alt", "dir": "up"})
    assert names(config.load(), 1) == ["w-alt", "w-one"]

    assert post(c, "/tiers/endpoint/remove", {"name": "w-two"}).status_code == 200
    assert names(config.load(), 2) == ["glm-b"]


def test_edit_renames_and_follows_into_reviewer_models(cfg_path: Path) -> None:
    c = make_client()
    form = {"original": "rev-x", "name": "rev-y", "tier": "3", "kind": "cloud",
            "model": "rev-y-up", "base_url": "https://x.example.invalid/v1", "wire":
            "anthropic", "family": "fam-x", "key_name": "x"}  # fmt: skip
    assert post(c, "/tiers/endpoint", form).status_code == 200
    cfg = config.load()
    assert cfg.reviewer_models == ("rev-y",)
    assert cfg.model("rev-y").wire == "anthropic"
    assert [m.name for m in cfg.models] == ["w-one", "w-alt", "w-two", "rev-y"]


def test_edit_keeps_the_keys_the_form_does_not_show(cfg_path: Path) -> None:
    cfg = make_config()
    rev = replace(cfg.model("rev-x"), plan_usd_month=18.0, plan_tier="pro",
                  attempt_budget_usd=3.0)  # fmt: skip
    config.save(replace(cfg, models=(*cfg.models[:3], rev)))
    c = make_client()
    form = {"original": "rev-x", "name": "rev-x", "tier": "3", "kind": "cloud",
            "model": "rev-x-up2", "base_url": "https://x.example.invalid/v1", "wire":
            "openai", "family": "fam-x", "key_name": "x"}  # fmt: skip
    assert post(c, "/tiers/endpoint", form).status_code == 200
    got = config.load().model("rev-x")
    assert got.model == "rev-x-up2"  # the form's change is made
    assert (got.plan_usd_month, got.plan_tier, got.attempt_budget_usd) == (18.0, "pro", 3.0)


def test_invalid_change_is_refused_with_config_loads_message_and_file_unchanged(
    cfg_path: Path, fake_keyring: FakeKeyring
) -> None:
    before = cfg_path.read_bytes()
    c = make_client()
    bad = {**NEW, "base_url": "http://plain.example.invalid/v1", "api_key": SECRET}
    r = post(c, "/tiers/endpoint", bad)
    assert r.status_code == 400
    with pytest.raises(config.ConfigError) as exc:  # what `config.load` says
        ui.validated(ui.put_endpoint(config.load(), ui.endpoint_from_form(bad)))
    assert "a cloud base_url must use https" in str(exc.value)
    assert str(exc.value).replace("'", "&#x27;") in r.text
    assert cfg_path.read_bytes() == before
    assert fake_keyring.store == {}  # a refused change stores no key either
    # The last endpoint of a tier cannot go (config.load: "tier 3 has no model").
    r = post(c, "/tiers/endpoint/remove", {"name": "rev-x"})
    assert r.status_code == 400 and "tier 3 has no model" in r.text
    assert cfg_path.read_bytes() == before


def test_reviewer_order_is_edited_on_the_same_page(cfg_path: Path) -> None:
    c = make_client()
    post(c, "/tiers/reviewers", {"action": "add", "name": "w-two"})
    assert config.load().reviewer_models == ("rev-x", "w-two")
    post(c, "/tiers/reviewers", {"action": "up", "name": "w-two"})
    assert config.load().reviewer_models == ("w-two", "rev-x")
    post(c, "/tiers/reviewers", {"action": "remove", "name": "rev-x"})
    assert config.load().reviewer_models == ("w-two",)
    assert post(c, "/tiers/reviewers", {"action": "order", "reviewer_order": "cheapest"}
                ).status_code == 200  # fmt: skip
    assert config.load().reviewer_order == "cheapest"
    r = post(c, "/tiers/reviewers", {"action": "order", "reviewer_order": "random"})
    assert r.status_code == 400 and "reviewer_order must be one of" in r.text
    assert config.load().reviewer_order == "cheapest"


# =========================================================================== keys


def test_key_lands_in_keychain_and_never_in_the_html_or_config(
    cfg_path: Path, fake_keyring: FakeKeyring
) -> None:
    c = make_client()
    r = post(c, "/tiers/endpoint", {**NEW, "api_key": SECRET})
    assert r.status_code == 200
    assert fake_keyring.store == {("foreman-inator", "glm-b"): SECRET}
    assert SECRET not in cfg_path.read_text()
    assert SECRET not in r.text
    for url in ("/tiers", "/tiers?edit=glm-b", "/tiers?preset=glm"):
        page = c.get(url).text
        assert SECRET not in page
        assert '<input type="password" name="api_key" autocomplete="off">' in page
    assert "key set (glm-b)" in c.get("/tiers").text
    assert "no key (x)" in c.get("/tiers").text


def test_blank_key_on_edit_keeps_the_stored_key(cfg_path: Path, fake_keyring: FakeKeyring) -> None:
    c = make_client()
    post(c, "/tiers/endpoint", {**NEW, "api_key": SECRET})
    post(c, "/tiers/endpoint", {**NEW, "original": "glm-b", "model": "glm-5.4"})
    assert fake_keyring.store == {("foreman-inator", "glm-b"): SECRET}
    assert config.load().model("glm-b").model == "glm-5.4"


def test_page_uses_the_cli_key_helper(cfg_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default ``store_key`` is ``config.set_key``, what `fman config set-key` calls."""
    calls: list[str] = []
    real = config.set_key

    def spy(name: str, value: str) -> str:
        calls.append(name)
        return real(name, value)

    monkeypatch.setattr(config, "set_key", spy)
    post(make_client(), "/tiers/endpoint", {**NEW, "api_key": SECRET})
    assert calls == ["glm-b"]


# =========================================================================== presets


@pytest.mark.parametrize(
    ("preset", "base", "wire", "family", "kind"),
    [
        ("ollama", config.OLLAMA_URL, "openai", "", "local"),
        ("glm", config.GLM_URL, "openai", "glm", "cloud"),
        ("anthropic", config.ANTHROPIC_URL, "anthropic", "claude", "cloud"),
        ("openai", "https://", "openai", "", "cloud"),
    ],
)
def test_presets_fill_the_form(cfg_path: Path, preset, base, wire, family, kind) -> None:
    page = make_client().get(f"/tiers?preset={preset}").text
    assert f'name="base_url" value="{base}"' in page
    assert f'<option value="{wire}" selected>' in page
    assert f'name="family" value="{family}"' in page
    assert f'<option value="{kind}" selected>' in page


# =========================================================================== warnings


def test_warns_when_writers_share_the_only_reviewers_family(cfg_path: Path) -> None:
    cfg = make_config()
    same = Config(
        models=tuple(m if m.name != "rev-x" else replace(m, family="fam-w") for m in cfg.models),
        reviewer_models=("rev-x",),
    )  # fmt: skip
    warns = ui.tier_warnings(same)
    assert any("Tier 1: w-one" in w and "invariant 7f" in w for w in warns)
    assert not any("w-two" in w for w in warns)  # fam-w2 has a reviewer of another family
    config.save(same)
    assert "invariant 7f" in make_client().get("/tiers").text
    assert [w.split(":")[0] for w in ui.tier_warnings(make_config())] == ["Tier 3"]  # rev-x itself


def test_warns_when_a_local_only_repo_has_no_tier_left(cfg_path: Path) -> None:
    with Store(paths.db_path()) as s:
        s.set_cloud("acme/widgets", False)
    c = make_client()
    assert "local-only repos" not in c.get("/tiers").text
    cloud = Config(
        models=(
            ModelEndpoint("c1", 1, "cloud", "c1", CLOUD_URL, "fa", key_ref("a")),
            ModelEndpoint("c2", 2, "cloud", "c2", CLOUD_URL, "fb", key_ref("a")),
            ModelEndpoint("c3", 3, "cloud", "c3", CLOUD_URL, "fc", key_ref("a")),
        ),
        reviewer_models=("c2", "c1"),
    )  # fmt: skip
    config.save(cloud)
    page = c.get("/tiers").text
    assert "local-only repos (acme/widgets) would have no tier" in page
    assert ui.tier_warnings(cloud) == []  # no local-only repo, no warning


# =========================================================================== guard


def test_post_without_token_or_from_a_foreign_origin_is_refused(cfg_path: Path) -> None:
    before = cfg_path.read_bytes()
    c = make_client()
    r = c.post("/tiers/endpoint/remove", data={"name": "w-alt"}, headers={"origin": BASE})
    assert r.status_code == 403
    r = post(c, "/tiers/endpoint/remove", {"name": "w-alt"},
             headers={"origin": "http://evil.example"})  # fmt: skip
    assert r.status_code == 403
    assert cfg_path.read_bytes() == before


def test_everything_from_config_is_escaped(cfg_path: Path) -> None:
    cfg = make_config()
    evil = ModelEndpoint("w-three", 1, "local", "<script>x</script>", LOCAL_URL, "fam<b>")
    config.save(Config(models=(*cfg.models, evil), reviewer_models=cfg.reviewer_models))
    page = make_client().get("/tiers").text
    assert "<script>x</script>" not in page and "&lt;script&gt;" in page
    assert "fam<b>" not in page
    # GH #207: the reasoning effort a tier row names (config validation would refuse
    # this value, so the row is rendered on its own) is escaped like the rest.
    row = ui._endpoint_row(
        forms.FormGuard(TOKEN), replace(evil, reasoning_effort="<b>&"), True, True
    )
    assert "reasoning effort <b>&" not in row and "reasoning effort &lt;b&gt;&amp;" in row


# =========================================================================== test button


def chat_ok(text: str = "ok") -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1}}  # fmt: skip


def test_probe_goes_through_the_proxy_and_reports_the_reply(cfg_path: Path) -> None:
    seen: list[httpx.Request] = []

    def upstream(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=chat_ok("ok"))

    cfg = make_config()
    res = ui.probe_endpoint(cfg, cfg.model("w-one"), transport=httpx.MockTransport(upstream))
    assert res == ui.Probe(True, "ok")
    (req,) = seen
    assert str(req.url) == f"{LOCAL_URL}/chat/completions"
    body = json.loads(req.content)
    assert body["model"] == "w-one-up"  # the proxy rewrote the config name
    assert body["max_tokens"] == ui.PROBE_MAX_TOKENS


def test_probe_reports_a_refused_key_as_an_error(cfg_path: Path, fake_keyring: FakeKeyring) -> None:
    config.set_key("x", SECRET)
    with Store(paths.db_path()):
        pass

    def upstream(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == f"Bearer {SECRET}"
        return httpx.Response(
            401, json={"error": {"message": "Invalid API key provided", "type": "auth"}}
        )

    cfg = make_config()
    res = ui.probe_endpoint(cfg, cfg.model("rev-x"), store_path=paths.db_path(),
                            transport=httpx.MockTransport(upstream))  # fmt: skip
    assert not res.ok
    assert "HTTP 401" in res.text and "Invalid API key provided" in res.text
    assert SECRET not in res.text


def test_probe_of_a_cloud_model_needs_the_database(cfg_path: Path) -> None:
    cfg = make_config()
    res = ui.probe_endpoint(
        cfg,
        cfg.model("rev-x"),
        store_path=paths.db_path(),
        transport=httpx.MockTransport(lambda r: httpx.Response(500)),
    )
    assert not res.ok and "No database yet" in res.text


def test_test_button_shows_failure_and_success(cfg_path: Path) -> None:
    results = {"w-one": ui.Probe(True, "ok"), "rev-x": ui.Probe(False, "HTTP 401: bad key")}
    c = make_client(probe=lambda cfg, ep: results[ep.name])
    r = post(c, "/tiers/endpoint/test", {"name": "rev-x"})
    assert r.status_code == 502 and "Test of rev-x FAILED: HTTP 401: bad key" in r.text
    r = post(c, "/tiers/endpoint/test", {"name": "w-one"})
    assert r.status_code == 200 and "Test of w-one: OK" in r.text


# =========================================================================== reasoning effort


def edit_form(m: ModelEndpoint, **changes: str) -> dict[str, str]:
    """What the Edit form posts for ``m``, as the browser sends it."""
    form = {
        "original": m.name,
        "name": m.name,
        "tier": str(m.tier),
        "kind": m.kind,
        "model": m.model,
        "base_url": m.base_url,
        "wire": m.wire,
        "family": m.family,
        "key_name": (m.api_key_ref or "").removeprefix(config.KEY_REF_PREFIX),
        "reasoning_effort": m.reasoning_effort or "",
    }
    form.update(changes)
    return form


def with_effort(cfg: Config, name: str, effort: str | None) -> Config:
    """``cfg`` with model ``name``'s ``reasoning_effort`` set to ``effort``."""
    models = tuple(replace(m, reasoning_effort=effort) if m.name == name else m for m in cfg.models)
    return replace(cfg, models=models)


def test_the_form_offers_every_effort_with_the_current_one_selected(cfg_path: Path) -> None:
    config.save(with_effort(make_config(), "rev-x", "high"))
    page = make_client().get("/tiers?edit=rev-x").text
    assert '<select name="reasoning_effort">' in page
    assert '<option value="" selected>' not in page  # "Provider default" is not it
    assert '<option value="high" selected>high</option>' in page
    for effort in config.REASONING_EFFORTS:  # every name config.toml takes, as its value
        assert f'<option value="{effort}"' in page
    assert '<option value="">Provider default</option>' in page
    # A model without one shows the provider's default as selected...
    page = make_client().get("/tiers?edit=w-one").text
    assert '<option value="" selected>Provider default</option>' in page
    # ...and the hint says what less reasoning costs and when a change applies.
    assert "fewer credits" in page and "first-try pass rate" in page
    assert "worker restarts" in page
    # The tier table names the value of the model that has one, and only that model.
    table = make_client().get("/tiers").text
    assert "family fam-x, reasoning effort high" in table
    assert "family fam-w</td>" in table and "family fam-w2</td>" in table


def test_saving_a_choice_writes_it_to_config_toml(cfg_path: Path) -> None:
    c = make_client()
    r = post(c, "/tiers/endpoint", edit_form(config.load().model("rev-x"), reasoning_effort="low"))
    assert r.status_code == 200, r.text
    assert config.load().model("rev-x").reasoning_effort == "low"
    assert 'reasoning_effort = "low"' in cfg_path.read_text()
    # A new endpoint's choice is saved with it.
    r = post(c, "/tiers/endpoint", {**NEW, "reasoning_effort": "xhigh"})
    assert r.status_code == 200, r.text
    assert config.load().model("glm-b").reasoning_effort == "xhigh"


def test_provider_default_removes_the_key_and_other_saves_keep_the_value(cfg_path: Path) -> None:
    config.save(with_effort(make_config(), "rev-x", "high"))
    c = make_client()
    # Saving another field with the choice as it was keeps the value...
    form = edit_form(config.load().model("rev-x"), model="rev-x-up2")
    assert post(c, "/tiers/endpoint", form).status_code == 200
    got = config.load().model("rev-x")
    assert (got.model, got.reasoning_effort) == ("rev-x-up2", "high")
    # ...as does a form that does not post the field at all.
    del form["reasoning_effort"]
    assert post(c, "/tiers/endpoint", form).status_code == 200
    assert config.load().model("rev-x").reasoning_effort == "high"
    # "Provider default" removes the key from config.toml.
    r = post(c, "/tiers/endpoint", edit_form(config.load().model("rev-x"), reasoning_effort=""))
    assert r.status_code == 200, r.text
    assert config.load().model("rev-x").reasoning_effort is None
    assert "reasoning_effort" not in cfg_path.read_text()


def test_an_unknown_effort_is_refused_and_nothing_is_written(cfg_path: Path) -> None:
    before = cfg_path.read_bytes()
    form = edit_form(config.load().model("rev-x"), reasoning_effort="ultra")
    r = post(make_client(), "/tiers/endpoint", form)
    assert r.status_code == 400
    assert "Not saved:" in r.text
    assert (
        "model &#x27;rev-x&#x27;: reasoning_effort must be one of"
        " minimal, low, medium, high, xhigh, max" in r.text
    )
    assert "ultra" not in r.text  # the refused value is not echoed
    assert cfg_path.read_bytes() == before
