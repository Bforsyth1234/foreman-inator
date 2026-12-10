"""``ChatManager`` part: the proxy hooks (decision 2 local-slot fallback, per-turn
usage), the session event stream (scrubbing, ``_emit``, ``events``) and the reads
(``get``, ``sessions``, ``turns``, ``ladder``, ``cost``, ``status``)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

from foreman_inator.chat.data import (
    ChatError,
    ChatEvent,
    ChatSession,
    ChatTurn,
    Rung,
)
from foreman_inator.chat.helpers import (
    EventBuffer,
    tier_ladder,
)
from foreman_inator.chat.live import (
    _GH_TOKEN,
    _URL_CRED,
    _turn_view,
    _view,
)
from foreman_inator.config import ModelEndpoint
from foreman_inator.db.store import NotFoundError
from foreman_inator.spend import chat_cloud_fallback

log = logging.getLogger("foreman_inator.chat")  # the name it had as one module


class _HooksMixin:
    """Proxy hooks, events and reads of ``ChatManager``."""

    # ------------------------------------------------------------------ proxy hooks

    def _hook_proxy(self, proxy: Any) -> None:
        proxy.fallback = self._fallback
        self._prev_on_usage = getattr(proxy, "on_usage", None)
        proxy.on_usage = self._on_usage

    def _ensure_proxy(self) -> Any:
        with self._lock:
            if self.proxy is None:
                from foreman_inator.proxy.server import ModelProxy, shared_local_slots

                proxy = ModelProxy(
                    self.config,
                    store=self.store,
                    spend_hook=self.spend.hook,
                    local_slots=shared_local_slots(
                        int(getattr(self.config, "max_local_inference", 1))
                    ),
                    chat_local_wait_seconds=float(
                        getattr(self.config, "chat_local_wait_seconds", 5.0)
                    ),
                )
                self._hook_proxy(proxy)
                proxy.start()
                self.proxy = proxy
            return self.proxy

    def _fallback(self, ctx: Any) -> ModelEndpoint | None:
        """Decision 2: the proxy's hook when a chat call waited out the local slot. The
        first cloud rung at or above the turn's tier, only inside every cap and never for
        a local-only repo (7c, read again here on every ask); None keeps it waiting."""
        sid = getattr(ctx, "chat_session_id", None)
        live = self._live.get(sid) if sid is not None else None
        if live is None:
            return None
        turn = live.turn
        if turn is None or not self.store.repo_allows_cloud(live.repo):
            return None
        session = ChatSession(
            id=live.id,
            repo=live.repo,
            base_branch=live.base_branch,
            branch=live.branch,
            state="busy",
            tier=turn.tier,
            model=turn.model,
            started_at="",
        )
        return chat_cloud_fallback(
            self.spend, self.store, session, live.ladder,
            estimate_usd=self._fallback_estimate(live.ladder, turn.tier),
        )  # fmt: skip

    @staticmethod
    def _fallback_estimate(ladder: tuple[Rung, ...], tier: int) -> float:
        """The least the proxy's preflight will estimate for a call to the fallback rung
        (no input, the default output allowance; the real estimate adds the input), so
        a fallback the preflight is sure to refuse is not picked. 0 for a flat-fee plan
        model, which the caps do not count."""
        from foreman_inator.proxy import pricing
        from foreman_inator.proxy.server import DEFAULT_MAX_OUT

        rung = next((r for r in ladder if r.tier >= tier and r.endpoint.kind == "cloud"), None)
        if rung is None or not rung.endpoint.metered:
            return 0.0
        return pricing.cost_usd(rung.endpoint, 0, DEFAULT_MAX_OUT)

    def _on_usage(self, usage: Any) -> None:
        if self._prev_on_usage is not None:
            try:
                self._prev_on_usage(usage)
            except Exception as exc:  # the chained hook is not ours to fail
                log.warning("chat: chained on_usage failed: %s", type(exc).__name__)
        ctx = getattr(usage, "context", None)
        sid = getattr(ctx, "chat_session_id", None)
        live = self._live.get(sid) if sid is not None else None
        if live is None:
            return
        with live.lock:
            turn = live.turn
            if turn is None:
                return
            turn.tokens_in += int(usage.tokens_in or 0)
            turn.tokens_out += int(usage.tokens_out or 0)
            turn.cost_usd += max(0.0, float(usage.cost_usd or 0.0))
            turn.models[usage.model] = turn.models.get(usage.model, 0) + 1
            turn.answered_by = usage.model
            fallen = getattr(ctx, "fallback_from", None)
            if fallen and turn.fallback is None:
                turn.fallback = usage.model
                self._emit(
                    live.id,
                    "fallback",
                    {
                        "model": usage.model,
                        "from": fallen,
                        "message": f"local slot busy, used {usage.model}",
                    },
                )

    # ------------------------------------------------------------------ events

    def _buf(self, session_id: int) -> EventBuffer:
        with self._lock:
            buf = self._buffers.get(session_id)
            if buf is None:
                buf = self._buffers[session_id] = EventBuffer()
            return buf

    def scrub(self, text: str) -> str:
        """7d: key-shaped strings, GitHub tokens, URL credentials and the App token
        this manager handled, out of everything shown or recorded."""
        from foreman_inator.proxy.server import scrub_secrets

        text = scrub_secrets(str(text))
        for secret in list(self._secrets):
            if secret:
                text = text.replace(secret, "[redacted]")
        text = _GH_TOKEN.sub("[redacted]", text)
        return _URL_CRED.sub(r"\1[redacted]@", text)

    def _clean(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.scrub(value)
        if isinstance(value, dict):
            return {k: self._clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._clean(v) for v in value]
        return value

    def _emit(self, session_id: int, type_: str, data: dict[str, Any] | None = None) -> ChatEvent:
        return self._buf(session_id).add(type_, self._clean(dict(data or {})))

    def events(
        self, session_id: int, *, after: int = 0, timeout: float | None = None
    ) -> Iterator[ChatEvent]:
        """Events after ``after`` (``Last-Event-ID``), then live ones until the session's
        ``end`` event, or until ``timeout`` seconds pass with no new event (the SSE route
        then closes and the browser reconnects with its last id)."""
        buf = self._buf(session_id)

        def gen() -> Iterator[ChatEvent]:
            seq = after
            while True:
                got = buf.wait_after(seq, timeout)
                if not got:
                    return
                for ev in got:
                    seq = ev.seq
                    yield ev
                    if ev.type == "end":
                        return

        return gen()

    # ------------------------------------------------------------------ reads

    def get(self, session_id: int) -> ChatSession:
        try:
            return _view(self.store.get_chat_session(session_id))
        except NotFoundError as exc:
            raise ChatError(f"no chat session {session_id}") from exc

    def sessions(self) -> list[ChatSession]:
        """Every session, newest first."""
        return [_view(r) for r in self.store.list_chat_sessions()]

    def turns(self, session_id: int) -> list[ChatTurn]:
        return [_turn_view(t) for t in self.store.list_chat_turns(session_id)]

    def ladder(self, session_id: int) -> tuple[Rung, ...]:
        live = self._live.get(session_id)
        if live is not None:
            return live.ladder
        row = self.get(session_id)
        return tier_ladder(
            self.config.models, local_only=not self.store.repo_allows_cloud(row.repo)
        )

    def cost(self, session_id: int) -> dict[str, Any]:
        """Section 5's line, all read from the ledger: ``session $x · chat this month $y
        of $z · month $m of $M``."""
        month_start, month_end = self.spend.month_window()
        session = self.store.chat_spend(session_id)
        chat_month = self.store.chat_spend_total(month_start, month_end)
        month = self.store.spend_total("live", since=month_start, until=month_end)
        chat_cap = float(self.spend.chat_monthly_usd)
        month_cap = float(self.spend.caps.monthly_usd)
        return {
            "session_usd": round(session, 6),
            "chat_month_usd": round(chat_month, 6),
            "chat_cap_usd": chat_cap,
            "chat_left_usd": round(max(0.0, chat_cap - chat_month), 6),
            "month_usd": round(month, 6),
            "month_cap_usd": month_cap,
            "text": (
                f"session ${session:.2f} · chat this month ${chat_month:.2f} of "
                f"${chat_cap:.2f} · month ${month:.2f} of ${month_cap:.2f}"
            ),
        }

    def status(self, session_id: int) -> dict[str, Any]:
        row = self.get(session_id)
        live = self._live.get(session_id)
        rung = live.rung if live else None
        return {
            "id": row.id,
            "repo": row.repo,
            "state": live.state if live else row.state,
            "tier": rung.tier if rung else row.tier,
            "model": rung.endpoint.name if rung else row.model,
            "kind": rung.endpoint.kind if rung else None,
            "branch": row.branch,
            "base_branch": row.base_branch,
            "local_only": not self.store.repo_allows_cloud(row.repo),
            "network": self.store.repo_allows_chat_network(row.repo),
            "locks": list(self.locks.chat_held(session_id)),
            "approval_pending": self.spend.chat_approval_pending(session_id),
            "cost": self.cost(session_id)["text"],
        }
