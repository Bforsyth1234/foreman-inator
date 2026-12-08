"""The relay chain joined up (todo #33): what the live check looks for, without a network.

``tests/test_relay.py`` drives ``RelayClient`` with a scripted stream and
``tests/test_wave17_wiring.py`` drives the worker loop with ``start_relay`` replaced. Here
one GitHub delivery travels the whole way on real threads: a relay that speaks smee.io's
wire format, ``RelayClient``, the worker's ``nudge``, then ``serve_forever`` polls at once
and logs the line the live check reads (``relay nudge for <repo>: polling now``). Only the
socket and the Keychain read are left out: the transport is ``httpx.MockTransport`` over
the relay's stream.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from queue import SimpleQueue
from urllib.parse import urlparse

import httpx
import pytest

from fakes.worker_env import REPO, Env
from foreman_inator.github import relay

SECRET = "test-secret-" + "y" * 8  # generated at test time, not a real key
CHANNEL = "https://smee.io/" + "c" * 12


def wait_until(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class FakeRelay:
    """smee.io's server side. ``GET /<channel>`` (SSE) gets ``event: ready`` and then each
    ``POST /<channel>`` as a message: the request's headers lowercased, the parsed body
    under ``body``. The bytes GitHub signed are not forwarded."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._streams: list[SimpleQueue[bytes | None]] = []

    def transport(self) -> httpx.BaseTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            subscribes = request.method == "GET" and request.headers.get("accept") == (
                "text/event-stream"
            )
            if not subscribes or request.url.path != urlparse(CHANNEL).path:
                return httpx.Response(404)  # another channel, or not a stream: nothing
            stream: SimpleQueue[bytes | None] = SimpleQueue()
            with self._lock:
                self._streams.append(stream)
            stream.put(b"event: ready\ndata: {}\n\n")
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=self._frames(stream)
            )

        return httpx.MockTransport(handler)

    def _frames(self, stream: SimpleQueue[bytes | None]):
        while True:
            frame = stream.get()
            if frame is None:
                return
            yield frame

    def deliver(self, headers: dict[str, str], raw: bytes) -> None:
        """GitHub's POST: ``raw`` is what ``X-Hub-Signature-256`` covers."""
        data = {k.lower(): v for k, v in headers.items()}
        data["body"] = json.loads(raw)
        data["query"] = {}
        data["timestamp"] = 1
        with self._lock:
            streams = list(self._streams)
        for stream in streams:
            stream.put(f"data: {json.dumps(data)}\n\n".encode())

    def close(self) -> None:
        """Every stream ends (the relay went away)."""
        with self._lock:
            streams, self._streams = self._streams, []
        for stream in streams:
            stream.put(None)


def github_delivery(
    event: str, repo: str, delivery: str, *, secret: str | None = SECRET
) -> tuple[dict[str, str], bytes]:
    """The headers and the compact JSON body of one GitHub webhook POST."""
    payload = {"action": "labeled", "repository": {"full_name": repo}, "issue": {"number": 7}}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    headers = {
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery,
        "Content-Type": "application/json",
    }
    if secret is not None:
        headers["X-Hub-Signature-256"] = relay.sign(secret, raw)
    return headers, raw


class Running:
    """A worker whose ``serve_forever`` runs on a thread, its relay on the fake relay, its
    timer an hour away: only a nudge can cause a second poll."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.relay = FakeRelay()
        self.env = Env(
            tmp_path,
            relay_url=CHANNEL,
            relay_min_poll_gap_seconds=0,
            poll_interval_seconds=3600,
        )
        self.polls: list[float] = []
        self._poll_lock = threading.Lock()
        self._handled = threading.Semaphore(0)  # one per message the client is done with
        self.clients: list[relay.RelayClient] = []
        self.started: list[tuple[str, str, tuple[str, ...]]] = []

        def start(url, ref, nudge, *, repos=()):
            self.started.append((url, ref, tuple(repos)))
            client = relay.RelayClient(
                url, lambda: SECRET, nudge, repos=repos, transport=self.relay.transport()
            )
            inner = client._handle
            handled = self._handled

            def counting(msg: relay.SSEMessage, secret: str) -> None:
                inner(msg, secret)
                handled.release()

            client._handle = counting
            client.start()
            self.clients.append(client)
            return client

        monkeypatch.setattr(relay, "start_relay", start)
        worker = self.env.worker
        monkeypatch.setattr(worker, "poll_and_handle", self._polled)
        monkeypatch.setattr(worker, "dispatch", lambda inline: None)
        self.worker = worker
        self.thread = threading.Thread(target=worker.serve_forever, daemon=True)
        self.thread.start()

    def _polled(self) -> None:
        with self._poll_lock:
            self.polls.append(time.monotonic())

    @property
    def poll_count(self) -> int:
        with self._poll_lock:
            return len(self.polls)

    def connected(self) -> relay.RelayClient:
        """The client, once the relay has its stream open (a delivery before that is lost,
        as on a real relay)."""
        assert wait_until(lambda: len(self.clients) == 1 and self.clients[0].connections == 1)
        return self.clients[0]

    def settled(self) -> None:
        """Wait until the relay thread is done with the last delivery, then a moment for
        the worker loop to poll if it was going to."""
        assert self._handled.acquire(timeout=5)
        time.sleep(0.3)

    def stop(self) -> None:
        self.worker.request_stop("test")
        self.relay.close()
        self.thread.join(10)
        self.env.close()
        assert not self.thread.is_alive()


def test_a_signed_delivery_polls_the_repo_now_and_logs_the_live_check_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    r = Running(tmp_path, monkeypatch)
    try:
        assert wait_until(lambda: r.poll_count == 1)  # the poll every worker starts with
        client = r.connected()
        assert r.started == [(CHANNEL, "keychain:foreman-inator/relay-webhook-secret", (REPO,))]
        time.sleep(1.0)
        assert r.poll_count == 1  # the timer is an hour away

        headers, raw = github_delivery("issues", REPO, "d-1")  # a user labeled an issue
        sent = time.monotonic()
        r.relay.deliver(headers, raw)
        assert wait_until(lambda: r.poll_count == 2)  # within seconds, not at the next poll
        assert r.polls[1] - sent < 5.0
        assert "relay: issues event for acme/widgets; polling it now" in caplog.text
        assert "relay nudge for acme/widgets: polling now" in caplog.text

        r.relay.deliver(headers, raw)  # GitHub sends the same delivery again
        r.settled()
        assert r.poll_count == 2 and client.duplicates == 1
    finally:
        r.stop()


def test_forged_and_foreign_deliveries_never_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = Running(tmp_path, monkeypatch)
    try:
        assert wait_until(lambda: r.poll_count == 1)
        client = r.connected()
        unsigned = github_delivery("issues", REPO, "f-1", secret=None)
        other_key = github_delivery("issues", REPO, "f-2", secret="not-" + SECRET)
        foreign = github_delivery("issues", "someone/else", "f-3")
        for headers, body in [unsigned, other_key, foreign]:
            r.relay.deliver(headers, body)
            r.settled()
            assert r.poll_count == 1  # handled, and no poll came of it
        assert (client.rejected, client.nudges) == (2, 0)

        r.relay.deliver(*github_delivery("issue_comment", REPO, "d-9"))
        assert wait_until(lambda: r.poll_count == 2)  # a real one still does
    finally:
        r.stop()
