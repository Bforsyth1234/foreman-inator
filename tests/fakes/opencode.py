"""A scripted stand-in for `opencode serve` (OpenCode 2.5's `/api` HTTP API and v2 events).

Shapes copied from a real 2.5.0 server (its `GET /openapi.json` and the requests, events
and stored messages it produced with a fake model, 2026-12-10); see
`runner.opencode.EventParser` and `OpenCodeSession` for the list.

Stdlib only, so it also runs as a separate process. Three ways to use it:

1. HTTP level, in-process (adapter tests):

       server = FakeOpenCodeServer(Script([edit("a.py", "x = 1\\n")]), directory=tmp_path)
       url = server.start(); ...; server.stop()

2. As a fake `opencode` binary for the real driver (process, env, config, SSE, kill):

       fake = FakeOpenCode(tmp_path / "oc", Script([edit("a.py", "x = 1\\n"), say("done")]))
       driver = fake.driver(timeout=5)          # an OpenCodeDriver using fake.bin
       result = driver.run(attempt_id=1, worktree=wt, prompt=..., endpoint=..., proxy_base_url=...)
       fake.launches()   # argv, cwd, env and the opencode.json each server was started with
       fake.calls()      # every HTTP request the driver made (method, path, body)

3. As a drop-in driver in worker tests (#14): construct `fake.driver()` and hand it to the
   worker wherever it takes a `Driver`; the session edits real files in the worktree, so the
   worker's diff, verify and PR steps see real changes.

A script is a list of steps run in order after the prompt arrives, then the session
finishes (`session.step.ended` with `tokens_in`/`tokens_out`, then
`session.execution.succeeded`):

    say(text)                         assistant text part
    edit(path, content)               writes the file (tool "write" if new, else "edit")
    read(path)                        tool "read" with the file's content
    bash(command)                     runs it in the directory, tool "shell" with its output
    tool(name, input, output, error)  any tool part; error=... makes it a failed call
    ask_permission(permission, patterns)   emits permission.asked, waits for a reply
    ask_question()                    a no-op: 2.5 asks through forms and the driver denies
                                      the question tool
    sleep(seconds)
    hang()                            blocks until the session is aborted (forever if
                                      Script(ignore_abort=True))
    fail(message)                     session.execution.failed (provider.error)
    compact(summary="...", fail=False) a compaction: session.compaction.started, then
                                      .ended (or .failed and the run fails)
    crash(code)                       the process exits at once (out-of-process only)
    spawn_child()                     starts `sleep 600` in the server's process group

Setup failures (#53), as `Script` fields rather than steps (they happen before a prompt):
`session_status=500` makes `POST /api/session` fail with that status, `prompt_status=500`
makes `POST /api/session/<id>/prompt` fail, `startup_exit=4` makes the fake binary exit
before it listens; `fail_launches=N` limits any of them to the first N server launches
(0: every launch), so a test can fail once and then succeed.

2.5 publishes no text event for the user's message (only `session.inbox.delivered`); a
`Script` with `part_before_role=True` sends the model's first text before its
`session.step.started`, for a consumer that holds a part until its message's role is known.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import secrets
import socketserver
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

VERSION = "2.5.0"
#: What a real 2.5.0 server offered under the driver's permissions (2026-12-10).
OFFERED = ("edit", "glob", "grep", "opencode_worktree_remove", "read", "shell", "subagent", "write")

# --------------------------------------------------------------------------- script


def say(text: str) -> dict[str, Any]:
    return {"op": "say", "text": text}


def edit(path: str, content: str) -> dict[str, Any]:
    return {"op": "edit", "path": path, "content": content}


def read(path: str) -> dict[str, Any]:
    return {"op": "read", "path": path}


def bash(command: str) -> dict[str, Any]:
    return {"op": "bash", "command": command}


def tool(
    name: str,
    input: dict[str, Any] | None = None,
    output: str = "",
    error: str | None = None,
    *,
    effect: str | None = None,
) -> dict[str, Any]:
    """A tool call. ``effect``: a shell command run in the directory BEFORE the call's
    events go out, as when a real tool finishes before the worker's abort lands."""
    return {"op": "tool", "name": name, "input": input or {}, "output": output, "error": error,
            "effect": effect}  # fmt: skip


