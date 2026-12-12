"""Tests for paths.py and config.py. Keychain is always mocked; home is tmp_path."""

import os
import stat
from pathlib import Path

import pytest

from foreman_inator import config, paths
from foreman_inator.config import Config, ConfigError, ModelEndpoint


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class FakeKeyring:
    """In-memory stand-in for the keyring module's get/set functions."""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}
        self.gets: list[tuple[str, str]] = []

    def set_password(self, service: str, name: str, value: str) -> None:
        self.store[(service, name)] = value

    def get_password(self, service: str, name: str) -> str | None:
        self.gets.append((service, name))
        return self.store.get((service, name))


@pytest.fixture(autouse=True)
def fake_keyring(monkeypatch: pytest.MonkeyPatch) -> FakeKeyring:
    """Never touch the real Keychain: replace the functions config.py calls."""
    fake = FakeKeyring()
    monkeypatch.setattr(config.keyring, "set_password", fake.set_password)
    monkeypatch.setattr(config.keyring, "get_password", fake.get_password)
    return fake


@pytest.fixture
def loose_umask():
    """A permissive umask must not leak into the modes; restore it afterwards."""
    old = os.umask(0o022)
    yield
    os.umask(old)


def _write(foreman_home: Path, text: str) -> Path:
    path = paths.config_path()
    path.write_text(text)
    return path


# --------------------------------------------------------------------------- paths


def test_home_is_env_override_not_real_home(foreman_home: Path) -> None:
    assert not foreman_home.exists()
    assert paths.home() == foreman_home.resolve()
    assert Path.home() / ".foreman-inator" != paths.home()


@pytest.mark.usefixtures("loose_umask")
def test_created_folders_are_mode_700(foreman_home: Path) -> None:
    dirs = [paths.home(), paths.traces_dir(), paths.recordings_dir(), paths.worktrees_dir()]
    for d in dirs:
        assert d.is_dir()
        assert _mode(d) == 0o700, d
    assert paths.db_path() == foreman_home.resolve() / "foreman-inator.db"
    assert paths.db_path().parent == paths.home()


def test_existing_loose_home_is_tightened(foreman_home: Path) -> None:
    foreman_home.mkdir(mode=0o755)
    os.chmod(foreman_home, 0o755)
    paths.home()
    assert _mode(foreman_home) == 0o700


@pytest.mark.usefixtures("loose_umask")
def test_app_pem_is_mode_600(foreman_home: Path) -> None:
    key = paths.write_app_key("-----BEGIN FAKE KEY-----\nabc\n-----END FAKE KEY-----\n")
    assert key == paths.app_key_path()
    assert key.name == "app.pem"
    assert _mode(key) == 0o600
    # Rewriting an existing, loosened file restores 600.
    os.chmod(key, 0o644)
    paths.write_app_key(b"new")
    assert _mode(key) == 0o600
    assert key.read_bytes() == b"new"


# --------------------------------------------------------------------------- defaults


def test_missing_file_gives_spec_defaults() -> None:
    cfg = config.load()
    assert cfg.poll_interval_seconds == 45
    assert [m.tier for m in cfg.models_for_tier(1)] == [1]
    assert cfg.models_for_tier(1)[0].kind == "local"
    # #70: tier 2 is open-weights cloud (GLM); tier 3 Claude Opus then Fable.
    assert [m.name for m in cfg.models_for_tier(2)] == ["glm"]
    assert [m.name for m in cfg.models_for_tier(3)] == ["claude-opus", "claude-fable"]
    assert all(m.kind == "cloud" and m.api_key_ref for t in (2, 3) for m in cfg.models_for_tier(t))
    assert cfg.allowed_users == ()
    assert cfg.spend_caps.daily_usd > 0


