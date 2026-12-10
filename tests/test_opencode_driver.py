"""OpenCode driver tests (todo #10). Never starts the real `opencode` or reaches a model:
the driver runs `tests/fakes/opencode.py` as its binary, or talks to it in-process."""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from fakes.opencode import (
    FakeOpenCode,
    FakeOpenCodeServer,
    Script,
    ask_permission,
    ask_question,
    bash,
    crash,
    edit,
    fail,
    hang,
    read,
    say,
    spawn_child,
    tool,
)
from foreman_inator.config import ModelEndpoint
from foreman_inator.runner import opencode as oc
from foreman_inator.runner.opencode import (
    OUTCOME_FAILED,
    OpenCodeDriver,
    OpenCodeError,
    OpenCodeServer,
    OpenCodeSession,
    TextEvent,
    ToolEvent,
    build_config,
    iter_sse,
    parse_event,
)
from foreman_inator.runner.worktree import GitIdentity, Worktree, WorktreeManager
from foreman_inator.tracing import (
    Recorder,
    attempt_span,
    attempt_span_id,
    capture_spans,
    ticket_span,
)
from foreman_inator.worker_setup import could_not_run

ENDPOINT = ModelEndpoint(
    "qwen3.6-35b-a3b", 1, "local", "qwen3.6:35b-a3b", "http://127.0.0.1:11434/v1", "qwen"
)
PROXY = "http://127.0.0.1:47999/a/7/v1"
SEED = {
    "GIT_AUTHOR_NAME": "Seed",
    "GIT_AUTHOR_EMAIL": "seed@example.invalid",
    "GIT_COMMITTER_NAME": "Seed",
    "GIT_COMMITTER_EMAIL": "seed@example.invalid",
}