def ask_permission(permission: str = "bash", patterns: list[str] | None = None) -> dict[str, Any]:
    return {"op": "ask_permission", "permission": permission, "patterns": patterns or ["*"]}


def ask_question() -> dict[str, Any]:
    return {"op": "ask_question"}


def sleep(seconds: float) -> dict[str, Any]:
    return {"op": "sleep", "seconds": seconds}


def hang() -> dict[str, Any]:
    return {"op": "hang"}


def fail(message: str = "model error", kind: str = "provider.error") -> dict[str, Any]:
    return {"op": "fail", "message": message, "kind": kind}


def crash(code: int = 3) -> dict[str, Any]:
    return {"op": "crash", "code": code}


def spawn_child() -> dict[str, Any]:
    return {"op": "spawn_child"}


def drop_stream() -> dict[str, Any]:
    """Close every open event stream once (the client reconnects); events sent while it
    is away are lost, as on a real dropped connection."""
    return {"op": "drop_stream"}


def compact(summary: str = "## Objective\n- (fake)", *, fail: bool = False) -> dict[str, Any]:
    return {"op": "compact", "summary": summary, "fail": fail}


@dataclass
class Script:
    steps: list[dict[str, Any]] = field(default_factory=list)
    tokens_in: int = 120
    tokens_out: int = 40
    cost: float = 0.0
    ignore_abort: bool = False
    session_status: int = 0  # #53: POST /session answers this status (0: works)
    prompt_status: int = 0  # #53: POST /session/<id>/prompt_async answers this status
    startup_exit: int | None = None  # #53: the binary exits with this code before listening
    fail_launches: int = 0  # #53: the failures above only on the first N launches (0: all)
    part_before_role: bool = False
    #: The tool names the fake reports in a session's raw context (what a real 2.5.0
    #: server offers under the driver's config, plus ``opencode_worktree_remove``).
    offered_tools: list[str] = field(default_factory=lambda: list(OFFERED))
    version: str = VERSION  # what ``GET /api/info`` reports
    text_deltas: bool = True  # stream half the text as a delta before text.ended
    #: ``GET /api/session/active`` leaves running sessions out of its first N answers (a
    #: momentary gap), or answers ``active_status`` (an error) to every read when set.
    active_misses: int = 0
    active_status: int = 0

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text: str) -> Script:
        return cls(**json.loads(text))


def _id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(10)}"


def _now_ms() -> int:
    return int(time.time() * 1000)


# --------------------------------------------------------------------------- server state


class _Session:
    def __init__(self, sid: str, directory: str, model: dict[str, Any] | None):
        self.id = sid
        self.info = {
            "id": sid,
            "projectID": "global",
            "agent": "build",
            "model": model,
            "cost": 0,
            "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "time": {"created": _now_ms(), "updated": _now_ms()},
            "location": {"directory": directory},
        }
        self.messages: list[dict[str, Any]] = []
        self.abort = threading.Event()
        self.busy = False