def test_partial_file_fills_defaults(foreman_home: Path) -> None:
    _write(foreman_home, 'allowed_users = ["Brooks"]\n[spend_caps]\ndaily_usd = 2\n')
    cfg = config.load()
    assert cfg.allowed_users == ("Brooks",)
    assert cfg.is_allowed_user("brooks")
    assert not cfg.is_allowed_user("mallory")
    assert cfg.spend_caps.daily_usd == 2.0
    assert cfg.spend_caps.monthly_usd == config.SpendCaps().monthly_usd
    assert cfg.poll_interval_seconds == 45


# --------------------------------------------------------------------------- round trip


def test_save_load_round_trip(foreman_home: Path) -> None:
    cfg = Config(
        app_id=42,
        app_slug="foreman-inator-test",
        installation_ids=(7, 8),
        allowed_users=("alice",),
        repos=("alice/project",),
        poll_interval_seconds=30,
    )
    path = config.save(cfg)
    assert path == paths.config_path()
    assert _mode(path) == 0o600
    assert config.load() == cfg


# --------------------------------------------------------------------------- strictness


def test_custom_models_load(foreman_home: Path) -> None:
    _write(foreman_home, _models_toml())
    cfg = config.load()
    assert [m.name for m in cfg.models] == ["small", "normal", "glm"]
    assert cfg.model("glm").api_key_ref == "keychain:foreman-inator/glm"
    assert cfg.reviewer_for(cfg.model("small")) == cfg.model("glm")


def test_unknown_top_level_key_is_error(foreman_home: Path) -> None:
    _write(foreman_home, "poll_interval = 45\n")
    with pytest.raises(ConfigError, match="unknown key"):
        config.load()


def test_unknown_model_key_is_error(foreman_home: Path) -> None:
    _write(
        foreman_home,
        _models_toml(extra="temperature = 0.2\n"),
    )
    with pytest.raises(ConfigError, match="unknown key.*temperature"):
        config.load()


def test_wrong_type_is_error(foreman_home: Path) -> None:
    _write(foreman_home, 'poll_interval_seconds = "45"\n')
    with pytest.raises(ConfigError, match="wrong type"):
        config.load()


def test_local_model_must_be_loopback(foreman_home: Path) -> None:
    _write(foreman_home, _models_toml(local_url="http://10.0.0.5:11434/v1"))
    with pytest.raises(ConfigError, match="localhost"):
        config.load()


def test_reviewer_independence_picks_other_family() -> None:
    cfg = Config()
    glm = cfg.model("glm")
    claude = cfg.model("claude-opus")
    fable = cfg.model("claude-fable")
    tier1, tier2 = cfg.models_for_tier(1)[0], cfg.models_for_tier(2)[0]
    assert cfg.reviewer_for(glm) == claude
    assert cfg.reviewer_for(claude) == glm
    assert cfg.reviewer_for(fable) == glm  # both Claude writers get the GLM reviewer
    assert cfg.reviewer_for(tier1) == claude
    assert cfg.reviewer_for(tier2) == claude
    assert tier1.family != tier2.family  # an escalation 1 -> 2 changes model family
    only_claude = Config(reviewer_models=("claude-opus",))
    assert only_claude.reviewer_for(claude) is None


# --------------------------------------------------------------------------- secrets


def test_plain_text_api_key_is_rejected(foreman_home: Path) -> None:
    _write(foreman_home, _models_toml(extra='api_key = "abc123"\n'))
    with pytest.raises(ConfigError, match="fman config set-key"):
        config.load()


def test_plain_text_key_in_key_ref_is_rejected(foreman_home: Path) -> None:
    _write(foreman_home, _models_toml(cloud_ref="sk-ant-0123456789"))
    with pytest.raises(ConfigError, match="fman config set-key"):
        config.load()


def test_set_key_stores_in_keychain_and_resolves(fake_keyring: FakeKeyring) -> None:
    ref = config.set_key("glm", "fake-generated-key")
    assert ref == "keychain:foreman-inator/glm"
    assert fake_keyring.store == {("foreman-inator", "glm"): "fake-generated-key"}
    assert Config().model("glm").api_key() == "fake-generated-key"