def git(*args: str, cwd: Path) -> str:
    env = (
        {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        | SEED
        | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    )
    p = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


@pytest.fixture
def worktree(tmp_path: Path) -> Worktree:
    remote = tmp_path / "remote" / "acme" / "widgets.git"
    remote.mkdir(parents=True)
    git("init", "-q", "--bare", "--initial-branch=trunk", cwd=remote)
    seed = tmp_path / "seed"
    seed.mkdir()
    git("init", "-q", "--initial-branch=trunk", cwd=seed)
    (seed / "app.py").write_text("def hello():\n    return 'hi'\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "--no-gpg-sign", "-m", "first", cwd=seed)
    git("push", "-q", str(remote), "trunk", cwd=seed)
    mgr = WorktreeManager(tmp_path / "home" / "worktrees", identity=GitIdentity("bot", "b@x.y"))
    return mgr.create("acme/widgets", "trunk", 7, 1, clone_url=str(remote))


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie still answers kill(0); ask ps for its state
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(st.stdout.strip()) and not st.stdout.strip().startswith("Z")


def wait_dead(pid: int, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return False


def run(fake: FakeOpenCode, worktree, attempt_id: int = 7, **kw):
    timeout = kw.pop("timeout", 20.0)
    driver = fake.driver(**kw)
    return driver.run(
        attempt_id=attempt_id,
        worktree=worktree,
        prompt="Change hello() to return 'hello'.",
        endpoint=ENDPOINT,
        proxy_base_url=PROXY,
        timeout=timeout,
    )


def read_rows(path: Path) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


# --------------------------------------------------------------------------- verify bullet 1


def test_scripted_edit_yields_tool_spans_rows_and_diff(tmp_path: Path, worktree: Worktree):
    script = Script(
        [
            read("app.py"),
            tool("grep", {"pattern": "hello"}, "app.py:1: def hello():"),
            edit("app.py", "def hello():\n    return 'hello'\n"),
            bash("echo checked"),
            tool("bash", {"command": "false"}, error="exit 1"),
            say("Changed hello() to return 'hello'."),
        ],
        tokens_in=321,
        tokens_out=45,
    )
    fake = FakeOpenCode(tmp_path / "oc", script)
    rec_dir = tmp_path / "recordings"
    with capture_spans() as exporter, ticket_span(3, title="t") as tt:
        with (
            attempt_span(7, variant_id="v", model=ENDPOINT.name, tier=1, trigger="first"),
            Recorder(rec_dir, 3, 7, trace_id=tt.trace_id) as rec,
        ):
            result = run(fake, worktree)
            rec_path = rec.path
        spans = exporter.get_finished_spans()

    assert result.status == "finished" and result.finished
    assert result.outcome is None
    assert result.final_message == "Changed hello() to return 'hello'."
    assert (result.tool_calls, result.tool_errors, result.edits) == (5, 1, 1)
    assert result.assistant_messages == 1
    assert (result.tokens_in, result.tokens_out) == (321, 45)
    assert any(f.endswith("app.py") for f in result.files_edited)

    tools = sorted((s for s in spans if s.name == "tool.call"), key=lambda s: s.start_time)
    assert [s.attributes["tool.name"] for s in tools] == ["read", "grep", "edit", "bash", "bash"]
    assert [s.attributes["tool.kind"] for s in tools] == [
        "read",
        "search",
        "edit",
        "shell",
        "shell",
    ]
    assert [s.attributes["tool.is_error"] for s in tools] == [False, False, False, False, True]
    assert "checked" in tools[3].attributes["output.value"]
    want_parent = int(attempt_span_id(tt.trace_id, 7), 16)
    assert all(s.parent.span_id == want_parent for s in tools)
    assert all(s.attributes["attempt.id"] == 7 and s.attributes["ticket.id"] == 3 for s in tools)
    assert not any(s.name == "llm.call" for s in spans)  # those come from the proxy (#9)

    rows = read_rows(rec_path)
    spoken = [r["kind"] for r in rows if r["kind"] in ("user", "llm", "tool")]
    assert spoken == ["user"] + ["tool"] * 5
    assert rows[1]["text"].startswith("Change hello()")
    tool_rows = [r for r in rows if r["kind"] == "tool"]
    assert tool_rows[2]["name"] == "edit" and tool_rows[2]["is_error"] is False
    assert tool_rows[4]["is_error"] is True and tool_rows[4]["content"] == "exit 1"

    assert worktree.changed_files() == ["app.py"]
    stats = worktree.diff_stats()
    assert stats.diff_files == 1 and stats.diff_lines > 0
    assert "return 'hello'" in worktree.diff_text()


# --------------------------------------------------------------------------- verify bullet 2


def test_timeout_aborts_the_session_and_marks_failed_checks(tmp_path: Path, worktree):
    """Non-vacuity: with the abort call removed from `_drive`, the driver waits the whole
    abort grace (120 s) for an idle that never comes and pytest-timeout (60 s) fails it."""
    fake = FakeOpenCode(tmp_path / "oc", Script([edit("app.py", "x = 1\n"), hang()]))
    t0 = time.monotonic()
    result = run(fake, worktree, timeout=2.0, abort_grace=120.0)
    assert result.status == "timed_out"
    assert result.outcome == OUTCOME_FAILED == "failed_checks"
    assert "timed out" in (result.error or "")
    assert time.monotonic() - t0 < 30
    assert any(c["path"].endswith("/abort") for c in fake.calls())
    assert result.tool_calls == 1  # work before the timeout is still reported
    (launch,) = fake.launches()
    assert wait_dead(launch["pid"])


def test_server_that_ignores_abort_is_killed_after_the_grace(tmp_path: Path, worktree):
    fake = FakeOpenCode(tmp_path / "oc", Script([hang()], ignore_abort=True))
    t0 = time.monotonic()
    result = run(fake, worktree, timeout=1.0, abort_grace=1.0)
    assert result.status == "timed_out" and result.outcome == "failed_checks"
    assert time.monotonic() - t0 < 20
    (launch,) = fake.launches()
    assert wait_dead(launch["pid"])


def run_with_budget(fake: FakeOpenCode, worktree, budget_stop, timeout: float = 120.0):
    return fake.driver(abort_grace=120.0).run(
        attempt_id=7,
        worktree=worktree,
        prompt="Change hello() to return 'hello'.",
        endpoint=ENDPOINT,
        proxy_base_url=PROXY,
        timeout=timeout,
        budget_stop=budget_stop,
    )


def test_a_budget_stop_aborts_the_session_promptly(tmp_path: Path, worktree):
    """#58: once ``budget_stop`` returns a detail the session is aborted (not killed, not
    cancelled) and the result says the budget stopped it, long before the timeout."""
    fake = FakeOpenCode(tmp_path / "oc", Script([edit("app.py", "x = 1\n"), hang()]))
    t0 = time.monotonic()
    asked: list[float] = []

    def budget_stop() -> str | None:
        now = time.monotonic()
        asked.append(now)
        # A second after the first poll, not after t0: on a loaded machine the server can
        # take over a second to start, and the stop must not fire on the only poll.
        return "sent 9 input tokens of 5" if now - asked[0] > 1.0 else None

    result = run_with_budget(fake, worktree, budget_stop)
    elapsed = time.monotonic() - t0
    assert result.status == "budget_stopped" and not result.finished
    assert result.outcome == OUTCOME_FAILED and not result.cancelled
    assert result.error == "stopped at the per-attempt budget (sent 9 input tokens of 5)"
    assert elapsed < 30  # the timeout is 120 s and the abort grace 120 s
    assert any(c["path"].endswith("/abort") for c in fake.calls())
    assert result.tool_calls == 1  # the work before the stop is still reported
    # Polled often: the loop asks at most 1 s apart (the margin is for a loaded machine).
    assert max(b - a for a, b in zip(asked, asked[1:], strict=False)) < 5.0
    assert could_not_run(result) is None  # never re-launched as "could not start"
    (launch,) = fake.launches()
    assert wait_dead(launch["pid"])


def test_a_budget_stop_that_never_fires_changes_nothing(tmp_path: Path, worktree):
    fake = FakeOpenCode(tmp_path / "oc", Script([edit("app.py", "x = 1\n"), say("Done.")]))
    result = run_with_budget(fake, worktree, lambda: None)
    assert result.status == "finished" and result.error is None and result.outcome is None
    assert not any(c["path"].endswith("/abort") for c in fake.calls())


def test_default_timeout_is_twenty_minutes():
    assert oc.DEFAULT_TIMEOUT == 1200.0
    assert OpenCodeDriver().timeout == 1200.0


# --------------------------------------------------------------------------- cleanup


@pytest.mark.parametrize("exc", [RuntimeError, KeyboardInterrupt])
def test_process_group_is_killed_on_exception_and_ctrl_c(tmp_path: Path, worktree, exc):
    fake = FakeOpenCode(tmp_path / "oc", Script([spawn_child(), say("working"), hang()]))

    def boom(ev):
        if isinstance(ev, TextEvent) and ev.text == "working":
            raise exc("stop")

    with pytest.raises(exc):
        run(fake, worktree, on_event=boom)
    (launch,) = fake.launches()
    (child,) = fake.children()
    assert launch["pgid"] == launch["pid"]  # its own group, so the child goes with it
    assert wait_dead(launch["pid"])
    assert wait_dead(child)
    assert not list((tmp_path / "oc" / "state" / "attempts").iterdir())


def test_state_dir_is_removed_and_kept_on_request(tmp_path: Path, worktree):
    fake = FakeOpenCode(tmp_path / "oc", Script([say("ok")]))
    run(fake, worktree)
    assert not list((tmp_path / "oc" / "state" / "attempts").iterdir())
    run(fake, worktree, keep_state=True)
    (kept,) = (tmp_path / "oc" / "state" / "attempts").iterdir()
    assert (kept / "opencode.json").is_file() and (kept / "serve.log").is_file()


# --------------------------------------------------------------------------- headless setup


def test_config_env_and_isolation(tmp_path: Path, worktree, monkeypatch):
    base_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "user-home"),
        "LANG": "C",
        "ANTHROPIC_API_KEY": "sk-fake",
        "GITHUB_TOKEN": "ghs_fake",
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
        "OPENCODE_CONFIG": "/user/global/opencode.json",
        "XDG_CONFIG_HOME": "/user/.config",
        "MY_SECRET": "x",
    }
    fake = FakeOpenCode(tmp_path / "oc", Script([say("ok")]))
    result = run(fake, worktree, base_env=base_env)
    assert result.finished
    (launch,) = fake.launches()
    assert Path(launch["cwd"]).resolve() == worktree.path.resolve()
    assert launch["argv"][-6:] == ["serve", "--pure", "--hostname", "127.0.0.1", "--port", "0"]

    cfg = launch["config"]
    prov = cfg["provider"]["fman"]
    assert prov["options"]["baseURL"] == PROXY
    assert prov["npm"] == "@ai-sdk/openai-compatible"
    assert list(prov["models"]) == ["qwen3.6:35b-a3b"]
    assert cfg["model"] == "fman/qwen3.6:35b-a3b" and cfg["enabled_providers"] == ["fman"]
    assert cfg["share"] == "disabled" and cfg["autoupdate"] is False
    perms = json.dumps(cfg["permission"])
    assert '"ask"' not in perms  # an unattended run never waits for a human
    assert cfg["permission"]["external_directory"] == "deny"
    assert cfg["permission"]["question"] == "deny"
    assert cfg["permission"]["doom_loop"] == "deny"

    env = launch["env"]
    assert env["OPENCODE_CONFIG"] == launch["config_path"] != "/user/global/opencode.json"
    for k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        p = Path(env[k]).resolve()
        assert p.is_relative_to((tmp_path / "oc" / "state").resolve()), k
        assert not p.is_relative_to(worktree.path.resolve()), k
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    assert len(env["OPENCODE_SERVER_PASSWORD"]) >= 20
    for gone in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "MY_SECRET"):
        assert gone not in launch["env_names"]
    assert not Path(launch["config_path"]).resolve().is_relative_to(worktree.path.resolve())

    # every request carried the password (the fake answers 401 otherwise) and the directory
    calls = fake.calls()
    assert {c["path"] for c in calls} >= {"/session", "/event"}
    assert all(c["query"].get("directory") == [str(worktree.path.resolve())] for c in calls)
    prompt = next(c for c in calls if c["path"].endswith("/prompt_async"))
    assert prompt["body"]["model"] == {"providerID": "fman", "modelID": "qwen3.6:35b-a3b"}
    assert prompt["body"]["parts"] == [
        {"type": "text", "text": "Change hello() to return 'hello'."}
    ]
    assert worktree.changed_files() == []  # nothing of ours lands in the PR diff


