"""The per-attempt OpenCode config in OpenCode 2.5's native shape: the provider package per
wire (#52), instruction-file loading switched off (#64), the denied tools, and compaction.

Rule 12 (read 2026-12-10): the 2.5.0 binary's ``GET /openapi.json`` (``Config.InfoEncoded``),
https://opencode.ai/docs/config, and runs against a real 2.5.0 ``opencode serve`` with a
fake model, which loaded this config (``GET /api/config``), offered exactly the tools in
``OFFERED_TOOLS``, refused every denied one by name, and compacted a session once its
context passed ``limit.context - max(limit.output, compaction.buffer)``.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from foreman_inator.config import OLLAMA_URL, ModelEndpoint, default_models, key_ref
from foreman_inator.runner.opencode import (
    ATTEMPT_COMPACTION,
    COMPACT_AT_TOKENS,
    COMPACTION_BUFFER,
    OFFERED_TOOLS,
    PERMISSIONS,
    build_chat_config,
    build_config,
    server_env,
)

PROXY = "http://127.0.0.1:4100/a/9/v1"
#: A rules file path as the driver makes one (``rules_dir_for``).
RULES = Path("/state/attempts/a9-abc123-rules/foreman-inator-writer-rules.md")
GLM = ModelEndpoint(
    "glm", 3, "cloud", "glm-5.3", "https://api.z.ai/api/coding/paas/v4", "glm", key_ref("glm")
)
LOCAL = ModelEndpoint("qwen", 2, "local", "qwen3.8:27b", OLLAMA_URL, "qwen")


def _model(cfg: dict, pid: str = "fman") -> tuple[str, dict]:
    ((mid, entry),) = cfg["providers"][pid]["models"].items()
    return mid, entry


def _effect(action: str, resource: str) -> str:
    """What ``PERMISSIONS`` decides for one action and resource, as OpenCode does: the
    last matching rule wins; ``*`` matches anything, a trailing ``*`` a prefix."""
    out = "ask"
    for r in PERMISSIONS:
        a_ok = (
            r["action"] == "*"
            or r["action"] == action
            or (r["action"].endswith("*") and action.startswith(r["action"][:-1]))
        )
        res = r["resource"]
        r_ok = (
            res == "*"
            or res == resource
            or (res.endswith("*") and resource.startswith(res[:-1]))
            or (res.startswith("*") and resource.endswith(res[1:]))
        )
        if a_ok and r_ok:
            out = r["effect"]
    return out


def test_glm_and_local_configs_in_the_native_shape():
    cfg = build_config(GLM, PROXY, rules_file=RULES)
    assert cfg["providers"]["fman"]["package"] == "aisdk:@ai-sdk/openai-compatible"
    assert cfg["providers"]["fman"]["settings"] == {"baseURL": PROXY, "apiKey": "fman-proxy"}
    assert cfg["model"] == {"providerID": "fman", "model": "glm-5.3"}
    assert cfg["agents"] == {"title": {"model": {"providerID": "fman", "model": "glm-5.3"}}}
    assert cfg["policies"] == [
        {"action": "provider.use", "resource": "*", "effect": "deny"},
        {"action": "provider.use", "resource": "fman", "effect": "allow"},
    ]
    for key, value in {"update": "disable", "share": "disabled", "snapshots": False,
                       "lsp": False, "formatter": False, "warming": False,
                       "websearch": False, "automations": False}.items():  # fmt: skip
        assert cfg[key] == value, key
    assert cfg["instructions"] == [str(RULES)]
    assert "provider" not in cfg and "permission" not in cfg  # no 1.18 keys
    mid, entry = _model(cfg)
    assert mid == "glm-5.3" and entry["name"] == "glm" and entry["capabilities"] == {"tools": True}


def test_anthropic_wire_uses_the_anthropic_package_at_the_proxy():
    opus = next(m for m in default_models() if m.name == "claude-opus")
    assert opus.wire == "anthropic"
    cfg = build_config(opus, PROXY + "/", rules_file=RULES)
    prov = cfg["providers"]["fman"]
    assert prov["package"] == "aisdk:@ai-sdk/anthropic"
    # @ai-sdk/anthropic posts to {baseURL}/messages: the proxy's Messages route
    assert prov["settings"]["baseURL"] + "/messages" == PROXY + "/messages"


def test_opencode_never_loads_instruction_files_itself(tmp_path: Path):
    """#64: our prompt is the only source of the repo's AGENTS.md / CLAUDE.md for the
    writer; the one ``instructions`` entry is the worker's own rules file."""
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
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"  # repo opencode.json + root AGENTS.md
    assert env["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"  # every CLAUDE.md
    assert env["XDG_CONFIG_HOME"] == str(tmp_path / "config")
    # names 2.5 no longer reads are not passed
    for gone in ("OPENCODE_SERVER_USERNAME", "OPENCODE_DISABLE_SHARE",
                 "OPENCODE_DISABLE_LSP_DOWNLOAD", "OPENCODE_DISABLE_EXTERNAL_SKILLS"):  # fmt: skip
        assert gone not in env, gone


def test_only_the_intended_tools_are_allowed():
    """What a real 2.5.0 server offered under these rules (2026-12-10): exactly
    ``OFFERED_TOOLS``. Everything else, the Code Mode, skill, automation and OpenCode
    tools included, is denied by name and by the catch-all."""
    assert {
        "read", "edit", "write", "glob", "grep", "shell", "subagent", "opencode_worktree_remove"
    } == OFFERED_TOOLS  # fmt: skip
    for tool in ("read", "edit", "glob", "grep", "shell", "subagent"):
        assert _effect(tool, "src/x.py") == "allow", tool
    for tool in ("execute", "skill", "automation_create", "automation_list",
                 "opencode_worktree_create", "opencode_session_move", "opencode_models",
                 "opencode_read_mcp_resource", "webfetch", "websearch", "question",
                 "external_directory", "doom_loop", "some_future_tool"):  # fmt: skip
        assert _effect(tool, "*") == "deny", tool
    assert '"ask"' not in str(PERMISSIONS)  # an unattended run never waits for a human


def test_edit_rules_refuse_worktree_removal_but_not_edits():
    """``opencode_worktree_remove`` asks ``edit`` for ``.`` (its own worktree) or an
    absolute path (any other); a normal edit's resource is relative (2.5.0, real server)."""
    for resource in (".", "/private/tmp/wt", "/Users/me/repo"):
        assert _effect("edit", resource) == "deny", resource
    for resource in ("a.txt", "sub/deep.txt", ".hidden", "with space.txt", "newdir/x.txt"):
        assert _effect("edit", resource) == "allow", resource
    assert _effect("read", "secrets/.env") == "deny" and _effect("read", ".env.example") == "allow"


def test_attempts_compact_at_80k_on_cloud_models_with_a_rules_file():
    assert COMPACT_AT_TOKENS == 80_000
    cfg = build_config(GLM, PROXY, rules_file=RULES)
    assert cfg["compaction"] == ATTEMPT_COMPACTION
    assert ATTEMPT_COMPACTION["background"] is False and ATTEMPT_COMPACTION["auto"] is True
    _, entry = _model(cfg)
    limit = entry["limit"]
    # OpenCode 2.5 compacts at the window less the buffer; the output cap is not part of it.
    assert limit["context"] - cfg["compaction"]["buffer"] == COMPACT_AT_TOKENS
    assert cfg["compaction"]["buffer"] >= max(limit["output"], COMPACTION_BUFFER)
    # The live case that compacted at 120K: an output cap above the least buffer.
    raised = build_config(replace(GLM, max_output_tokens=64_000), PROXY, rules_file=RULES)
    _, entry = _model(raised)
    assert entry["limit"] == {"context": 144_000, "output": 64_000}
    assert raised["compaction"]["buffer"] == 64_000
    assert entry["limit"]["context"] - raised["compaction"]["buffer"] == COMPACT_AT_TOKENS
    small = build_config(replace(GLM, max_output_tokens=8_000), PROXY, rules_file=RULES)
    _, entry = _model(small)
    assert small["compaction"]["buffer"] == COMPACTION_BUFFER
    assert entry["limit"]["context"] - small["compaction"]["buffer"] == COMPACT_AT_TOKENS


def test_no_compaction_without_rules_or_on_a_local_model():
    assert build_config(GLM, PROXY)["compaction"] == {"auto": False}
    local = build_config(LOCAL, PROXY, rules_file=RULES)
    assert local["compaction"] == {"auto": False}
    assert local["instructions"] == [str(RULES)]  # the rules still reach its system prompt
    _, entry = _model(build_config(GLM, PROXY))
    assert entry["limit"]["output"] == 32_000  # the output cap is set either way


def test_chats_never_compact():
    ladder = [ep for ep in default_models() if ep.name in ("glm", "claude-opus")]
    cfg = build_chat_config(ladder, ladder[0], PROXY)
    assert cfg["compaction"] == {"auto": False}
    assert cfg["permissions"] == PERMISSIONS