def test_keys_resolve_lazily(fake_keyring: FakeKeyring, foreman_home: Path) -> None:
    config.save(Config())
    cfg = config.load()
    assert fake_keyring.gets == []  # loading never touches the Keychain
    assert cfg.models_for_tier(1)[0].api_key() is None
    assert fake_keyring.gets == []  # nor does a local tier
    with pytest.raises(ConfigError, match="fman config set-key anthropic"):
        cfg.model("claude-opus").api_key()
    assert fake_keyring.gets == [("foreman-inator", "anthropic")]


def test_bad_key_name_rejected() -> None:
    with pytest.raises(ConfigError, match="invalid key name"):
        config.set_key("../etc", "x")


def test_model_endpoint_requires_ref_for_cloud() -> None:
    bad = ModelEndpoint("c", 3, "cloud", "m", "https://api.example.com/v1", "x")
    with pytest.raises(ConfigError, match="needs api_key_ref"):
        Config(models=(*config.default_models(), bad))


# --------------------------------------------------------------------------- helpers


def _models_toml(
    *,
    extra: str = "",
    local_url: str = "http://127.0.0.1:11434/v1",
    cloud_ref: str = "keychain:foreman-inator/glm",
) -> str:
    return f"""
reviewer_models = ["glm"]

[[models]]
name = "small"
tier = 1
kind = "local"
model = "qwen3.6:35b-a3b"
base_url = "{local_url}"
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
api_key_ref = "{cloud_ref}"
{extra}"""


# --------------------------------------------------------------------------- wave 13 keys


def test_wave13_keys_default_and_round_trip(foreman_home: Path) -> None:
    from foreman_inator import spend

    cfg = config.load()
    assert cfg.attempt_budget_usd == spend.DEFAULT_ATTEMPT_BUDGET_USD == 1.50
    assert cfg.attempt_max_input_tokens_cloud == spend.DEFAULT_ATTEMPT_MAX_INPUT_TOKENS_CLOUD
    assert cfg.attempt_max_input_tokens_local == spend.DEFAULT_ATTEMPT_MAX_INPUT_TOKENS_LOCAL
    assert cfg.retention_days == 90 and cfg.install_refill_cache is True
    _write(
        foreman_home,
        "attempt_budget_usd = 3\nattempt_max_input_tokens_cloud = 10\n"
        "attempt_max_input_tokens_local = 20\nretention_days = 30\n"
        "install_refill_cache = false\n",
    )
    cfg = config.load()
    assert (cfg.attempt_budget_usd, cfg.retention_days) == (3.0, 30.0)
    assert (cfg.attempt_max_input_tokens_cloud, cfg.attempt_max_input_tokens_local) == (10, 20)
    assert cfg.install_refill_cache is False
    config.save(cfg)
    assert config.load() == cfg


@pytest.mark.parametrize(
    "line",
    [
        "retention_days = 0.5",
        "attempt_budget_usd = 0",
        "attempt_max_input_tokens_cloud = 0",
        "attempt_max_input_tokens_local = 1.5",
        "install_refill_cache = 1",
    ],
)
def test_wave13_keys_are_validated(foreman_home: Path, line: str) -> None:
    _write(foreman_home, line + "\n")
    with pytest.raises(ConfigError):
        config.load()


# --------------------------------------------------------------------------- writer timeout


def test_writer_timeout_round_trip_and_bounds(tmp_path):
    """Live run 2026-11-24: on a large repo both first attempts hit the hard-coded 20
    minutes while still reading code; the bound is now a setting."""
    assert Config().writer_timeout_seconds == 1200.0  # unchanged default
    path = config.save(Config(writer_timeout_seconds=2700), tmp_path / "c.toml")
    assert config.load(path).writer_timeout_seconds == 2700.0
    for bad in (0, -1, 24 * 3600 + 1):
        with pytest.raises(ConfigError):
            Config(writer_timeout_seconds=bad)


