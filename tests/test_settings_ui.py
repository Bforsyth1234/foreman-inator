"""The settings page (todo #73, GH #62): edit config.toml and repo settings in the browser."""

from __future__ import annotations

import html
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import tomli_w
from starlette.applications import Starlette
from starlette.testclient import TestClient

from foreman_inator import config as config_mod
from foreman_inator import paths
from foreman_inator.config import Config, ConfigError
from foreman_inator.db.store import Store
from foreman_inator.metrics import forms
from foreman_inator.metrics import settings_ui as ui
from foreman_inator.metrics.web import LoopbackHostOnly
from foreman_inator.routing import profile as prof

BASE = "http://127.0.0.1:8642"
TOKEN = "settings-token"
#: What the fake App installation can see (GitHub's spelling).
SEEN = ["acme/widgets", "acme/gadgets", "Acme/Gizmos"]


@pytest.fixture
def cfg_path() -> Path:
    path = paths.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    config_mod.save(Config(allowed_users=("brooks",), repos=("acme/widgets",)), path)
    return path


@pytest.fixture
def db() -> Path:
    db = paths.db_path()
    with Store(db):
        pass
    return db


@pytest.fixture
def client(cfg_path: Path, db: Path) -> TestClient:
    routes = ui.routes(
        db, config_path=cfg_path, guard=forms.FormGuard(TOKEN), access=lambda cfg: SEEN
    )
    return TestClient(LoopbackHostOnly(Starlette(routes=routes)), base_url=BASE)


def page_form(c: TestClient) -> dict[str, str]:
    """The config form's fields as the page renders them (what a browser would send)."""
    text = c.get("/settings").text
    form = text.split('action="/settings"', 1)[1].split("</form>", 1)[0]
    out: dict[str, str] = {}
    for m in re.finditer(r'<input type="(text|hidden)" name="([^"]+)"[^>]*value="([^"]*)"', form):
        out[m.group(2)] = m.group(3)
    for m in re.finditer(r'<textarea name="([^"]+)"[^>]*>([^<]*)</textarea>', form):
        out[m.group(1)] = m.group(2)
    if re.search(r'name="status_comment" value="on" checked', form):
        out["status_comment"] = "on"
    out.pop("csrf_token", None)
    return out


def post(c: TestClient, path: str, data: dict[str, str], **kw: Any) -> Any:
    data = {"csrf_token": TOKEN, **data}
    headers = {"origin": BASE, **kw.pop("headers", {})}
    return c.post(path, data=data, headers=headers, **kw)


def load_message(path: Path, raw: dict[str, Any], tmp: Path) -> str:
    """What ``config.load`` says about ``raw`` written at ``path``'s name."""
    other = tmp / "same-name" / path.name
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text(tomli_w.dumps(raw))
    with pytest.raises(ConfigError) as info:
        config_mod.load(other)
    return str(info.value).replace(str(other), str(path))


# =========================================================================== config form


def _client_with(cfg_path: Path, db: Path, access: Any) -> TestClient:
    kw = {} if access is None else {"access": access}
    routes = ui.routes(db, config_path=cfg_path, guard=forms.FormGuard(TOKEN), **kw)
    return TestClient(LoopbackHostOnly(Starlette(routes=routes)), base_url=BASE)


def test_adding_a_repo_the_installation_cannot_see_is_refused(
    client: TestClient, cfg_path: Path
) -> None:
    before = cfg_path.read_bytes()
    f = page_form(client)
    f["repos"] = "acme/widgets\nacme/secret"
    r = post(client, "/settings", f)
    assert r.status_code == 400
    assert "cannot see acme/secret" in r.text
    assert cfg_path.read_bytes() == before


def test_an_added_repo_takes_githubs_spelling(client: TestClient, cfg_path: Path) -> None:
    f = page_form(client)
    f["repos"] = "acme/widgets\nacme/gizmos"
    r = post(client, "/settings", f)
    assert r.status_code == 200, r.text
    assert config_mod.load(cfg_path).repos == ("acme/widgets", "Acme/Gizmos")