def test_build_config_strips_trailing_slash():
    cfg = build_config(ENDPOINT, "http://127.0.0.1:1/a/9/v1/")
    assert cfg["provider"]["fman"]["options"]["baseURL"] == "http://127.0.0.1:1/a/9/v1"


def test_state_dir_inside_the_worktree_is_refused(worktree):
    server = OpenCodeServer(
        worktree.path,
        config={},
        attempt_dir=worktree.path / ".oc",
        shared_dir=worktree.path / ".oc-shared",
    )
    with pytest.raises(OpenCodeError, match="outside the worktree"):
        server.start()


def test_permission_and_question_asks_are_rejected(tmp_path: Path, worktree):
    fake = FakeOpenCode(
        tmp_path / "oc", Script([ask_permission("bash", ["rm -rf /"]), ask_question(), say("ok")])
    )
    t0 = time.monotonic()
    result = run(fake, worktree)
    assert result.finished and result.permission_rejections == 2
    assert time.monotonic() - t0 < 15  # no 30 s wait in the fake: we answered at once
    replies = [c for c in fake.calls() if c["path"].startswith("/permission/")]
    assert replies and replies[0]["body"]["reply"] == "reject"
    assert any(c["path"].endswith("/reject") and "/question/" in c["path"] for c in fake.calls())