def test_launch_writer_passes_the_configured_timeout(tmp_path):
    from types import SimpleNamespace

    from foreman_inator.worker_attempt import AttemptSteps

    seen: dict = {}
    stub = SimpleNamespace(
        config=Config(writer_timeout_seconds=2700),
        driver=SimpleNamespace(run=lambda **kw: seen.update(kw)),
        _sandbox_policy=lambda *a, **k: None,
        _drop_scratch=lambda policy: None,
    )
    AttemptSteps._launch_writer(stub, ticket=None, worktree=tmp_path, attempt_id=1, prompt="p")
    assert seen["timeout"] == 2700.0
    # The worker passes ``timeout=self.attempt_timeout``, None in production: the config
    # still applies (seen live: every attempt stopped at the driver's 1200s default).
    AttemptSteps._launch_writer(
        stub, ticket=None, worktree=tmp_path, attempt_id=1, prompt="p", timeout=None
    )
    assert seen["timeout"] == 2700.0
    AttemptSteps._launch_writer(  # an explicit timeout (tests) still wins
        stub, ticket=None, worktree=tmp_path, attempt_id=1, prompt="p", timeout=5.0
    )
    assert seen["timeout"] == 5.0


# --------------------------------------------------------------------------- #52 wire


def test_wire_defaults_parses_validates_and_round_trips(tmp_path):
    defaults = {m.name: m.wire for m in config.default_models()}
    assert defaults == {
        "inkling-2-mini": "openai",
        "glm": "openai",
        "claude-opus": "anthropic",
        "claude-fable": "anthropic",
    }
    path = config.save(Config(), tmp_path / "c.toml")
    text = path.read_text()
    assert text.count('wire = "anthropic"') == 2 and 'wire = "openai"' not in text
    assert config.load(path) == Config()
    # an older file with no wire key loads as "openai"
    path.write_text(text.replace('wire = "anthropic"\n', ""))
    assert {m.wire for m in config.load(path).models} == {"openai"}
    path.write_text(text.replace('wire = "anthropic"', 'wire = "grpc"', 1))
    with pytest.raises(ConfigError, match="wire"):
        config.load(path)


# --------------------------------------------------------------------------- flat-fee plan


def test_plan_fee_loads_and_round_trips(foreman_home: Path) -> None:
    _write(foreman_home, _models_toml(extra="plan_usd_month = 18\n"))
    cfg = config.load()
    glm = cfg.model("glm")
    assert glm.plan_usd_month == 18.0
    assert glm.is_cloud and not glm.metered
    assert config.from_dict(config.to_dict(cfg)).model("glm").plan_usd_month == 18.0
    assert "plan_usd_month" not in config.to_dict(Config())["models"][1]  # None stays implicit
    assert Config().model("glm").metered  # default: pay per token, capped


def test_max_output_tokens_loads_validates_and_round_trips(foreman_home: Path) -> None:
    assert {m.max_output_tokens for m in Config().models} == {None}
    assert "max_output_tokens" not in config.to_dict(Config())["models"][1]  # None is implicit
    _write(foreman_home, _models_toml(extra="max_output_tokens = 64000\n"))
    cfg = config.load()
    assert cfg.model("glm").max_output_tokens == 64_000
    assert cfg.model("small").max_output_tokens is None
    assert config.from_dict(config.to_dict(cfg)).model("glm").max_output_tokens == 64_000
    for bad in ("999", "1000001", "0", "-5"):
        _write(foreman_home, _models_toml(extra=f"max_output_tokens = {bad}\n"))
        with pytest.raises(ConfigError, match="max_output_tokens must be from 1,000 to 1,000,000"):
            config.load()
    for bad in ("64000.5", '"64000"', "true"):
        _write(foreman_home, _models_toml(extra=f"max_output_tokens = {bad}\n"))
        with pytest.raises(ConfigError, match="max_output_tokens: must be a whole number"):
            config.load()


def test_plan_fee_is_cloud_only_and_a_number(foreman_home: Path) -> None:
    with pytest.raises(ConfigError, match="only for a cloud model"):
        config.from_dict(
            {
                "models": [
                    {
                        "name": "q",
                        "tier": 1,
                        "kind": "local",
                        "model": "q",
                        "base_url": "http://127.0.0.1:11434/v1",
                        "family": "q",
                        "plan_usd_month": 5,
                    }
                ]
            }  # fmt: skip
        )
    _write(foreman_home, _models_toml(extra='plan_usd_month = "18"\n'))
    with pytest.raises(ConfigError, match="number of USD"):
        config.load()