@pytest.mark.parametrize("access", [None, "boom"], ids=["no-credentials", "github-error"])
def test_without_an_installation_check_adding_is_refused_but_removing_works(
    cfg_path: Path, db: Path, access: Any
) -> None:
    def broken(cfg: Config) -> list[str]:
        raise OSError("network down")

    c = _client_with(cfg_path, db, broken if access == "boom" else None)
    before = cfg_path.read_bytes()
    f = page_form(c)
    f["repos"] = "acme/widgets\nacme/gadgets"
    r = post(c, "/settings", f)
    assert r.status_code == 400
    assert "fman repo add" in r.text
    assert cfg_path.read_bytes() == before
    f = page_form(c)
    f["repos"] = ""
    r = post(c, "/settings", f)
    assert r.status_code == 200, r.text
    assert config_mod.load(cfg_path).repos == ()


def test_get_shows_current_values_and_the_reload_note(client: TestClient) -> None:
    r = client.get("/settings")
    assert r.status_code == 200
    assert ui.RELOAD_NOTE in r.text
    f = page_form(client)
    assert f["daily_usd"] == "5.0"
    assert f["allowed_users"] == "brooks"
    assert f["repos"] == "acme/widgets"
    assert f["status_comment"] == "on"
    assert "<script" not in r.text


def test_a_valid_save_round_trips_through_config_load_and_lists_changes(
    client: TestClient, cfg_path: Path
) -> None:
    f = page_form(client)
    f.update(
        daily_usd="3",
        monthly_usd="40.5",
        writer_timeout_seconds="1800",
        max_parallel_per_repo="2",
        max_open_prs_per_repo="0",
        allowed_users="brooks\nalice, bob",
        repos="acme/widgets\nacme/gadgets",
    )
    del f["status_comment"]  # unchecked
    r = post(client, "/settings", f)
    assert r.status_code == 200, r.text
    assert "Saved. Changed:" in r.text
    assert "spend_caps.daily_usd: 5.0 -&gt; 3.0" in r.text
    assert "repos: [acme/widgets] -&gt; [acme/widgets, acme/gadgets]" in r.text
    cfg = config_mod.load(cfg_path)
    assert cfg.spend_caps.daily_usd == 3.0
    assert cfg.spend_caps.monthly_usd == 40.5
    assert cfg.writer_timeout_seconds == 1800.0
    assert cfg.max_parallel_per_repo == 2
    assert cfg.max_open_prs_per_repo == 0
    assert cfg.allowed_users == ("brooks", "alice", "bob")
    assert cfg.repos == ("acme/widgets", "acme/gadgets")
    assert cfg.status_comment is False
    # The page now shows the saved values and nothing changes on a second save.
    again = page_form(client)
    assert again["daily_usd"] == "3.0"
    r2 = post(client, "/settings", again)
    assert "Nothing changed." in r2.text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("daily_usd", "-1"),
        ("max_parallel_per_repo", "0"),
        ("max_parallel_per_repo", "two"),
        ("writer_timeout_seconds", "-5"),
        ("repos", "not-a-repo"),
    ],
)
def test_an_invalid_value_is_refused_with_config_loads_message_and_the_file_is_unchanged(
    client: TestClient, cfg_path: Path, tmp_path: Path, field: str, value: str
) -> None:
    before = cfg_path.read_bytes()
    f = page_form(client)
    f[field] = value
    r = post(client, "/settings", f)
    assert r.status_code == 400
    assert cfg_path.read_bytes() == before
    raw = ui.apply_form(ui.read_raw(cfg_path), f)
    expected = load_message(cfg_path, raw, tmp_path)
    assert html.escape(f"Not saved: {expected}") in r.text
    assert "config.toml was not changed" in r.text
    # The user's input is shown back, escaped.
    assert value in r.text


def test_negative_cap_message_is_the_config_load_text(client: TestClient, cfg_path: Path) -> None:
    f = page_form(client)
    f["daily_usd"] = "-1"
    r = post(client, "/settings", f)
    assert f"{cfg_path}: spend_caps.daily_usd must be &gt;= 0" in r.text


def test_a_stale_page_is_refused_and_a_hand_edit_is_kept(
    client: TestClient, cfg_path: Path
) -> None:
    f = page_form(client)
    cfg = config_mod.load(cfg_path)
    from dataclasses import replace

    config_mod.save(replace(cfg, poll_interval_seconds=60), cfg_path)  # a hand edit
    hand = cfg_path.read_bytes()
    f["daily_usd"] = "1"
    r = post(client, "/settings", f)
    assert r.status_code == 409
    assert cfg_path.read_bytes() == hand