# --------------------------------------------------------------------------- failures


def test_session_error_is_errored_failed_checks(tmp_path: Path, worktree):
    fake = FakeOpenCode(tmp_path / "oc", Script([say("trying"), fail("upstream 500")]))
    result = run(fake, worktree)
    assert result.status == "errored" and result.outcome == "failed_checks"
    assert "upstream 500" in (result.error or "")


def test_server_crash_mid_run_is_errored(tmp_path: Path, worktree):
    fake = FakeOpenCode(tmp_path / "oc", Script([say("x"), crash(3)]))
    result = run(fake, worktree, timeout=30.0)
    assert result.status == "errored" and result.outcome == "failed_checks"


def test_startup_failure_is_errored(tmp_path: Path, worktree):
    bad = tmp_path / "bad-opencode"
    bad.write_text("#!/bin/sh\necho 'config invalid' >&2\nexit 1\n")
    bad.chmod(0o755)
    driver = OpenCodeDriver(opencode_bin=str(bad), state_root=tmp_path / "state")
    result = driver.run(
        attempt_id=1, worktree=worktree, prompt="x", endpoint=ENDPOINT, proxy_base_url=PROXY
    )
    assert result.status == "errored" and result.outcome == "failed_checks"
    assert "config invalid" in (result.error or "")


def test_a_models_output_limit_reaches_the_opencode_process(tmp_path: Path, worktree):
    """Issue #159 (2026-12-10): OpenCode's default of 32,000 output tokens went to
    reasoning four times and the reply came back empty. The env var is the only way to
    raise it (see ``server_env``)."""
    echo = tmp_path / "echo-opencode"
    echo.write_text('#!/bin/sh\necho "cap=[$OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX]" >&2\nexit 1\n')
    echo.chmod(0o755)
    base = {k: v for k, v in os.environ.items() if k != "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"}
    driver = OpenCodeDriver(opencode_bin=str(echo), state_root=tmp_path / "state", base_env=base)

    def cap(endpoint: ModelEndpoint, attempt_id: int) -> str:
        result = driver.run(
            attempt_id=attempt_id, worktree=worktree, prompt="x", endpoint=endpoint,
            proxy_base_url=PROXY,
        )  # fmt: skip
        return result.error or ""

    assert "cap=[64000]" in cap(replace(ENDPOINT, max_output_tokens=64_000), 1)
    assert "cap=[]" in cap(ENDPOINT, 2)  # unset: OpenCode's own default


# --------------------------------------------------------------------------- the HTTP adapter