# --------------------------------------------------------------------------- plan edits


def _plan_config() -> Config:
    """Two models with a plan on one z.ai subscription (same base_url and key), a third
    with the same key on a different URL and no plan yet (the same subscription: the key
    decides), a local model, and non-default settings that a
    plan edit must keep."""
    inkling, glm, opus, fable = config.default_models()
    small = ModelEndpoint(
        "glm-small", 1, "cloud", "glm-4.7", glm.base_url, "glm", glm.api_key_ref,
        plan_usd_month=18.0, plan_tier="lite",
    )  # fmt: skip
    glm = ModelEndpoint(
        "glm", 2, "cloud", "glm-5.4", glm.base_url, "glm", glm.api_key_ref, vision=True,
        plan_usd_month=18.0, plan_tier="lite",
    )  # fmt: skip
    other = ModelEndpoint(
        "glm-other-url", 2, "cloud", "glm-5.4", "https://api.z.ai/api/anthropic", "glm",
        glm.api_key_ref, wire="anthropic",
    )  # fmt: skip
    return Config(
        app_id=4242,
        installation_ids=(77,),
        allowed_users=("octocat",),
        repos=("acme/widgets",),
        poll_interval_seconds=60,
        sandbox_network={"acme/widgets": "allow"},
        spend_caps=config.SpendCaps(daily_usd=3.0, monthly_usd=40.0),
        models=(inkling, small, glm, other, opus, fable),
    )


def _plans(cfg: Config) -> dict[str, tuple[float | None, str | None]]:
    return {m.name: (m.plan_usd_month, m.plan_tier) for m in cfg.models}


def _without_plans(cfg: Config) -> Config:
    from dataclasses import replace

    return replace(
        cfg, models=tuple(replace(m, plan_usd_month=None, plan_tier=None) for m in cfg.models)
    )


def test_plan_group_is_the_same_key_ref_whatever_the_url() -> None:
    cfg = _plan_config()
    glm_three = ["glm-small", "glm", "glm-other-url"]  # one key, two z.ai URLs
    assert [m.name for m in config.plan_group(cfg, "glm")] == glm_three
    assert [m.name for m in config.plan_group(cfg, "glm-small")] == glm_three
    assert [m.name for m in config.plan_group(cfg, "glm-other-url")] == glm_three
    assert [m.name for m in config.plan_group(cfg, "inkling-2-mini")] == ["inkling-2-mini"]
    # claude-opus and claude-fable share a URL and key too
    assert [m.name for m in config.plan_group(cfg, "claude-opus")] == [
        "claude-opus",
        "claude-fable",
    ]


def test_set_plan_sets_changes_and_clears_the_whole_subscription() -> None:
    cfg = _plan_config()
    new, group = config.set_plan(cfg, "glm", 12.6, "lite")
    assert [m.name for m in group] == ["glm-small", "glm", "glm-other-url"]
    assert _plans(new)["glm-small"] == _plans(new)["glm"] == (12.6, "lite")
    assert _plans(new)["glm-other-url"] == (12.6, "lite")  # same key, other URL
    new, _ = config.set_plan(new, "glm-small", 30, "pro")
    assert _plans(new)["glm"] == (30.0, "pro")
    new, _ = config.set_plan(new, "glm", None, None)
    assert _plans(new)["glm-small"] == _plans(new)["glm"] == (None, None)
    assert new == _without_plans(cfg)