def test_post_without_token_or_from_a_foreign_origin_is_403_and_nothing_changes(
    client: TestClient, cfg_path: Path, db: Path
) -> None:
    before = cfg_path.read_bytes()
    f = page_form(client)
    f["daily_usd"] = "1"
    r = client.post("/settings", data=f, headers={"origin": BASE})
    assert r.status_code == 403
    r = post(client, "/settings", f, headers={"origin": "http://evil.example"})
    assert r.status_code == 403
    r = post(client, "/settings", {**f, "csrf_token": "wrong"})
    assert r.status_code == 403
    r = post(client, "/settings/repo", {"repo": "acme/widgets", "cloud": "off"},
             headers={"origin": "http://evil.example"})  # fmt: skip
    assert r.status_code == 403
    assert cfg_path.read_bytes() == before
    with Store(db, read_only=True) as s:
        assert s.get_repo_settings("acme/widgets") is None


def test_values_from_the_file_are_escaped(client: TestClient, cfg_path: Path) -> None:
    raw = ui.read_raw(cfg_path)
    raw["allowed_users"] = ['<script>alert("x")</script>']
    cfg_path.write_text(tomli_w.dumps(raw))
    r = client.get("/settings")
    assert '<script>alert("x")</script>' not in r.text
    assert "&lt;script&gt;" in r.text


def test_an_unreadable_file_is_shown_not_overwritten(client: TestClient, cfg_path: Path) -> None:
    cfg_path.write_text("daily_usd = [")
    r = client.get("/settings")
    assert r.status_code == 500
    assert "invalid TOML" in r.text
    assert 'action="/settings"' not in r.text
    r = post(client, "/settings", {"config_hash": ui.file_hash(cfg_path), "daily_usd": "1"})
    assert r.status_code == 400
    assert cfg_path.read_text() == "daily_usd = ["


# =========================================================================== repo form


