"""``ChatManager`` part: in-chat commands (``/tier``, ``/model``, ``/abort``, ``/cost``,
``/status``, ``/verify``, ``/approve``, ``/pr``, ``/discard``, ``/help``)."""

from __future__ import annotations

import logging

from foreman_inator.chat.data import (
    FINAL_STATES,
    ChatError,
    ChatTurn,
    Command,
    Rung,
)
from foreman_inator.chat.helpers import move_tier
from foreman_inator.chat.live import (
    HELP,
    VerifyOutcome,
    _Live,
)

log = logging.getLogger("foreman_inator.chat")  # the name it had as one module


class _CommandsMixin:
    """In-chat commands of ``ChatManager``."""

    # ------------------------------------------------------------------ commands

    def command(self, session_id: int, cmd: Command) -> str:
        """Run one command; its reply goes out as an ``info`` event and is returned."""
        try:
            reply = self._command(session_id, cmd)
        except ChatError as exc:
            self._emit(session_id, "error", {"message": str(exc), "command": cmd.name})
            raise
        self._emit(session_id, "info", {"command": cmd.name, "text": reply})
        return reply

    def _command(self, session_id: int, cmd: Command) -> str:
        if cmd.name == "help":
            return HELP
        if cmd.name == "tier":
            r = self.set_tier(session_id, cmd.arg)
            return f"next message: tier {r.tier}, {r.endpoint.name} ({r.endpoint.kind})"
        if cmd.name == "model":
            return self._model_command(session_id, cmd.arg)
        if cmd.name == "abort":
            return "aborting the running turn" if self.abort(session_id) else "nothing is running"
        if cmd.name == "cost":
            return self.cost(session_id)["text"]
        if cmd.name == "status":
            st = self.status(session_id)
            return (
                f"session {st['id']} on {st['repo']} ({st['branch']} from {st['base_branch']}): "
                f"{st['state']}, tier {st['tier']} {st['model']}"
                + (" · local only" if st["local_only"] else "")
                + (" · network on" if st["network"] else "")
                + f" · locks: {', '.join(st['locks']) or 'none'} · {st['cost']}"
            )
        if cmd.name == "verify":
            out = self.verify(session_id)
            return out.summary + (f"\n{out.tail}" if out.tail else "")
        if cmd.name == "approve":
            self.approve(session_id)
            usd = self.spend.approval_usd
            return f"approved: one message may spend up to ${usd:.2f} past the caps"
        if cmd.name == "pr":
            s = self.open_pr(session_id, title=cmd.arg or None)
            return f"opened draft PR #{s.pr_number} from {s.branch}"
        if cmd.name == "discard":
            if cmd.arg.strip().lower() not in ("yes", "y", "confirm"):
                return "this deletes the session's worktree and branch; type /discard yes"
            self.discard(session_id)
            return "discarded: worktree and branch removed, nothing pushed"
        raise ChatError(f"/{cmd.name} is not handled here")

    def _model_command(self, session_id: int, arg: str) -> str:
        live = self._live_or_raise(session_id)
        name = arg.strip()
        if not name:
            r = live.rung
            have = ", ".join(f"{x.tier}:{x.endpoint.name}" for x in live.ladder)
            return f"tier {r.tier}, {r.endpoint.name} ({r.endpoint.kind}); ladder {have}"
        for r in live.ladder:
            if r.endpoint.name == name:
                self.set_tier(session_id, str(r.tier))
                return f"next message: tier {r.tier}, {r.endpoint.name} ({r.endpoint.kind})"
        raise ChatError(f"{name} is not on this session's ladder")

    def _emit_tier(self, live: _Live) -> None:
        r = live.rung
        self._emit(
            live.id,
            "tier",
            {"tier": r.tier, "model": r.endpoint.name, "kind": r.endpoint.kind},
        )

    def set_tier(self, session_id: int, arg: str) -> Rung:
        """``/tier up|down|N``: the next message's model; the running turn keeps its own
        (spend pins it). A local-only ladder tops out at its last local tier (#49)."""
        live = self._live_or_raise(session_id)
        with live.lock:
            new = move_tier(live.ladder, live.rung.tier, arg)
            live.rung = new
            self.spend.set_chat_model(session_id, new.endpoint.name)
            self.store.update_chat_session(session_id, tier=new.tier, model=new.endpoint.name)
            live.last_activity = self._clock()
        self._emit_tier(live)
        return new

    def abort(self, session_id: int) -> bool:
        live = self._live.get(session_id)
        if live is None or live.turn is None:
            return False
        return bool(live.server.abort())

    def approve(self, session_id: int) -> ChatTurn | None:
        """``/approve``: one turn may pass a cap, up to ``approval_usd`` (held in memory).
        The message the cap refused is sent again now, once; the manager never re-sends
        one by itself (7e)."""
        live = self._live_or_raise(session_id)
        self.spend.approve_chat(session_id)
        with live.lock:
            text = live.refused_text
            if text is None or live.state != "idle" or live.turn is not None:
                return None
            live.refused_text = None
        return self._begin_turn(live, text)

    def verify(self, session_id: int) -> VerifyOutcome:
        row = self.get(session_id)
        live = self._live.get(session_id)
        if row.state in FINAL_STATES:
            raise ChatError(f"chat session {session_id} is {row.state}")
        wt = live.worktree if live else self._mirror(row.repo).open_chat(session_id)
        return self._verifier(row, wt)
