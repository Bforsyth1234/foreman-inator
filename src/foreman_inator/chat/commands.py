"""``ChatManager`` part: in-chat commands (``/tier``, ``/model``, ``/abort``, ``/cost``,
``/status``, ``/verify``, ``/approve``, ``/pr``, ``/discard``, ``/help``)."""

from __future__ import annotations

import logging

from foreman_inator.chat.data import (
    FINAL_STATES,
    ISSUE_BODY_LIMIT,
    ISSUE_TITLE_LIMIT,
    NO_ISSUE_DRAFT,
    ChatError,
    ChatTurn,
    Command,
    IssueDraft,
    Rung,
)
from foreman_inator.chat.helpers import _units, issue_action, move_tier
from foreman_inator.chat.live import (
    HELP,
    VerifyOutcome,
    _Live,
    _one_line,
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
        if cmd.name == "issue":
            return self._issue_command(session_id, cmd.arg)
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
        one by itself (7e). A refused ``/issue <what>`` is sent again as one."""
        live = self._live_or_raise(session_id)
        self.spend.approve_chat(session_id)
        with live.lock:
            text = live.refused_text
            if text is None or live.state != "idle" or live.turn is not None:
                return None
            live.refused_text = None
            issue, live.refused_issue = live.refused_issue, False
        return self._begin_turn(live, text, issue=issue)

    # ------------------------------------------------------------------ issue (GH #192)

    def issue_draft(self, session_id: int) -> IssueDraft | None:
        """The session's issue draft, or None. It lives in memory with the session's
        server: nothing is stored, and it is gone when the session ends."""
        live = self._live.get(session_id)
        return live.issue_draft if live is not None else None

    def save_issue_draft(self, session_id: int, title: str, body: str) -> IssueDraft:
        """The user's edit of the draft on the chat page: the title on one line, both
        scrubbed, neither empty nor over GitHub's limits. The draft is replaced and
        shown as ``saved``."""
        clean_title = " ".join(self.scrub(title).split())
        clean_body = self.scrub(body.replace("\r\n", "\n")).strip()  # a form posts CRLF
        if not clean_title or _units(clean_title) > ISSUE_TITLE_LIMIT:
            raise ChatError(
                f"the issue title must be one line of at most {ISSUE_TITLE_LIMIT} characters"
            )
        if not clean_body or _units(clean_body) > ISSUE_BODY_LIMIT:
            raise ChatError(
                f"the issue body must not be empty nor over {ISSUE_BODY_LIMIT} characters"
            )
        draft = IssueDraft(clean_title, clean_body)
        live = self._live_or_raise(session_id)
        with live.lock:
            live.issue_draft = draft
        self._emit(session_id, "issue", {"kind": "saved", "title": draft.title, "body": draft.body})
        return draft

    def create_issue(self, session_id: int) -> tuple[int, str]:
        """``/issue create`` (GH #192): the **app** puts the session's draft on GitHub
        through its GitHub App installation (never the model, which has no token), and
        only because the user asked: with no labels, whatever the draft says, and only
        in the session's own watched repo. A failure is a ``ChatError`` and the draft
        stays. Returns the new issue's number and URL; the command's reply shows them."""
        live = self._live_or_raise(session_id)
        with live.lock:
            draft = live.issue_draft
        if draft is None:
            raise ChatError(NO_ISSUE_DRAFT)
        if self.github is None:
            raise ChatError("no GitHub client: cannot create an issue")
        if live.repo not in tuple(getattr(self.config, "repos", ())):
            raise ChatError(f"{live.repo} is not a watched repo: the issue is not created here")
        try:  # the app's call: no model, no sandbox, no lock held
            issue = self.github.create_issue(live.repo, title=draft.title, body=draft.body)
        except Exception as exc:
            raise ChatError(
                f"could not create the issue: {_one_line(self.scrub(exc), 500)}"
            ) from exc
        url = f"https://github.com/{live.repo}/issues/{issue.number}"
        with live.lock:  # a draft edited meanwhile stays: it is not what was created
            if live.issue_draft == draft:
                live.issue_draft = None
        self._emit(
            session_id,
            "issue",
            {"kind": "created", "number": issue.number, "url": url, "title": draft.title},
        )
        return issue.number, url

    def _issue_command(self, session_id: int, arg: str) -> str:
        """/issue create|discard, or /issue alone: show the draft. (Any other argument
        is a request to draft, a turn, and never comes here.)"""
        action = issue_action(arg)
        if action == "create":
            number, url = self.create_issue(session_id)
            return f"created issue #{number}: {url}"
        live = self._live_or_raise(session_id)
        if action == "discard":
            with live.lock:
                draft, live.issue_draft = live.issue_draft, None
            if draft is None:
                raise ChatError(NO_ISSUE_DRAFT)
            self._emit(session_id, "issue", {"kind": "discarded"})
            return "issue draft discarded"
        draft = live.issue_draft
        if draft is None:
            return NO_ISSUE_DRAFT
        return (
            "issue draft: /issue create puts it on GitHub with no labels, /issue discard "
            f"drops it, the chat page edits it\n\n{draft.title}\n\n{draft.body}"
        )

    def verify(self, session_id: int) -> VerifyOutcome:
        row = self.get(session_id)
        live = self._live.get(session_id)
        if row.state in FINAL_STATES:
            raise ChatError(f"chat session {session_id} is {row.state}")
        wt = live.worktree if live else self._mirror(row.repo).open_chat(session_id)
        return self._verifier(row, wt)