def test_repo_settings_go_through_the_cli_store_methods(
    client: TestClient, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from foreman_inator import worker_status

    calls: list[str] = []
    real_verify, real_profile = worker_status.set_verify_command, worker_status.set_profile

    def spy_verify(*a: Any, **kw: Any) -> Any:
        calls.append("verify")
        return real_verify(*a, **kw)

    def spy_profile(*a: Any, **kw: Any) -> Any:
        calls.append("profile")
        return real_profile(*a, **kw)

    monkeypatch.setattr(worker_status, "set_verify_command", spy_verify)
    monkeypatch.setattr(worker_status, "set_profile", spy_profile)
    r = post(
        client,
        "/settings/repo",
        {
            "repo": "acme/widgets",
            "verify_command": "make test",
            "install_command": "uv sync --frozen",
            "writer_mode": "thrifty",
            "review_mode": "light",
            "cloud": "off",
        },
    )
    assert r.status_code == 200, r.text
    assert calls == ["verify", "profile"]
    assert "verify command: (none) -&gt; &#x27;make test&#x27;" in r.text
    assert "cloud models: on -&gt; off" in r.text
    with Store(db, read_only=True) as s:
        rs = s.get_repo_settings("acme/widgets")
    assert rs is not None
    assert rs.verify_command == "make test"
    assert rs.install_command == "uv sync --frozen"
    assert prof.profile_of(rs) == prof.Profile("thrifty", "light")
    assert rs.cloud is False
    # The page now shows them; clearing the verify command clears it.
    text = client.get("/settings").text
    assert 'value="make test"' in text
    r = post(client, "/settings/repo", {"repo": "acme/widgets", "verify_command": ""})
    with Store(db, read_only=True) as s:
        rs = s.get_repo_settings("acme/widgets")
    assert rs is not None and rs.verify_command is None
    assert rs.cloud is False  # fields not sent are left alone


def test_repo_form_refuses_unknown_repo_and_bad_mode(client: TestClient, db: Path) -> None:
    r = post(client, "/settings/repo", {"repo": "acme/other", "cloud": "off"})
    assert r.status_code == 400
    assert "not a watched repo" in r.text
    r = post(client, "/settings/repo", {"repo": "acme/widgets", "writer_mode": "turbo"})
    assert r.status_code == 400
    assert "unknown writer mode" in r.text
    with Store(db, read_only=True) as s:
        assert s.get_repo_settings("acme/other") is None
        assert s.get_repo_settings("acme/widgets") is None


def test_repo_values_are_escaped(client: TestClient, db: Path) -> None:
    with Store(db) as s:
        s.set_verify_command("acme/widgets", '"><script>x</script>')
    text = client.get("/settings").text
    assert "<script>x</script>" not in text
    assert "&quot;&gt;&lt;script&gt;" in text


def test_nav_entry_and_routes_shape() -> None:
    assert ui.NAV_ENTRY == ("/settings", "Settings")
    paths_ = [(r.path, sorted(r.methods or ())) for r in ui.routes("x.db")]  # type: ignore[attr-defined]
    assert ("/settings", ["GET", "HEAD"]) in paths_
    assert ("/settings", ["POST"]) in paths_
    assert ("/settings/repo", ["POST"]) in paths_
    assert ("/settings/plan", ["POST"]) in paths_


# =========================================================================== plans

HELD = "config.toml: models changed; restart the worker to apply it"
KICKSTART = "launchctl kickstart -k gui/$(id -u)/com.foreman-inator.worker"


def _plan_config() -> Config:
    """``glm-small`` and ``glm`` on one subscription (same base_url and key), a local
    model, Claude, and non-default settings a plan save must keep."""
    from foreman_inator.config import ModelEndpoint

    inkling, glm, opus, fable = config_mod.default_models()
    small = ModelEndpoint(
        "glm-small", 1, "cloud", "glm-4.7", glm.base_url, "glm", glm.api_key_ref,
        plan_usd_month=18.0, plan_tier="lite",
    )  # fmt: skip
    glm = replace(glm, plan_usd_month=18.0, plan_tier="lite", vision=True)
    return Config(
        allowed_users=("brooks",),
        repos=("acme/widgets",),
        poll_interval_seconds=60,
        sandbox_network={"acme/widgets": "allow"},
        models=(inkling, small, glm, opus, fable),
    )


@pytest.fixture
def plan_client(cfg_path: Path, client: TestClient) -> TestClient:
    config_mod.save(_plan_config(), cfg_path)
    return client


def plan_form(c: TestClient, model: str) -> dict[str, str]:
    """The plan form whose hidden ``model`` is ``model``, as a browser would send it."""
    text = c.get("/settings").text
    for form in text.split('action="/settings/plan"')[1:]:
        form = form.split("</form>", 1)[0]
        if f'name="model" value="{model}"' not in form:
            continue
        out = {m.group(1): m.group(2) for m in re.finditer(r'name="([^"]+)" value="([^"]*)"', form)}
        tier = re.search(r'<option value="([^"]*)" selected>', form)
        out["plan_tier"] = tier.group(1) if tier else ""
        out.pop("csrf_token", None)
        return out
    raise AssertionError(f"no plan form for {model}")


def _plans(path: Path) -> dict[str, tuple[float | None, str | None]]:
    return {m.name: (m.plan_usd_month, m.plan_tier) for m in config_mod.load(path).models}


def _no_plans(cfg: Config) -> Config:
    return replace(
        cfg, models=tuple(replace(m, plan_usd_month=None, plan_tier=None) for m in cfg.models)
    )


def test_the_plan_section_lists_cloud_models_by_subscription(plan_client: TestClient) -> None:
    text = plan_client.get("/settings").text
    assert "<h2>Subscription plans</h2>" in text
    assert "<h3>glm-small, glm</h3>" in text
    assert "glm-small, glm share one subscription (same api_key_ref)" in text
    assert "glm-small (glm-4.7): $18.00/month, tier lite" in text
    assert "<h3>claude-opus, claude-fable</h3>" in text
    assert "no plan (pay per token" in text
    assert 'name="model" value="inkling-2-mini"' not in text  # local: no plan offered
    f = plan_form(plan_client, "glm-small")
    assert f["plan_usd_month"] == "18" and f["plan_tier"] == "lite"
    assert f["config_hash"] == ui.file_hash(paths.config_path())
    assert '<option value="max">max</option>' in text


def test_a_plan_is_set_changed_and_cleared_on_the_whole_subscription(
    plan_client: TestClient, cfg_path: Path
) -> None:
    f = plan_form(plan_client, "glm-small")
    r = post(plan_client, "/settings/plan", {**f, "plan_usd_month": "12.6"})
    assert r.status_code == 200, r.text
    assert "glm: $18.00/month, tier lite -&gt; $12.60/month, tier lite" in r.text
    assert "glm-small: $18.00/month, tier lite -&gt; $12.60/month, tier lite" in r.text
    assert HELD in r.text and html.escape(KICKSTART) in r.text
    assert _plans(cfg_path)["glm"] == _plans(cfg_path)["glm-small"] == (12.6, "lite")

    f = plan_form(plan_client, "glm-small")
    assert f["plan_usd_month"] == "12.6"
    r = post(plan_client, "/settings/plan", {**f, "plan_tier": "pro"})
    assert r.status_code == 200, r.text
    assert _plans(cfg_path)["glm"] == (12.6, "pro")

    f = plan_form(plan_client, "glm-small")
    r = post(plan_client, "/settings/plan", {**f, "plan_usd_month": "", "plan_tier": ""})
    assert r.status_code == 200, r.text
    assert "glm: $12.60/month, tier pro -&gt; no plan" in r.text
    assert _plans(cfg_path)["glm"] == _plans(cfg_path)["glm-small"] == (None, None)
    assert config_mod.load(cfg_path) == _no_plans(_plan_config())  # all else kept

    f = plan_form(plan_client, "claude-opus")  # a pay-per-token model gets a plan
    r = post(plan_client, "/settings/plan", {**f, "plan_usd_month": "200"})
    assert r.status_code == 200, r.text
    assert _plans(cfg_path)["claude-fable"] == (200.0, None)


def test_a_plan_save_keeps_every_other_model_field_and_setting(
    plan_client: TestClient, cfg_path: Path
) -> None:
    before = config_mod.load(cfg_path)
    f = plan_form(plan_client, "glm-small")
    f.update(model="glm", plan_usd_month="12.6", plan_tier="max")  # either model's name
    r = post(plan_client, "/settings/plan", f)
    assert r.status_code == 200, r.text
    after = config_mod.load(cfg_path)
    assert _plans(cfg_path)["glm-small"] == _plans(cfg_path)["glm"] == (12.6, "max")
    assert _no_plans(after) == _no_plans(before)
    assert [m.api_key_ref for m in after.models] == [m.api_key_ref for m in before.models]
    assert after.model("glm").vision is True


def test_an_unchanged_plan_saves_nothing_and_needs_no_restart(
    plan_client: TestClient, cfg_path: Path
) -> None:
    before = cfg_path.read_bytes()
    r = post(plan_client, "/settings/plan", plan_form(plan_client, "glm-small"))
    assert r.status_code == 200
    assert "Nothing changed." in r.text
    assert HELD not in r.text
    assert cfg_path.read_bytes() == before


def test_drifted_plans_on_one_subscription_are_shown_and_made_equal(
    plan_client: TestClient, cfg_path: Path
) -> None:
    raw = ui.read_raw(cfg_path)
    raw["models"][2]["plan_usd_month"] = 30.0  # glm differs from glm-small (hand edit)
    cfg_path.write_text(tomli_w.dumps(raw))
    text = plan_client.get("/settings").text
    assert "Their plans differ now; saving sets this one plan on all of them." in text
    r = post(plan_client, "/settings/plan", plan_form(plan_client, "glm-small"))
    assert r.status_code == 200, r.text
    assert _plans(cfg_path)["glm"] == _plans(cfg_path)["glm-small"] == (18.0, "lite")


def test_the_same_key_on_another_url_is_on_the_same_subscription(
    cfg_path: Path, client: TestClient
) -> None:
    base = _plan_config()
    claude_url = replace(
        base.model("glm"), name="glm-claude", base_url="https://api.z.ai/api/anthropic"
    )
    config_mod.save(replace(base, models=(*base.models, claude_url)), cfg_path)
    text = client.get("/settings").text
    assert "<h3>glm-small, glm, glm-claude</h3>" in text
    assert "glm-small, glm, glm-claude share one subscription (same api_key_ref)" in text
    assert 'name="model" value="glm-claude"' not in text  # no form of its own
    r = post(client, "/settings/plan", {**plan_form(client, "glm-small"), "plan_tier": "pro"})
    assert r.status_code == 200, r.text
    assert _plans(cfg_path)["glm-claude"] == _plans(cfg_path)["glm"] == (18.0, "pro")


@pytest.mark.parametrize(
    ("fee", "tier", "message"),
    [
        ("0", "lite", "model 'glm-small': plan_usd_month must be above 0 and at most 1000"),
        ("-3", "lite", "plan_usd_month must be above 0"),
        ("5000", "lite", "at most 1000"),
        ("nan", "lite", "plan_usd_month: must be a number of USD"),
        ("twelve", "lite", "plan_usd_month: must be a number of USD"),
        ("12", "ultra", "plan_tier must be one of lite, pro, max"),
        ("", "lite", "plan_tier needs plan_usd_month"),
    ],
)
def test_an_invalid_plan_is_refused_and_the_file_is_unchanged(
    plan_client: TestClient, cfg_path: Path, fee: str, tier: str, message: str
) -> None:
    before = cfg_path.read_bytes()
    f = plan_form(plan_client, "glm-small")
    r = post(plan_client, "/settings/plan", {**f, "plan_usd_month": fee, "plan_tier": tier})
    assert r.status_code == 400
    assert cfg_path.read_bytes() == before
    assert html.escape(f"Not saved: {cfg_path}: ") in r.text
    assert html.escape(message) in r.text
    assert "config.toml was not changed" in r.text
    assert f'name="plan_usd_month" value="{html.escape(fee)}"' in r.text  # shown back
    assert HELD not in r.text


def test_an_unknown_or_local_model_is_refused(plan_client: TestClient, cfg_path: Path) -> None:
    before = cfg_path.read_bytes()
    f = plan_form(plan_client, "glm-small")
    r = post(plan_client, "/settings/plan", {**f, "model": "nope"})
    assert r.status_code == 400
    assert "no model named &#x27;nope&#x27;; the models are: inkling-2-mini, glm-small" in r.text
    r = post(plan_client, "/settings/plan", {**f, "model": "inkling-2-mini"})
    assert r.status_code == 400
    assert "only for a cloud model" in r.text
    assert cfg_path.read_bytes() == before


def test_a_stale_plan_form_is_refused_and_a_hand_edit_is_kept(
    plan_client: TestClient, cfg_path: Path
) -> None:
    f = plan_form(plan_client, "glm-small")
    config_mod.save(replace(config_mod.load(cfg_path), poll_interval_seconds=90), cfg_path)
    hand = cfg_path.read_bytes()
    r = post(plan_client, "/settings/plan", {**f, "plan_usd_month": "12.6"})
    assert r.status_code == 409
    assert "config.toml changed since this page was loaded" in r.text
    assert cfg_path.read_bytes() == hand


def test_a_plan_post_without_token_or_from_a_foreign_origin_is_403(
    plan_client: TestClient, cfg_path: Path
) -> None:
    before = cfg_path.read_bytes()
    f = {**plan_form(plan_client, "glm-small"), "plan_usd_month": "1"}
    assert plan_client.post("/settings/plan", data=f, headers={"origin": BASE}).status_code == 403
    r = post(plan_client, "/settings/plan", f, headers={"origin": "http://evil.example"})
    assert r.status_code == 403
    assert cfg_path.read_bytes() == before


def test_plan_values_are_escaped(plan_client: TestClient, cfg_path: Path) -> None:
    raw = ui.read_raw(cfg_path)
    raw["models"][1]["model"] = '<script>alert("x")</script>'
    cfg_path.write_text(tomli_w.dumps(raw))
    text = plan_client.get("/settings").text
    assert '<script>alert("x")</script>' not in text
    assert "&lt;script&gt;" in text
    f = plan_form(plan_client, "glm-small")
    r = post(plan_client, "/settings/plan", {**f, "plan_usd_month": '"><script>y</script>'})
    assert r.status_code == 400
    assert "<script>y</script>" not in r.text