def test_adapter_against_fake_server_in_process(tmp_path: Path):
    (tmp_path / "w").mkdir()
    server = FakeOpenCodeServer(
        Script([edit("a.txt", "A\n"), say("all done")]), directory=tmp_path / "w", password="pw"
    )
    url = server.start()
    try:
        bad = OpenCodeSession(url, directory=tmp_path / "w", auth=("opencode", "nope"))
        with pytest.raises(OpenCodeError, match="401"):
            bad.health()
        bad.close()
        api = OpenCodeSession(url, directory=tmp_path / "w", auth=("opencode", "pw"))
        assert api.health()["version"] == "1.18.7"
        stop = threading.Event()
        got: list = []
        events = api.events(stop)
        assert isinstance(next(events), oc.Connected)
        sid = api.create("t")
        api.prompt("go", model_id="m")
        for ev in events:
            got.append(ev)
            if isinstance(ev, oc.IdleEvent) and any(
                isinstance(e, oc.StatusEvent) and e.status == "busy" for e in got
            ):
                break
        stop.set()
        tools = [e for e in got if isinstance(e, ToolEvent)]
        assert [(t.name, t.is_error) for t in tools] == [("write", False)]
        assert (tmp_path / "w" / "a.txt").read_text() == "A\n"
        assert api.final_text() == "all done"
        assert api.abort() is True
        assert server.aborted and sid in server.sessions
        api.close()
    finally:
        server.stop()


def test_parse_event_shapes_from_opencode_1_18_7():
    # Shapes as seen from the real server (GET /event) and its OpenAPI document.
    assert parse_event({"id": "evt_1", "type": "server.connected", "properties": {}}) == (
        oc.Connected()
    )
    assert parse_event(
        {"type": "session.status", "properties": {"sessionID": "ses_1", "status": {"type": "idle"}}}
    ) == oc.StatusEvent("ses_1", "idle")
    assert parse_event({"type": "session.idle", "properties": {"sessionID": "ses_1"}}) == (
        oc.IdleEvent("ses_1")
    )
    part = {
        "id": "prt_1",
        "sessionID": "ses_1",
        "messageID": "msg_1",
        "type": "tool",
        "callID": "call_1",
        "tool": "bash",
        "state": {
            "status": "error",
            "input": {"command": "false"},
            "error": "exit 1",
            "time": {"start": 1000, "end": 2000},
        },
    }
    ev = parse_event({"type": "message.part.updated", "properties": {"part": part, "time": 1}})
    assert ev == ToolEvent(
        "call_1", "bash", {"command": "false"}, "exit 1", True, "ses_1", 1000, 2000, "msg_1"
    )
    part["state"] = {"status": "running", "input": {}, "time": {"start": 1}}
    assert parse_event({"type": "message.part.updated", "properties": {"part": part}}) == (
        oc.ToolStartedEvent("call_1", "msg_1", "ses_1")
    )
    err = parse_event(
        {
            "type": "session.error",
            "properties": {
                "sessionID": "ses_1",
                "error": {"name": "MessageAbortedError", "data": {"message": "aborted"}},
            },
        }
    )
    assert err == oc.ErrorEvent("ses_1", "MessageAbortedError", "MessageAbortedError: aborted")
    assert parse_event({"type": "lsp.updated", "properties": {}}) is None


class _NoStoredSession:
    """An ``OpenCodeSession`` whose ``GET /session/{id}/message`` fails."""

    def final_text(self) -> None:
        raise OpenCodeError("GET /session/ses_1/message: 500")


def test_the_users_message_part_never_becomes_the_attempts_model_text():
    """#86 (GH #93), the writer's side: OpenCode publishes a text part for the *user*
    message too (the fake server does as well). The attempt's final text is the assistant
    message's, also when the stored session cannot be read and it comes from the parts
    seen on the event stream; a turn that ended before the model said anything has no
    final text, never the prompt."""
    api = _NoStoredSession()
    user = [
        oc.MessageEvent("ses_1", "msg_u", "user", True),
        TextEvent("ses_1", "msg_u", "prt_u", "Change hello() to return 'hello'."),
    ]
    model = [
        oc.MessageEvent("ses_1", "msg_a", "assistant", False),
        TextEvent("ses_1", "msg_a", "prt_a", "Hel"),
        TextEvent("ses_1", "msg_a", "prt_a", "Hello"),
    ]
    cut_off, answered = oc._Run(session_id="ses_1"), oc._Run(session_id="ses_1")
    for ev in user:
        assert oc.handle_event(ev, cut_off, api, lambda tool_ev: None) is False
    for ev in user + model:
        assert oc.handle_event(ev, answered, api, lambda tool_ev: None) is False
    assert cut_off.user_messages == {"msg_u"} and cut_off.assistant == {}
    assert oc.run_final_text(api, cut_off) == ""
    assert list(answered.assistant) == ["msg_a"]
    assert oc.run_final_text(api, answered) == "Hello"


class _StoredMessages(OpenCodeSession):
    """An ``OpenCodeSession`` that serves a fixed ``GET /session/{id}/message`` list."""

    def __init__(self, stored: list[dict]):
        self.stored = stored

    def messages(self) -> list[dict]:
        return self.stored


def _msg(role: str, *texts: str, **info) -> dict:
    parts = [{"type": "step-start"}] + [{"type": "text", "text": t} for t in texts]
    return {"info": {"role": role, **info}, "parts": parts}