@pytest.mark.parametrize(
    ("fee", "tier", "match"),
    [
        (0, None, "model 'glm': plan_usd_month must be above 0 and at most 1000"),
        (-1, None, "must be above 0"),
        (1000.01, None, "at most 1000"),
        (float("nan"), None, "must be above 0"),
        (float("inf"), None, "must be above 0"),
        ("12", None, "model 'glm': plan_usd_month: must be a number of USD"),
        (True, None, "must be a number of USD"),
        (12, "ultra", "model 'glm': plan_tier must be one of lite, pro, max"),
        (None, "lite", "model 'glm': plan_tier needs plan_usd_month"),
    ],
)
def test_set_plan_validation(fee: object, tier: object, match: str) -> None:
    import re

    with pytest.raises(ConfigError, match=re.escape(match)):
        config.set_plan(_plan_config(), "glm", fee, tier)


def test_plan_tiers_come_from_the_pricing_table() -> None:
    from foreman_inator.proxy.pricing import PLAN_LIMITS

    assert config.plan_tiers() == tuple(PLAN_LIMITS)


def test_set_plan_refuses_an_unknown_or_local_model() -> None:
    with pytest.raises(ConfigError) as info:
        config.set_plan(_plan_config(), "nope", 12, None)
    assert str(info.value) == (
        "no model named 'nope'; the models are: inkling-2-mini, glm-small, glm,"
        " glm-other-url, claude-opus, claude-fable"
    )
    with pytest.raises(ConfigError, match="only for a cloud model"):
        config.set_plan(_plan_config(), "inkling-2-mini", 12, None)


def test_a_zero_or_huge_fee_in_the_file_is_refused_on_load(foreman_home: Path) -> None:
    for fee in ("0", "5000", "nan"):
        _write(foreman_home, _models_toml(extra=f"plan_usd_month = {fee}\n"))
        with pytest.raises(ConfigError, match="plan_usd_month must be above 0"):
            config.load()


def test_a_plan_round_trip_keeps_every_other_field_and_setting(foreman_home: Path) -> None:
    from foreman_inator.setup import config_plan_command

    base = _plan_config()
    path = config.save(base)
    lines: list[str] = []
    assert config_plan_command("glm", usd_month=12.6, tier="pro", echo=lines.append) == 0
    after = config.load(path)
    assert _without_plans(after) == _without_plans(base)  # models, keys, every setting
    assert [m.api_key_ref for m in after.models] == [m.api_key_ref for m in base.models]
    assert _plans(after)["glm"] == _plans(after)["glm-small"] == (12.6, "pro")
    assert 'api_key_ref = "keychain:foreman-inator/glm"' in path.read_text()
    assert config_plan_command("glm", clear=True, echo=lines.append) == 0
    assert config.load(path) == _without_plans(base)


# --------------------------------------------------------------------------- fman config plan

KICKSTART = "launchctl kickstart -k gui/$(id -u)/com.foreman-inator.worker"
HELD = "config.toml: models changed; restart the worker to apply it"


def _cli(*args: str) -> tuple[int, str]:
    from typer.testing import CliRunner

    from foreman_inator.cli import app

    r = CliRunner().invoke(app, ["config", "plan", *args], env={"COLUMNS": "200"})
    return r.exit_code, r.output


def test_cli_plan_shows_sets_changes_and_clears(foreman_home: Path) -> None:
    path = config.save(_plan_config())
    code, out = _cli("glm")
    assert code == 0
    assert "glm-small: $18.00/month, tier lite\nglm: $18.00/month, tier lite\n" in out
    assert "glm-small, glm, glm-other-url share one subscription (same api_key_ref)" in out
    assert HELD not in out

    code, out = _cli("glm", "--usd-month", "12.6", "--tier", "lite")
    assert code == 0, out
    assert "glm-small: $18.00/month, tier lite -> $12.60/month, tier lite" in out
    assert "glm: $18.00/month, tier lite -> $12.60/month, tier lite" in out
    assert HELD in out and KICKSTART in out
    assert _plans(config.load(path))["glm-small"] == (12.6, "lite")

    code, out = _cli("glm-small", "--tier", "max")  # keeps the fee
    assert code == 0, out
    assert _plans(config.load(path))["glm"] == (12.6, "max")

    code, out = _cli("glm", "--clear")
    assert code == 0, out
    assert "glm: $12.60/month, tier max -> no plan (pay per token" in out
    assert HELD in out
    assert _plans(config.load(path))["glm-small"] == (None, None)

    code, out = _cli("glm-other-url")  # same key on another URL: the same subscription
    assert code == 0 and "glm-small, glm, glm-other-url share one subscription" in out
    code, out = _cli("claude-opus")  # another key: another subscription
    assert code == 0 and "claude-opus, claude-fable share one subscription" in out
    assert "glm" not in out
    code, out = _cli("inkling-2-mini")
    assert code == 0 and "local model, no plan" in out


