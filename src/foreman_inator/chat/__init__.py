"""Chat sessions: interactive coding through the ladder, proxy, caps and sandbox (todo #71).

The design is ``docs/chat-design.md`` (its "Decisions (user, 2026-11-25)" override the
earlier text). This module holds the pure helpers (command parser, chat branch name,
per-session tier ladder and tier moves, SSE framing, text-part delta, event buffer) and
``ChatManager``, the engine both front ends (``fman chat``, ``/chat``) call. It is built
on the wave 19 pieces: the store's chat tables (migration 012), the proxy's chat
contexts and local-slot fallback hook (``proxy.server``), ``runner.opencode.ChatServer``
and ``build_chat_config``, ``RepoMirror.create_chat/open_chat``, the chat spend gate
(``spend.Spend`` chat methods, ``spend.chat_cloud_fallback``) and the chat file locks
(``locks.Locks.chat_touch/release_chat``).

SSE framing follows the WHATWG HTML standard, "Server-sent events", section 9.2.6
(https://html.spec.whatwg.org/multipage/server-sent-events.html, read 2026-11-25): a
frame is ``field: value`` lines ended by a blank line; ``id`` sets the last event id the
browser sends back as ``Last-Event-ID`` on reconnect; ``event`` names the type; each
``data`` line is one line of payload. The payload here is one line of JSON
(``json.dumps`` escapes newlines), so model text can never end a frame early or forge
another field.

Resume (rule 12): OpenCode 1.18.7 keeps sessions in ``<XDG_DATA_HOME>/opencode/
opencode.db``; a server started again on the same data dir answers ``GET /session/{id}``
with the old session and its full message list, so resuming an ``ended`` chat is "start a
new server on the kept state dir ``<home>/opencode/chats/<id>`` and keep prompting the
stored session id" (``ChatServer.start(resume=...)``; checked against the binary and
https://opencode.ai/docs/server/ on 2026-11-25, recorded in ``ChatServer``'s docstring).

Module map (the package was one ``chat.py``; split so a reader opens only the part it
needs; every name is still importable from ``foreman_inator.chat``):

* ``data``: defaults, states, event types, ``ChatError``, ``Rung``, ``ChatSession``,
  ``ChatTurn``, ``ChatEvent`` (SSE framing), ``Command``.
* ``helpers``: pure helpers: ``parse_command``, ``chat_branch``, ``tier_ladder``,
  ``rung_for``, ``start_rung``, ``move_tier``, ``text_delta``, ``EventBuffer``.
* ``live``: the engine's shared internals: ``HELP``, state-dir and limit constants,
  ``_JOIN_S``, secret patterns, ``_HOSTED``, ``ChatServerLike``, ``VerifyOutcome``,
  ``_Turn``, ``_Live``, row views and event-text helpers.
* ``manager``: ``ChatManager``: constructor, paths and default collaborators. Its
  methods come from the part modules below (mixins, no name defined twice).
* ``hooks``: proxy hooks (local-slot fallback, usage), events and scrubbing, reads.
* ``lifecycle``: ``start``, ``resume``, ``_open``, host claim, recorder, idle reaper.
* ``turns``: ``send``, the turn thread, OpenCode events, turn end, chat file locks.
* ``commands``: in-chat commands, ``set_tier``, ``abort``, ``approve``, ``verify``.
* ``closing``: ``open_pr``, ``discard``, ``end_idle``, ``shutdown``, ``recover``.

Imports only go down that list (``data`` <- ``helpers`` <- ``live`` <- the part modules
<- ``manager`` <- this file), so there is no cycle; the one upward reference,
``closing`` reading ``_JOIN_S`` through this package so a patch of
``foreman_inator.chat._JOIN_S`` takes effect, is an attribute read at call time.
"""

from __future__ import annotations

import logging