def test_a_compaction_summary_is_never_the_attempts_final_text():
    """Shapes from the real 1.18.7 server after an auto compaction (2026-12-09): a user
    message with a ``compaction`` part, the summary as an assistant message with
    ``summary: true`` / ``mode: "compaction"``, then a synthetic "Continue" user message.
    A run stopped right there (budget, timeout) ends on the summary; its final text is
    the writer's last own words, from the stored session and from the event stream."""
    work = _msg("assistant", "Reading the tests first.", mode="build")
    summary = _msg("assistant", "## Objective\n- fix it", mode="compaction", summary=True)
    api = _StoredMessages([_msg("user", "Fix it."), work, summary])
    assert api.final_text() == "Reading the tests first."

    ev = parse_event(
        {
            "type": "message.updated",
            "properties": {"info": {"id": "msg_s", "sessionID": "ses_1", "role": "assistant",
                                    "summary": True, "mode": "compaction", "time": {},
                                    "finish": "stop"}},
        }
    )  # fmt: skip
    assert isinstance(ev, oc.MessageEvent) and ev.summary is True and ev.finish == "stop"
    run = oc._Run(session_id="ses_1")
    for e in [
        oc.MessageEvent("ses_1", "msg_a", "assistant", True),
        TextEvent("ses_1", "msg_a", "prt_a", "Reading the tests first."),
        ev,
        TextEvent("ses_1", "msg_s", "prt_s", "## Objective"),
    ]:
        oc.handle_event(e, run, api, lambda tool_ev: None)
    assert oc.run_final_text(_NoStoredSession(), run) == "Reading the tests first."


def test_iter_sse():
    lines = iter(
        [": keepalive", 'data: {"type": "a"}', "", "event: x", 'data: {"type":', 'data: "b"}', ""]
    )
    assert list(iter_sse(lines)) == [{"type": "a"}, {"type": "b"}]


def _sandbox_on(tmp_path: Path, worktree, monkeypatch):
    """A sandbox policy with mode "on" whose launch is not wrapped in sandbox-exec (the
    fake runs on any OS; the real profile is tested on its own): what the driver decides
    from "the writer is sandboxed"."""
    from foreman_inator.runner import sandbox as sb

    monkeypatch.setattr(oc.sandbox_mod, "wrap", lambda argv, policy: list(argv))
    scratch = tmp_path / "sandbox-scratch"
    scratch.mkdir(exist_ok=True)
    return sb.Policy.create(worktree.path, scratch, mode="on")


def test_the_writer_rules_go_to_a_read_only_file_outside_the_writers_reach(
    tmp_path: Path, worktree, monkeypatch
):
    """Review of the compaction change: after a compaction the user prompt is gone, so
    the trusted Rules and Steps (``WriterPrompt.rules``, plus ``RULES_FILE_NOTE``) go in a
    file the config lists under ``instructions``, which OpenCode keeps in the system
    prompt of every call. It sits beside the attempt's state dir, not in it (the writer's
    sandbox may write the state dir), read-only on disk, and goes with the state."""
    from foreman_inator.tickets.prompt import build_writer_prompt
    from test_ticket_prompt import attempt, ticket

    wp = build_writer_prompt(ticket(), attempt(1), verify_command="make test")
    policy = _sandbox_on(tmp_path, worktree, monkeypatch)
    fake = FakeOpenCode(tmp_path / "oc", Script([say("Done.")]))
    fake.driver(keep_state=True).run(
        attempt_id=7, worktree=worktree, prompt=wp.text, endpoint=ENDPOINT,
        proxy_base_url=PROXY, timeout=20.0, writer_rules=wp.rules, sandbox=policy,
    )  # fmt: skip
    (launch,) = fake.launches()
    assert launch["config"]["compaction"] == {"auto": True}
    (rules,) = launch["config"]["instructions"]
    path = Path(rules)
    state = Path(launch["env"]["OPENCODE_CONFIG"]).parent
    assert path.is_absolute() and path.name == oc.WRITER_RULES_FILE
    assert path.parent == oc.rules_dir_for(state) and path.parent.parent == state.parent
    assert state not in path.parents and worktree.path.resolve() not in path.parents
    assert path.read_text() == f"{wp.rules.rstrip()}\n\n{oc.RULES_FILE_NOTE}\n"
    assert path.stat().st_mode & 0o777 == 0o444
    assert path.parent.stat().st_mode & 0o777 == 0o555
    oc.remove_rules_dir(path.parent)
    assert not path.parent.exists()

    # Without keep_state the rules go with the state dir.
    gone = FakeOpenCode(tmp_path / "oc3", Script([say("Done.")]))
    gone.driver().run(
        attempt_id=8, worktree=worktree, prompt=wp.text, endpoint=ENDPOINT,
        proxy_base_url=PROXY, timeout=20.0, writer_rules=wp.rules, sandbox=policy,
    )  # fmt: skip
    (launch,) = gone.launches()
    assert not Path(launch["config"]["instructions"][0]).parent.exists()