class _LoopbackHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer without the reverse-DNS lookup.

    ``HTTPServer.server_bind`` calls ``socket.getfqdn(host)``, which can block for many
    seconds on macOS (seen on GitHub's macOS runners). A loopback server has no use for it.
    """

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port


class FakeOpenCodeServer:
    """The HTTP server. `calls` lists every request as {method, path, query, body}."""

    def __init__(
        self,
        script: Script,
        *,
        directory: str | Path,
        password: str | None = None,
        username: str = "opencode",
        record_dir: str | Path | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
    ):
        self.script = script
        self.directory = str(Path(directory).resolve())
        self.password = password
        self.username = username
        self.record_dir = Path(record_dir) if record_dir else None
        self.host, self.port = host, port
        self.calls: list[dict[str, Any]] = []
        self.sessions: dict[str, _Session] = {}
        self.permission_replies: dict[str, dict[str, Any]] = {}
        self.question_replies: dict[str, str] = {}
        self._waiters: dict[str, threading.Event] = {}
        self._subs: list[queue.Queue[dict[str, Any] | None]] = []
        self._lock = threading.Lock()
        self.active_misses_left = script.active_misses
        self._stopping = threading.Event()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url: str | None = None
        self.launch_index = 1  # which server launch this is (the shim counts them)

    def failing(self) -> bool:
        """#53: do the scripted setup failures apply to this launch?"""
        n = self.script.fail_launches
        return n <= 0 or self.launch_index <= n

    @property
    def aborted(self) -> bool:
        return any(c["path"].endswith("/interrupt") for c in self.calls)

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> str:
        handler = _make_handler(self)
        self._httpd = _LoopbackHTTPServer((self.host, self.port), handler)
        self._httpd.daemon_threads = True
        host, port = self._httpd.server_address[:2]
        self.url = f"http://{host}:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        self._stopping.set()
        with self._lock:
            for q in self._subs:
                q.put(None)
        for s in self.sessions.values():
            if not self.script.ignore_abort:
                s.abort.set()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()

    # ------------------------------------------------------------------ events

    def emit(self, type_: str, data: dict[str, Any]) -> None:
        ev = {"id": _id("evt"), "created": _now_ms(), "type": type_, "data": data}
        with self._lock:
            for q in self._subs:
                q.put(ev)

    def subscribe(self) -> queue.Queue[dict[str, Any] | None]:
        q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        with self._lock:
            self._subs.append(q)
        q.put({"id": _id("evt"), "type": "server.connected", "data": {"stream": _id("st")}})
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def _record(self, entry: dict[str, Any]) -> None:
        self.calls.append(entry)
        if self.record_dir is not None:
            with (self.record_dir / f"calls-{os.getpid()}.jsonl").open("a") as fh:
                fh.write(json.dumps(entry) + "\n")

    # ------------------------------------------------------------------ handlers

    def create_session(self, body: dict[str, Any]) -> dict[str, Any]:
        s = _Session(_id("ses"), self.directory, body.get("model"))
        self.sessions[s.id] = s
        self.emit("session.created", {"sessionID": s.id, "model": body.get("model")})
        return s.info

    def set_model(self, sid: str, body: dict[str, Any]) -> None:
        s = self.sessions[sid]
        s.info["model"] = body.get("model")
        s.messages.append({"id": _id("msg"), "type": "model-switched", "model": body.get("model")})

    def prompt(self, sid: str, body: dict[str, Any]) -> dict[str, Any]:
        s = self.sessions[sid]
        inbox = _id("msg")
        threading.Thread(
            target=self._run, args=(s, body.get("text", ""), inbox), daemon=True
        ).start()
        payload = {"text": body.get("text", "")}
        return {"id": inbox, "sessionID": sid, "type": "user", "delivery": "steer",
                "payload": payload, "time": {"created": _now_ms()}}  # fmt: skip

    def abort(self, sid: str) -> bool:
        s = self.sessions.get(sid)
        if s is None:
            return False
        if not self.script.ignore_abort:
            s.abort.set()
        return True

    def reply_permission(self, rid: str, body: dict[str, Any]) -> bool:
        self.permission_replies[rid] = body
        ev = self._waiters.get(rid)
        if ev:
            ev.set()
        return True

    # ------------------------------------------------------------------ the scripted run

    def _tool(
        self,
        s: _Session,
        msg: dict[str, Any],
        name: str,
        input: dict[str, Any],
        output: str,
        error: str | None = None,
    ) -> None:
        call = _id("call")
        base = {"sessionID": s.id, "assistantMessageID": msg["id"], "id": call}
        self.emit("session.tool.input.started", {**base, "name": name})
        self.emit("session.tool.input.ended", {**base, "text": json.dumps(input)})
        self.emit("session.tool.called", {**base, "input": input, "executed": False})
        part: dict[str, Any] = {"type": "tool", "id": call, "name": name}
        if error is None:
            content = [{"type": "text", "text": output}]
            self.emit("session.tool.success", {**base, "content": content, "metadata": {}})
            part["state"] = {"status": "completed", "input": input, "content": content}
        else:
            err = {"type": "tool.execution", "message": error}
            self.emit("session.tool.failed", {**base, "error": err})
            part["state"] = {"status": "error", "input": input, "error": err}
        msg["content"].append(part)

    def _wait(self, s: _Session, rid: str, seconds: float = 30.0) -> None:
        ev = threading.Event()
        self._waiters[rid] = ev
        end = time.monotonic() + seconds
        while time.monotonic() < end and not ev.is_set() and not s.abort.is_set():
            ev.wait(0.05)

    def _run(self, s: _Session, prompt_text: str, inbox: str) -> None:
        s.busy = True
        s.abort.clear()
        s.messages.append({"id": inbox, "type": "user", "text": prompt_text,
                           "time": {"created": _now_ms()}})  # fmt: skip
        self.emit("session.inbox.delivered", {"sessionID": s.id, "inboxID": inbox})
        self.emit("session.execution.started", {"sessionID": s.id})
        asst = {"id": _id("msg"), "type": "assistant", "agent": "build", "model": s.info["model"],
                "content": [], "time": {"created": _now_ms()}}  # fmt: skip
        s.messages.append(asst)
        steps = list(self.script.steps)
        if self.script.part_before_role and steps and steps[0]["op"] == "say":
            self._say(s, asst, steps.pop(0)["text"])
            self.emit("session.step.started", {"sessionID": s.id, "assistantMessageID": asst["id"]})
        else:
            self.emit("session.step.started", {"sessionID": s.id, "assistantMessageID": asst["id"]})
        error: dict[str, Any] | None = None
        try:
            for step in steps:
                if s.abort.is_set():
                    break
                error = self._step(s, asst, step)
                if error is not None:
                    break
        except Exception as exc:  # a broken script shows up as a failed run
            error = {"type": "unknown", "message": f"fake: {exc!r}"}
        tokens = {"input": self.script.tokens_in, "output": self.script.tokens_out,
                  "reasoning": 0, "cache": {"read": 0, "write": 0}}  # fmt: skip
        base = {"sessionID": s.id, "assistantMessageID": asst["id"]}
        if s.abort.is_set() and error is None:
            asst.update(finish="error", error={"type": "aborted", "message": "Step interrupted"})
            self.emit("session.step.failed", {**base, "error": asst["error"]})
            s.busy = False
            self.emit("session.execution.interrupted", {"sessionID": s.id, "reason": "user"})
            return
        asst.update(finish="stop" if error is None else "error", tokens=tokens,
                    cost=self.script.cost)  # fmt: skip
        self.emit("session.step.ended", {**base, "finish": asst["finish"], "rawFinish": "stop",
                                         "tokens": tokens, "cost": self.script.cost})  # fmt: skip
        s.busy = False
        if error is not None:
            self.emit("session.execution.failed", {"sessionID": s.id, "error": error})
        else:
            self.emit("session.execution.succeeded", {"sessionID": s.id})

    def _say(self, s: _Session, asst: dict[str, Any], text: str) -> None:
        n = sum(1 for c in asst["content"] if c["type"] == "text")
        base = {"sessionID": s.id, "assistantMessageID": asst["id"], "ordinal": n}
        self.emit("session.text.started", base)
        if self.script.text_deltas and len(text) > 1:  # the real server streams deltas
            self.emit("session.text.delta", {**base, "delta": text[: len(text) // 2]})
        self.emit("session.text.ended", {**base, "text": text})
        asst["content"].append({"type": "text", "text": text})

    def _path(self, rel: str) -> Path:
        return Path(self.directory) / rel

    def _step(self, s: _Session, asst: dict[str, Any], step: dict[str, Any]) -> dict | None:
        op = step["op"]
        if op == "say":
            self._say(s, asst, step["text"])
        elif op == "edit":
            p = self._path(step["path"])
            existed = p.exists()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(step["content"], encoding="utf-8")
            if existed:
                inp = {"path": step["path"], "oldString": "", "newString": step["content"]}
                self._tool(s, asst, "edit", inp, f"Edited {step['path']}.")
            else:
                inp = {"path": step["path"], "content": step["content"]}
                self._tool(s, asst, "write", inp, f"Created file successfully: {step['path']}")
        elif op == "read":
            p = self._path(step["path"])
            if p.exists():
                self._tool(s, asst, "read", {"path": step["path"]}, p.read_text(encoding="utf-8"))
            else:
                self._tool(s, asst, "read", {"path": step["path"]}, "", error=f"not found: {p}")
        elif op == "bash":
            proc = subprocess.run(
                step["command"],
                shell=True,
                cwd=self.directory,
                capture_output=True,
                text=True,
                timeout=60,
            )
            out = proc.stdout + proc.stderr
            inp = {"command": step["command"]}
            self._tool(s, asst, "shell", inp, out, error=None if proc.returncode == 0 else out)
        elif op == "tool":
            if step.get("effect"):
                subprocess.run(step["effect"], shell=True, cwd=self.directory, timeout=60)
            self._tool(s, asst, step["name"], step["input"], step["output"], step.get("error"))
        elif op == "ask_permission":
            rid = _id("per")
            self.emit(
                "permission.asked",
                {
                    "id": rid,
                    "sessionID": s.id,
                    "action": step["permission"],
                    "resources": step["patterns"],
                    "save": step["patterns"],
                    "source": {"type": "tool", "messageID": asst["id"], "id": _id("call")},
                },
            )
            self._wait(s, rid)
        elif op == "ask_question":
            pass  # 2.5: forms; the question tool is denied, so nothing comes
        elif op == "drop_stream":
            with self._lock:
                subs, self._subs = self._subs, []
            for q in subs:
                q.put(None)
        elif op == "compact":
            self.emit("session.compaction.started", {"sessionID": s.id, "reason": "auto"})
            tokens = {"input": 1000, "output": 50, "reasoning": 0, "cache": {"read": 0, "write": 0}}
            if step.get("fail"):
                err = {
                    "type": "compaction.failed",
                    "message": "Compaction summary did not match the required template",
                }
                self.emit(
                    "session.compaction.failed",
                    {
                        "sessionID": s.id,
                        "reason": "auto",
                        "error": err,
                        "cost": 0,
                        "tokens": tokens,
                    },
                )
                return err
            s.messages.append(
                {
                    "id": _id("msg"),
                    "type": "compaction",
                    "status": "completed",
                    "reason": "auto",
                    "summary": step["summary"],
                }
            )
            self.emit("session.compaction.ended", {"sessionID": s.id, "reason": "auto",
                                                   "text": step["summary"], "tokens": tokens,
                                                   "cost": 0})  # fmt: skip
        elif op == "sleep":
            s.abort.wait(step["seconds"])
        elif op == "hang":
            while not s.abort.is_set() and not self._stopping.is_set():
                s.abort.wait(0.1)
            if self.script.ignore_abort:  # stopping, or never: stay silent
                while True:
                    time.sleep(3600)
        elif op == "fail":
            return {"type": step.get("kind", "provider.error"), "message": step["message"]}
        elif op == "crash":
            os._exit(int(step.get("code", 3)))
        elif op == "spawn_child":
            child = subprocess.Popen(["sleep", "600"])
            if self.record_dir is not None:
                (self.record_dir / f"child-{child.pid}.pid").write_text(str(child.pid))
        else:
            raise ValueError(f"unknown fake step {op!r}")
        return None


# --------------------------------------------------------------------------- HTTP


def _make_handler(srv: FakeOpenCodeServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *args: Any) -> None:  # quiet
            pass

        def _authorized(self) -> bool:
            if not srv.password:
                return True
            want = base64.b64encode(f"{srv.username}:{srv.password}".encode()).decode()
            return self.headers.get("Authorization") == f"Basic {want}"

        def _json(self, code: int, obj: Any) -> None:
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _empty(self, code: int = 204) -> None:
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _dispatch(self, method: str) -> None:
            url = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw) if raw else {}
            srv._record(
                {"method": method, "path": url.path, "query": parse_qs(url.query), "body": body}
            )
            if not self._authorized():
                return self._json(401, {"name": "UnauthorizedError"})
            parts = [p for p in url.path.split("/") if p]
            self._query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            try:
                return self._route(method, parts, body)
            except KeyError:
                return self._json(404, {"name": "NotFoundError"})

        def _route(self, method: str, parts: list[str], body: dict[str, Any]) -> None:
            if parts[:1] != ["api"]:
                return self._json(404, {"_tag": "NotFound"})
            parts = parts[1:]
            if method == "GET" and parts == ["info"]:
                return self._json(200, {"version": srv.script.version, "pid": os.getpid()})
            if method == "GET" and parts == ["event"]:
                return self._sse()
            if method == "POST" and parts == ["session"]:
                if srv.script.session_status and srv.failing():
                    return self._json(srv.script.session_status, {"_tag": "UnknownError"})
                return self._json(200, {"data": srv.create_session(body)})
            if method == "GET" and parts == ["session", "active"]:
                if srv.script.active_status:
                    return self._json(srv.script.active_status, {"_tag": "UnknownError"})
                running = {k: {"type": "running"} for k, v in srv.sessions.items() if v.busy}
                with srv._lock:
                    if srv.active_misses_left > 0:
                        srv.active_misses_left -= 1
                        running = {}
                return self._json(200, {"data": running})
            if parts[:2] == ["experimental", "session"] and parts[3:] == ["context", "raw"]:
                defs = [
                    {"name": n, "description": "", "inputSchema": {}}
                    for n in srv.script.offered_tools
                ]
                tools = {"slot": "tools", "wire": "tools.definitions[]", "text": json.dumps(defs)}
                return self._json(200, {"data": {"sessionID": parts[2], "parts": [tools]}})
            if parts[:1] == ["session"] and len(parts) >= 2:
                sid = parts[1]
                if sid not in srv.sessions:
                    return self._json(404, {"_tag": "SessionNotFoundError", "sessionID": sid})
                rest = parts[2:]
                if method == "POST" and rest == ["prompt"]:
                    if srv.script.prompt_status and srv.failing():
                        return self._json(srv.script.prompt_status, {"_tag": "UnknownError"})
                    return self._json(200, {"data": srv.prompt(sid, body)})
                if method == "POST" and rest == ["model"]:
                    srv.set_model(sid, body)
                    return self._empty(204)
                if method == "POST" and rest == ["interrupt"]:
                    return self._json(200, {"interrupted": srv.abort(sid)})
                if method == "POST" and len(rest) == 3 and rest[0] == "permission":
                    srv.reply_permission(rest[1], body)
                    return self._empty(204)
                if method == "GET" and rest == ["message"]:
                    return self._messages(srv.sessions[sid].messages)
                if method == "GET" and rest == []:
                    return self._json(200, {"data": srv.sessions[sid].info})
            return self._json(404, {"_tag": "NotFound"})

        def _messages(self, messages: list[dict[str, Any]]) -> None:
            """2.5.0's paging: ``limit`` at most 200 (400 otherwise), ``order`` asc|desc
            for the first page, then ``cursor`` (here: the next index and order)."""
            q = self._query
            limit = int(q.get("limit") or 50)
            if limit > 200:
                msg = 'Expected a value less than or equal to 200\n  at ["limit"]'
                return self._json(400, {"_tag": "InvalidRequestError", "message": msg})
            if "cursor" in q:
                order, start = q["cursor"].split(":")
                start_i = int(start)
            else:
                order, start_i = q.get("order") or "asc", 0
            ordered = list(reversed(messages)) if order == "desc" else list(messages)
            page = ordered[start_i : start_i + limit]
            nxt = f"{order}:{start_i + limit}"
            return self._json(200, {"data": page, "cursor": {"previous": None, "next": nxt}})

        def _sse(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            q = srv.subscribe()
            try:
                while not srv._stopping.is_set():
                    try:
                        ev = q.get(timeout=0.25)
                    except queue.Empty:
                        continue
                    if ev is None:
                        break
                    self.wfile.write(f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                srv.unsubscribe(q)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

    return Handler


# --------------------------------------------------------------------------- fake binary


class FakeOpenCode:
    """Installs a fake `opencode` executable under `root` that serves `script`.

    `bin` is its path; `driver(**kw)` returns an `OpenCodeDriver` that uses it (state kept
    under `root/state`). `launches()` returns what each started server saw: argv, cwd, pid,
    pgid, the parsed OPENCODE_CONFIG file, the XDG/OPENCODE env vars and the names of all
    env vars it inherited. `calls()` returns every HTTP request across launches.
    """

    def __init__(self, root: str | Path, script: Script | None = None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.record_dir = self.root / "record"
        self.record_dir.mkdir(exist_ok=True)
        self.script_path = self.root / "script.json"
        self.set_script(script or Script([say("done")]))
        self.bin = str(self.root / "opencode")
        shim = (
            "#!/bin/sh\n"
            f'exec "{sys.executable}" "{Path(__file__).resolve()}" '
            f'--fake-script "{self.script_path}" --fake-record "{self.record_dir}" "$@"\n'
        )
        Path(self.bin).write_text(shim)
        os.chmod(self.bin, 0o755)

    def set_script(self, script: Script) -> None:
        self.script_path.write_text(script.to_json())

    def driver(self, **kw: Any) -> Any:
        from foreman_inator.runner.opencode import OpenCodeDriver

        kw.setdefault("state_root", self.root / "state")
        kw.setdefault("startup_timeout", 20.0)
        return OpenCodeDriver(opencode_bin=self.bin, **kw)

    def launches(self) -> list[dict[str, Any]]:
        return [json.loads(p.read_text()) for p in sorted(self.record_dir.glob("launch-*.json"))]

    def calls(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self.record_dir.glob("calls-*.jsonl")):
            out += [json.loads(line) for line in p.read_text().splitlines() if line]
        return out

    def children(self) -> list[int]:
        return [int(p.read_text()) for p in self.record_dir.glob("child-*.pid")]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="opencode (fake)")
    ap.add_argument("--fake-script", required=True)
    ap.add_argument("--fake-record", required=True)
    ap.add_argument("command")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--hostname", default="127.0.0.1")
    ap.add_argument("--print-logs", action="store_true")
    ap.add_argument("--log-level")
    args = ap.parse_args(argv)
    if args.command != "serve":
        print(f"fake opencode: only 'serve' is supported, got {args.command!r}", file=sys.stderr)
        return 2
    record = Path(args.fake_record)
    cfg_path = os.environ.get("OPENCODE_CONFIG")
    launch = {
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "pid": os.getpid(),
        "pgid": os.getpgid(0),
        "config_path": cfg_path,
        "config": json.loads(Path(cfg_path).read_text()) if cfg_path else None,
        "env": {k: v for k, v in os.environ.items() if k.startswith(("XDG_", "OPENCODE_"))},
        "env_names": sorted(os.environ),
    }
    (record / f"launch-{os.getpid()}.json").write_text(json.dumps(launch))
    script = Script.from_json(Path(args.fake_script).read_text())
    launch_index = len(list(record.glob("launch-*.json")))
    failing = script.fail_launches <= 0 or launch_index <= script.fail_launches
    if script.startup_exit is not None and failing:
        print("fake opencode: failing to start (scripted)", file=sys.stderr, flush=True)
        return script.startup_exit
    server = FakeOpenCodeServer(
        script,
        directory=os.getcwd(),
        password=os.environ.get("OPENCODE_SERVER_PASSWORD"),
        username="opencode",
        record_dir=record,
        host=args.hostname,
        port=args.port,
    )
    server.launch_index = launch_index
    url = server.start()
    print(f"server listening on {url}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