def test_cli_plan_unchanged_needs_no_restart(foreman_home: Path) -> None:
    path = config.save(config.set_plan(_plan_config(), "glm", 18.0, "lite")[0])
    before = path.read_bytes()
    code, out = _cli("glm", "--usd-month", "18", "--tier", "lite")
    assert code == 0
    assert "glm: unchanged ($18.00/month, tier lite)" in out
    assert HELD not in out and KICKSTART not in out
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["glm", "--usd-month", "0"], "model 'glm': plan_usd_month must be above 0 and at most"),
        (["glm", "--usd-month", "1001"], "at most 1000"),
        (["glm", "--tier", "ultra"], "plan_tier must be one of lite, pro, max"),
        (["glm-other-url", "--tier", "lite"], "plan_tier needs plan_usd_month"),
        (["nope"], "no model named 'nope'; the models are: inkling-2-mini, glm-small"),
        (["inkling-2-mini", "--usd-month", "5"], "only for a cloud model"),
        (["glm", "--clear", "--tier", "pro"], "--clear takes no --usd-month or --tier"),
    ],
)
def test_cli_plan_errors_change_nothing(foreman_home: Path, args: list[str], message: str) -> None:
    path = config.save(_plan_config())
    before = path.read_bytes()
    code, out = _cli(*args)
    assert code == 1
    assert message in out
    assert path.read_bytes() == before


def test_cli_plan_never_prints_a_key(foreman_home: Path, fake_keyring: FakeKeyring) -> None:
    fake_keyring.set_password(config.KEYCHAIN_SERVICE, "glm", "fake-secret-value-123")
    config.save(_plan_config())
    code, out = _cli("glm", "--usd-month", "12.6")
    assert code == 0 and "-> $12.60/month" in out
    assert "fake-secret-value-123" not in out
    assert fake_keyring.gets == []  # the Keychain is never read


def test_plan_account_is_the_key_ref_else_the_base_url() -> None:
    from dataclasses import replace

    from foreman_inator import plan_quota

    cfg = _plan_config()
    glm, other = cfg.model("glm"), cfg.model("glm-other-url")
    assert config.plan_account(glm) == config.plan_account(other) == glm.api_key_ref
    assert config.same_plan(glm, other)
    keyless = replace(glm, api_key_ref=None)
    assert config.plan_account(keyless) == glm.base_url
    assert config.same_plan(keyless, replace(other, api_key_ref=None, base_url=glm.base_url))
    assert not config.same_plan(keyless, replace(other, api_key_ref=None))
    assert plan_quota.account_of is config.plan_account  # credits and pauses: the same rule


def test_a_models_reasoning_effort_is_read_checked_and_written_back() -> None:
    """#187: optional per model; unset stays unset (nothing is sent, nothing is written)."""
    from foreman_inator.config import REASONING_EFFORTS, from_dict, to_dict

    def cfg(**extra):
        data = to_dict(Config())
        data["models"][0].update(extra)
        return from_dict(data)

    assert cfg().models[0].reasoning_effort is None
    assert "reasoning_effort" not in to_dict(cfg())["models"][0]
    for name in REASONING_EFFORTS:
        got = cfg(reasoning_effort=name)
        assert got.models[0].reasoning_effort == name
        assert to_dict(got)["models"][0]["reasoning_effort"] == name
    for bad in ("extreme", "", 3):
        with pytest.raises(ConfigError):
            cfg(reasoning_effort=bad)