def test_without_a_rules_file_the_attempt_never_compacts(tmp_path: Path, worktree, monkeypatch):
    """No Rules and Steps to keep (a prompt not built from a writer template), or the
    file cannot be written: the attempt still runs, with compaction off, rather than
    compact and go on from a summary's paraphrase of its rules."""
    plain = FakeOpenCode(tmp_path / "oc", Script([say("Done.")]))
    assert run(plain, worktree).status == "finished"
    (launch,) = plain.launches()
    assert "instructions" not in launch["config"]
    assert launch["config"]["compaction"] == {"auto": False}

    def disk_full(*a, **k):
        raise OSError(28, "No space left on device")

    policy = _sandbox_on(tmp_path, worktree, monkeypatch)
    monkeypatch.setattr(oc, "write_rules_file", disk_full)
    broken = FakeOpenCode(tmp_path / "oc2", Script([say("Done.")]))
    result = broken.driver().run(
        attempt_id=7, worktree=worktree, prompt="x", endpoint=ENDPOINT,
        proxy_base_url=PROXY, timeout=20.0, writer_rules="Rules.\n", sandbox=policy,
    )  # fmt: skip
    assert result.status == "finished"
    (launch,) = broken.launches()
    assert "instructions" not in launch["config"]
    assert launch["config"]["compaction"] == {"auto": False}


def test_an_unsandboxed_attempt_never_compacts(tmp_path: Path, worktree):
    """Without a sandbox (none, or mode "off") the writer could chmod and rewrite its own
    rules file, which OpenCode re-reads into every system prompt: no file is written,
    and the attempt runs without compaction."""
    from foreman_inator.runner import sandbox as sb

    off = sb.Policy(worktree=worktree.path, scratch=tmp_path, mode="off")
    for i, policy in enumerate((None, off)):
        fake = FakeOpenCode(tmp_path / f"oc{i}", Script([say("Done.")]))
        fake.driver(keep_state=True).run(
            attempt_id=7, worktree=worktree, prompt="x", endpoint=ENDPOINT,
            proxy_base_url=PROXY, timeout=20.0, writer_rules="Rules.\n", sandbox=policy,
        )  # fmt: skip
        (launch,) = fake.launches()
        assert "instructions" not in launch["config"]
        assert launch["config"]["compaction"] == {"auto": False}
        assert not list((tmp_path / f"oc{i}" / "state" / "attempts").glob("*-rules"))


def test_the_rules_dir_is_removed_when_the_launch_fails_before_the_server(
    tmp_path: Path, worktree, monkeypatch
):
    """An error between writing the rules and starting the server (building the server,
    the recorder's prompt row) still removes the rules dir."""
    policy = _sandbox_on(tmp_path, worktree, monkeypatch)

    class Boom(RuntimeError):
        pass

    def broken_server(*a, **k):
        raise Boom("no server")

    monkeypatch.setattr(oc, "OpenCodeServer", broken_server)
    fake = FakeOpenCode(tmp_path / "oc", Script([say("Done.")]))
    with pytest.raises(Boom):
        fake.driver().run(
            attempt_id=7, worktree=worktree, prompt="x", endpoint=ENDPOINT,
            proxy_base_url=PROXY, timeout=20.0, writer_rules="Rules.\n", sandbox=policy,
        )  # fmt: skip
    attempts = tmp_path / "oc" / "state" / "attempts"
    assert not list(attempts.glob("*-rules")) if attempts.exists() else True


def test_the_sandbox_lets_the_server_read_the_rules_but_never_write_them(tmp_path: Path):
    """The writer's tools run in the server's sandbox: the rules dir is in its reads
    only, while the state dir beside it stays writable."""
    from foreman_inator.runner import sandbox as sb

    wt, scratch = tmp_path / "wt", tmp_path / "scratch"
    wt.mkdir(), scratch.mkdir()
    state = tmp_path / "state" / "attempts" / "a7-abc123"
    rules = oc.rules_dir_for(state)
    rules.mkdir(parents=True)
    policy = sb.Policy.create(wt, scratch, mode="on", home=tmp_path / "home")
    server = OpenCodeServer(
        wt, config={}, attempt_dir=state, shared_dir=tmp_path / "shared", sandbox=policy,
        reads=(rules,),
    )  # fmt: skip
    import re

    profile = sb.render_profile(server.sandbox_policy())
    writes = [ln for ln in profile.splitlines() if ln.startswith("(allow file-write")]
    reads = [ln for ln in profile.splitlines() if ln.startswith("(allow file-read*")]
    writable = [
        Path(p) for ln in writes for p in re.findall(r'\((?:subpath|literal) "([^"]+)"\)', ln)
    ]
    r = rules.resolve()
    assert any(str(r) in ln for ln in reads)
    assert not any(r == w or w in r.parents for w in writable), "rules dir is writable"
    assert state.resolve() in writable


