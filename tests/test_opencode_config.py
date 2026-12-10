"""The per-attempt OpenCode config: the provider package per wire (#52) and OpenCode's own
instruction-file loading switched off (#64).

Rule 12 (read 2026-11-25):
* https://opencode.ai/docs/rules: OpenCode loads ``AGENTS.md`` (else ``CLAUDE.md``) up
  from the project, ``~/.config/opencode/AGENTS.md`` and ``~/.claude/CLAUDE.md``; only
  env vars turn it off (``OPENCODE_DISABLE_PROJECT_CONFIG``, ``OPENCODE_DISABLE_CLAUDE_CODE``
  / ``_PROMPT``); ``instructions`` only adds files.
* The installed OpenCode 1.18.7 binary: its ``Instruction`` service checks
  ``OPENCODE_DISABLE_PROJECT_CONFIG`` before every project ``findUp`` (and the
  read-time nearby-``AGENTS.md`` lookup); ``disableClaudeCodePrompt`` is
  ``OPENCODE_DISABLE_CLAUDE_CODE || OPENCODE_DISABLE_CLAUDE_CODE_PROMPT``. Its
  ``@ai-sdk/anthropic`` model posts to ``{baseURL}/messages``.
* https://opencode.ai/docs/providers documents a newer ``providers``/``package`` schema;
  1.18.7 still takes the ``provider``/``npm``/``options`` one pinned below.
* Compaction (read 2026-12-09 from the 1.18.7 binary, and run against a real
  ``opencode serve`` with a fake local model): auto compaction fires once a call's tokens
  reach ``limit.context - min(limit.output, 32000)``, and never when the model has no
  ``limit`` (``context`` 0), which is what every attempt had before.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from foreman_inator.config import OLLAMA_URL, ModelEndpoint, default_models, key_ref
from foreman_inator.runner.opencode import (
    COMPACT_AT_TOKENS,
    PERMISSIONS,
    build_chat_config,
    build_config,
    server_env,
)

PROXY = "http://127.0.0.1:4100/a/9/v1"


RULES = Path("/state/attempts/a9-abc123-rules/foreman-inator-writer-rules.md")


def snapshot(npm: str, model: str, name: str, *, rules: Path | None = RULES) -> dict:
    """``build_config``'s output: with a rules file, the compaction limit and the file
    under ``instructions``; without one, compaction off and no limit."""
    ref = f"fman/{model}"
    entry: dict = {"name": name, "tool_call": True}
    if rules is not None:
        entry["limit"] = {"context": 112_000, "output": 32_000}
    out = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "fman": {
                "npm": npm,
                "name": "foreman-inator proxy",
                "options": {"baseURL": PROXY, "apiKey": "fman-proxy"},
                "models": {model: entry},
            }
        },
        "model": ref,
        "small_model": ref,
        "enabled_providers": ["fman"],
        "share": "disabled",
        "autoupdate": False,
        "snapshot": False,
        "lsp": False,
        "formatter": False,
        "compaction": {"auto": True} if rules is not None else {"auto": False},
        "permission": PERMISSIONS,
    }
    if rules is not None:
        out["instructions"] = [str(rules)]
    return out


def test_local_and_glm_configs_are_unchanged():
    local = ModelEndpoint("qwen", 2, "local", "qwen3.8:27b", OLLAMA_URL, "qwen")
    glm = ModelEndpoint(
        "glm", 3, "cloud", "glm-5.3", "https://api.z.ai/api/coding/paas/v4", "glm", key_ref("glm")
    )
    assert build_config(local, PROXY, rules_file=RULES) == snapshot(
        "@ai-sdk/openai-compatible", "qwen3.8:27b", "qwen"
    )
    assert build_config(glm, PROXY, rules_file=RULES) == snapshot(
        "@ai-sdk/openai-compatible", "glm-5.3", "glm"
    )
    assert build_config(glm, PROXY) == snapshot(
        "@ai-sdk/openai-compatible", "glm-5.3", "glm", rules=None
    )


def test_anthropic_wire_uses_the_anthropic_provider_at_the_proxy():
    opus = next(m for m in default_models() if m.name == "claude-opus")
    assert opus.wire == "anthropic"
    cfg = build_config(opus, PROXY + "/", rules_file=RULES)
    assert cfg == snapshot("@ai-sdk/anthropic", "claude-opus-5-5", "claude-opus")
    # @ai-sdk/anthropic posts to {baseURL}/messages: the proxy's Messages route
    assert cfg["provider"]["fman"]["options"]["baseURL"] + "/messages" == PROXY + "/messages"


def test_opencode_never_loads_instruction_files_itself(tmp_path: Path):
    """#64: our prompt is the only source of AGENTS.md / CLAUDE.md for the writer; the
    one ``instructions`` entry is the worker's own rules file."""
    for ep in default_models():
        assert "instructions" not in build_config(ep, PROXY)
        assert build_config(ep, PROXY, rules_file=RULES)["instructions"] == [str(RULES)]
    env = server_env(
        {"HOME": str(tmp_path), "PATH": "/usr/bin", "OPENCODE_DISABLE_PROJECT_CONFIG": "0"},
        config_file=tmp_path / "opencode.json",
        config_home=tmp_path / "config",
        data_home=tmp_path / "data",
        state_home=tmp_path / "state",
        cache_home=tmp_path / "cache",
        password="pw",
    )
    assert "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX" not in env  # OpenCode's default
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"  # project + nearby AGENTS.md
    assert env["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"  # every CLAUDE.md
    # the global <config>/opencode/AGENTS.md lives in the driver's own config dir
    assert env["XDG_CONFIG_HOME"] == str(tmp_path / "config")


def _usable_window(model: dict, cap: int = 32_000) -> int:
    """OpenCode 1.18.7's own rule (``SessionCompaction`` ``Is``/``vl``, no ``limit.input``):
    0 when the context is unknown, else context minus the call's output cap, ``cap``
    being ``OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX`` (default 32,000)."""
    limit = model.get("limit") or {"context": 0, "output": 0}
    if limit["context"] == 0:
        return 0  # OpenCode never compacts
    return limit["context"] - (min(limit["output"], cap) or cap)


def test_attempts_compact_once_the_context_reaches_the_threshold():
    """Ticket 46 attempt 160: 47 calls re-sending up to 229K tokens. Every attempt model
    now has a ``limit`` from which OpenCode's usable window is ``COMPACT_AT_TOKENS``, with
    auto compaction on; the output cap stays OpenCode's default, so ``max_tokens`` is the
    32000 the recorded requests already sent."""
    assert COMPACT_AT_TOKENS == 80_000
    for ep in default_models():
        off = build_config(ep, PROXY)  # no rules file: never compacts
        assert off["compaction"] == {"auto": False}
        assert _usable_window(off["provider"]["fman"]["models"][ep.model]) == 0
        cfg = build_config(ep, PROXY, rules_file=RULES)
        assert cfg["compaction"] == {"auto": True}
        model = cfg["provider"]["fman"]["models"][ep.model]
        assert _usable_window(model) == COMPACT_AT_TOKENS
        assert min(model["limit"]["output"], 32_000) == 32_000
        assert "input" not in model["limit"]  # would switch OpenCode to the other rule


def test_compaction_keeps_a_models_raised_output_limit():
    """A model's ``max_output_tokens`` reaches OpenCode as its cap (the env var); the
    compaction ``limit.output`` must not lower it back to 32,000 (``max_tokens`` is
    ``min(limit.output, cap)``), and the usable window stays ``COMPACT_AT_TOKENS``."""
    for ep in default_models():
        raised = replace(ep, max_output_tokens=64_000)
        model = build_config(raised, PROXY, rules_file=RULES)["provider"]["fman"]["models"][
            ep.model
        ]
        assert min(model["limit"]["output"], 64_000) == 64_000
        assert _usable_window(model, cap=64_000) == COMPACT_AT_TOKENS


def test_chats_never_compact_or_prune():
    """An auto summary would show up in the chat as the model's reply (so no model
    limit), and pruning breaks the provider's cache for longer than a chat repays it."""
    ladder = [ep for ep in default_models() if ep.name in ("glm", "claude-opus")]
    cfg = build_chat_config(ladder, ladder[0], PROXY)
    assert "compaction" not in cfg
    for prov in cfg["provider"].values():
        for model in prov["models"].values():
            assert _usable_window(model) == 0


def test_output_token_limit_is_passed_by_env_only_when_set(tmp_path: Path):
    kw = dict(
        config_file=tmp_path / "opencode.json",
        config_home=tmp_path / "config",
        data_home=tmp_path / "data",
        state_home=tmp_path / "state",
        cache_home=tmp_path / "cache",
        password="pw",
    )
    env = server_env({"PATH": "/usr/bin"}, max_output_tokens=64_000, **kw)
    assert env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] == "64000"
    # only the model's setting counts: the user's own variable is dropped with the
    # secrets (its name has TOKEN in it), so config.toml is the one place to set it
    mine = {"PATH": "/usr/bin", "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX": "48000"}
    assert "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX" not in server_env(mine, **kw)
    with_model = server_env(mine, max_output_tokens=64_000, **kw)
    assert with_model["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] == "64000"
    # a limit in opencode.json could only lower OpenCode's number, so none is written
    # without compaction (with it, see test_compaction_keeps_a_models_raised_output_limit)
    for ep in default_models():
        assert "limit" not in build_config(ep, PROXY)["provider"]["fman"]["models"][ep.model]
