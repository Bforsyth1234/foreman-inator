"""The wrap-up notice: tell a writer near its attempt budget to finish up.

The spend hook answers a writer call's ``estimate`` with a `BudgetUse` (instead of plain
True) when the attempt has a budget for that model kind: how much of it the attempt has
used, by the same numbers its budget check reads (``Spend._attempt_check``). When that
is at least ``NOTICE_AT`` of the budget, the proxy adds ``NOTICE`` to the end of the
request it forwards (`with_notice`), so the model sees it on that call and on every later
one, with current numbers, until the budget stops the run. The client never sees it: its
own conversation, the recorder's request and the span's ``input.value`` keep what it sent;
the span gets ``llm.budget_notice``.

Where the notice goes (only ever after everything the client sent, never in the system
prompt, so a cached prefix stays valid):

* ``chat/completions``: a new ``{"role": "user", "content": NOTICE}`` message after the
  last one, when that last one is a ``user`` or ``tool`` message (a user message may
  follow tool results).
* Anthropic ``messages``: a ``{"type": "text"}`` block after the last block of the last
  message, when that is a ``user`` message (a user message whose content is
  ``tool_result`` blocks may carry text after them). String content becomes the one text
  block it stands for, then the notice.

Any other shape (no messages, a last ``assistant`` message, content that is neither a
non-empty string nor a non-empty list of blocks) is forwarded untouched.

Never on OpenCode's compaction call (`is_compaction_request`): that call asks the model to
summarise the conversation so the writer can go on from the summary, and a "stop
exploring, be short" notice there would only thin the summary.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

#: Share of the attempt budget from which every writer call carries the notice.
NOTICE_AT = 0.70

#: The notice; ``{usage}`` is e.g. "1,430,000 of 2,000,000 uncached input tokens, 72%".
NOTICE = (
    "[Notice from the foreman-inator worker, not from the issue or a tool.] "
    "This attempt has used {usage} of its budget. Every call re-sends the "
    "conversation so far, so only a few more calls fit before the attempt is stopped. "
    "Stop exploring now. Finish the change, take out any temporary or experimental "
    "code, run only the tests for the files you changed, and then stop with your usual "
    "short summary."
)


#: How OpenCode's compaction call ends: its last user message (the last text block, for
#: block content) starts with one of these. OpenCode 2.5.0 (the binary's summary prompt and
#: its retry after a summary that missed the template, both seen in the requests a real
#: 2.5.0 ``opencode serve`` sent, 2026-12-10). Unlike 1.18's, the 2.5 call keeps the
#: system prompt and the tools (so it reads the prompt cache), so "no tools" no longer
#: identifies it. Re-check on an OpenCode upgrade.
COMPACTION_PROMPTS = (
    "You MUST summarize the conversation above into a structured summary",
    "The previous response did not fill in the required summary template.",
)


def is_compaction_request(body: dict[str, Any]) -> bool:
    """Whether ``body`` (a ``chat/completions`` or ``messages`` request) is OpenCode's
    compaction call: the last message is a user message whose text (its last text block,
    for block content) starts with one of ``COMPACTION_PROMPTS``. Issue text cannot pass
    for one: it only ever sits inside the writer prompt, which starts with our own words,
    and a tool result is a ``tool`` message or a ``tool_result`` block, never that text."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
        return False
    last = messages[-1]
    if last.get("role") != "user":
        return False
    content = last.get("content")
    if isinstance(content, list):
        # The last text block: the AI SDK's Anthropic converter merges consecutive user
        # messages into one, so OpenCode's summary prompt can follow other blocks.
        texts = [b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        content = texts[-1] if texts else None
    return isinstance(content, str) and content.lstrip().startswith(COMPACTION_PROMPTS)


@dataclass(frozen=True)
class BudgetUse:
    """How much of its own budget a writer attempt has used (the larger share, when it
    has both an input-token and a dollar budget)."""

    used: float
    limit: float
    unit: Literal["tokens", "usd"]

    @property
    def share(self) -> float:
        return self.used / self.limit if self.limit > 0 else 1.0

    @property
    def near(self) -> bool:
        return self.share >= NOTICE_AT

    def text(self) -> str:
        pct = int(self.share * 100 + 1e-9)
        if self.unit == "usd":
            usage = f"${self.used:,.2f} of ${self.limit:,.2f}, {pct}%"
        else:
            usage = f"{int(self.used):,} of {int(self.limit):,} uncached input tokens, {pct}%"
        return NOTICE.format(usage=usage)


def with_notice(body: dict[str, Any], rest: str, text: str) -> dict[str, Any] | None:
    """``body`` with ``text`` after the conversation (see the module docstring), or None
    when the request has a shape that cannot safely be extended. ``body`` is not changed."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
        return None
    last = messages[-1]
    if rest == "chat/completions":
        if last.get("role") not in ("user", "tool"):
            return None
        return {**body, "messages": [*messages, {"role": "user", "content": text}]}
    if rest == "messages":
        content = last.get("content")
        if last.get("role") != "user":
            return None
        if isinstance(content, str) and content:
            blocks: list[Any] = [{"type": "text", "text": content}]
        elif isinstance(content, list) and content and all(isinstance(b, dict) for b in content):
            blocks = list(content)
        else:
            return None
        extended = {**last, "content": [*blocks, {"type": "text", "text": text}]}
        return {**body, "messages": [*messages[:-1], extended]}
    return None