class _AbortCounter(_NoStoredSession):
    def __init__(self) -> None:
        self.aborts = 0

    def abort(self, timeout: float = 10.0) -> bool:
        self.aborts += 1
        return True


def _msg_ev(mid: str, role: str, completed: bool = False, finish=None, summary=False):
    return oc.MessageEvent("ses_1", mid, role, completed, finish=finish, summary=summary)


def test_a_final_answer_over_the_limit_ends_the_run_before_the_compaction():
    """Event order from the real 1.18.7 server (2026-12-09) when the call that gives the
    final answer ends over the compaction limit: the answer completes with ``stop``, then
    a new user message (the compaction marker) appears, then the summary, "Continue" and
    one more turn. The run ends at that user message and the session is aborted, so the
    writer's last words stay its answer."""
    api, run = _AbortCounter(), oc._Run(session_id="ses_1")
    before = [
        _msg_ev("u1", "user"),
        _msg_ev("a1", "assistant"),
        _msg_ev("a1", "assistant", True, "tool-calls"),
        _msg_ev("a2", "assistant"),
        _msg_ev("a2", "assistant", True, "stop"),
        _msg_ev("a2", "assistant", True, "stop"),  # repeated updates change nothing
    ]
    assert [oc.handle_event(e, run, api, lambda t: None) for e in before] == [False] * 6
    assert oc.handle_event(_msg_ev("u2", "user"), run, api, lambda t: None) is True
    assert run.answered_early and api.aborts == 1


def test_a_compaction_in_the_middle_of_the_work_does_not_end_the_run():
    """Over the limit after a tool call: the compaction marker follows ``tool-calls``, and
    the "Continue" message follows the summary; neither ends the run."""
    api, run = _AbortCounter(), oc._Run(session_id="ses_1")
    events = [
        _msg_ev("u1", "user"),
        _msg_ev("a1", "assistant", True, "tool-calls"),
        _msg_ev("u2", "user"),  # compaction marker
        _msg_ev("s1", "assistant", True, "stop", summary=True),
        _msg_ev("u3", "user"),  # "Continue if you have next steps"
        _msg_ev("a2", "assistant"),
    ]
    assert [oc.handle_event(e, run, api, lambda t: None) for e in events] == [False] * 6
    assert not run.answered_early and api.aborts == 0


def test_a_compaction_summary_is_not_counted_as_an_assistant_message():
    run = oc._Run(session_id="ses_1")
    for e in [
        _msg_ev("a1", "assistant", True, "tool-calls"),
        _msg_ev("s1", "assistant", True, "stop", summary=True),
        _msg_ev("a2", "assistant", True, "stop"),
    ]:
        oc.handle_event(e, run, _AbortCounter(), lambda t: None)
    result = OpenCodeDriver()._result(
        _NoStoredSession(), run, "ses_1", False, 60.0, time.monotonic()
    )
    assert result.assistant_messages == 2


def test_an_answer_whose_message_made_tool_calls_never_ends_the_run():
    """Belt and braces for the early end: a message that says ``stop`` but made tool
    calls is still working, whether those calls are running or have finished."""
    api, run = _AbortCounter(), oc._Run(session_id="ses_1")
    started = oc.ToolStartedEvent("call_9", "a1", "ses_1")
    for e in [_msg_ev("u1", "user"), _msg_ev("a1", "assistant"), started,
              _msg_ev("a1", "assistant", True, "stop")]:  # fmt: skip
        assert oc.handle_event(e, run, api, lambda t: None) is False
    assert oc.handle_event(_msg_ev("u2", "user"), run, api, lambda t: None) is False
    done = ToolEvent("call_9", "bash", {}, "ok", False, "ses_1", 1, 2, message_id="a1")
    assert oc.handle_event(done, run, api, lambda t: None) is False
    assert oc.handle_event(_msg_ev("u3", "user"), run, api, lambda t: None) is False
    # a finished tool event alone (no running state seen) marks its message too
    run2 = oc._Run(session_id="ses_1")
    for e in [_msg_ev("a2", "assistant"),
              ToolEvent("call_8", "read", {}, "x", False, "ses_1", 1, 2, message_id="a2"),
              _msg_ev("a2", "assistant", True, "stop")]:  # fmt: skip
        oc.handle_event(e, run2, api, lambda t: None)
    assert oc.handle_event(_msg_ev("u4", "user"), run2, api, lambda t: None) is False
    assert api.aborts == 0