from foreman_inator.chat.data import _ALIASES as _ALIASES
from foreman_inator.chat.data import CHAT_BRANCH_PREFIX as CHAT_BRANCH_PREFIX
from foreman_inator.chat.data import COMMANDS as COMMANDS
from foreman_inator.chat.data import DEFAULT_CHAT_MONTHLY_USD as DEFAULT_CHAT_MONTHLY_USD
from foreman_inator.chat.data import DEFAULT_IDLE_MINUTES as DEFAULT_IDLE_MINUTES
from foreman_inator.chat.data import DEFAULT_MAX_SESSIONS as DEFAULT_MAX_SESSIONS
from foreman_inator.chat.data import DEFAULT_START_TIER as DEFAULT_START_TIER
from foreman_inator.chat.data import DEFAULT_TURN_BUDGET_USD as DEFAULT_TURN_BUDGET_USD
from foreman_inator.chat.data import EVENT_BUFFER as EVENT_BUFFER
from foreman_inator.chat.data import EVENT_TYPES as EVENT_TYPES
from foreman_inator.chat.data import FINAL_STATES as FINAL_STATES
from foreman_inator.chat.data import ISSUE_BODY_LIMIT as ISSUE_BODY_LIMIT
from foreman_inator.chat.data import ISSUE_TITLE_LIMIT as ISSUE_TITLE_LIMIT
from foreman_inator.chat.data import LIVE_STATES as LIVE_STATES
from foreman_inator.chat.data import RECORDER_ROLE as RECORDER_ROLE
from foreman_inator.chat.data import ChatError as ChatError
from foreman_inator.chat.data import ChatEvent as ChatEvent
from foreman_inator.chat.data import ChatSession as ChatSession
from foreman_inator.chat.data import ChatState as ChatState
from foreman_inator.chat.data import ChatTurn as ChatTurn
from foreman_inator.chat.data import Command as Command
from foreman_inator.chat.data import EventType as EventType
from foreman_inator.chat.data import IssueDraft as IssueDraft
from foreman_inator.chat.data import Rung as Rung
from foreman_inator.chat.data import TurnStatus as TurnStatus
from foreman_inator.chat.helpers import ISSUE_ACTIONS as ISSUE_ACTIONS
from foreman_inator.chat.helpers import EventBuffer as EventBuffer
from foreman_inator.chat.helpers import chat_branch as chat_branch
from foreman_inator.chat.helpers import issue_action as issue_action
from foreman_inator.chat.helpers import issue_prompt as issue_prompt
from foreman_inator.chat.helpers import move_tier as move_tier
from foreman_inator.chat.helpers import parse_command as parse_command
from foreman_inator.chat.helpers import parse_issue_draft as parse_issue_draft
from foreman_inator.chat.helpers import rung_for as rung_for
from foreman_inator.chat.helpers import start_rung as start_rung
from foreman_inator.chat.helpers import text_delta as text_delta
from foreman_inator.chat.helpers import tier_ladder as tier_ladder
from foreman_inator.chat.live import _GH_TOKEN as _GH_TOKEN
from foreman_inator.chat.live import _HOSTED as _HOSTED
from foreman_inator.chat.live import _HOSTED_LOCK as _HOSTED_LOCK
from foreman_inator.chat.live import _JOIN_S as _JOIN_S
from foreman_inator.chat.live import _URL_CRED as _URL_CRED
from foreman_inator.chat.live import CLAIMED_STATES as CLAIMED_STATES
from foreman_inator.chat.live import HELP as HELP
from foreman_inator.chat.live import HOST_FILE as HOST_FILE
from foreman_inator.chat.live import STATE_DIR as STATE_DIR
from foreman_inator.chat.live import SUMMARY_LIMIT as SUMMARY_LIMIT
from foreman_inator.chat.live import TAIL_LIMIT as TAIL_LIMIT
from foreman_inator.chat.live import TITLE_LIMIT as TITLE_LIMIT
from foreman_inator.chat.live import ChatServerLike as ChatServerLike
from foreman_inator.chat.live import ServerFactory as ServerFactory
from foreman_inator.chat.live import VerifyOutcome as VerifyOutcome
from foreman_inator.chat.live import _iso as _iso
from foreman_inator.chat.live import _Live as _Live
from foreman_inator.chat.live import _one_line as _one_line
from foreman_inator.chat.live import _refusal_data as _refusal_data
from foreman_inator.chat.live import _tool_summary as _tool_summary
from foreman_inator.chat.live import _Turn as _Turn
from foreman_inator.chat.live import _turn_view as _turn_view
from foreman_inator.chat.live import _view as _view
from foreman_inator.chat.manager import ChatManager as ChatManager

log = logging.getLogger(__name__)


__all__ = [
    "CHAT_BRANCH_PREFIX",
    "COMMANDS",
    "DEFAULT_CHAT_MONTHLY_USD",
    "DEFAULT_IDLE_MINUTES",
    "DEFAULT_MAX_SESSIONS",
    "DEFAULT_START_TIER",
    "DEFAULT_TURN_BUDGET_USD",
    "EVENT_TYPES",
    "HELP",
    "ISSUE_ACTIONS",
    "ISSUE_BODY_LIMIT",
    "ISSUE_TITLE_LIMIT",
    "ChatError",
    "ChatEvent",
    "ChatManager",
    "ChatServerLike",
    "ChatSession",
    "ChatState",
    "ChatTurn",
    "Command",
    "EventBuffer",
    "IssueDraft",
    "Rung",
    "VerifyOutcome",
    "chat_branch",
    "issue_action",
    "issue_prompt",
    "move_tier",
    "parse_command",
    "parse_issue_draft",
    "rung_for",
    "start_rung",
    "text_delta",
    "tier_ladder",
]
