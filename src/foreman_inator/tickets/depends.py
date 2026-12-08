"""Issue dependencies: ``Depends on #N`` / ``Blocked by #N`` in an issue body.

An issue may name other issues of the same repo that must be merged before work on it
starts. The worker holds such a ticket in ``todo`` (``QueueSteps.dependency_gate``):
no routing, no attempt, no file locks, nothing counted, until every dependency is
satisfied; then it starts as any ticket does, on a worktree cut from the base branch's
current tip.

Syntax (``parse_dependencies``)
-------------------------------
``depends on`` or ``blocked by`` (any case, an optional ``:``), then one or more issue
references separated by commas, spaces, ``and`` or ``&``: ``Depends on #124``,
``**Blocked by:** #124, #125``, ``depends on #124 and #125``. Markdown emphasis (``*``,
``_``) is ignored; text inside code (fenced blocks and inline backticks) is not read.
A reference ``owner/repo#N`` counts only when it names the ticket's own repo; any other
repo's reference is ignored (never recorded, never waited on). ``not blocked by #N`` and
plain mentions (``Part 2 of 4 of #122``, ``see #50``, ``Refs #12``) are not dependencies.
An issue naming itself is ignored.

Satisfied (``check``)
---------------------
Per dependency ``#N``, first match wins:

1. a ticket for ``#N`` is ``done`` (its PR was merged): satisfied;
2. a ticket for ``#N`` is open: wait (``on issue #N (not merged yet)``);
3. the issue's GitHub state, as the poller cached it under the cursor ``dep:<N>``
   (``issue_state``): closed as completed: satisfied; closed otherwise (not planned,
   duplicate): flagged; missing: flagged; a pull request: flagged (name the issue);
   open with only dropped tickets: flagged (its ticket was dropped without a merge);
   open with no ticket: wait (and say when it has no ``agent`` label: it may be done by
   hand); not cached yet: wait while the poller reads it.

A cycle among ``todo`` tickets (A depends on B, B on A, or longer) is flagged on the
cycle's youngest issue (the highest number); the others wait on it, so nothing
deadlocks, and fixing either declaration ends it. A flag is ``dependency: <why>``; the
worker clears it on its own as soon as ``check`` no longer finds the problem (an edited
issue body, a reopened dependency, a new ticket for it).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from foreman_inator.db.store import OPEN_COLUMNS, Store, Ticket

#: ``tickets.flag_reason`` kind for a dependency that can never be satisfied as written.
FLAG_DEPENDENCY = "dependency"

_FENCE = re.compile(r"^[ \t]*(```|~~~).*?^[ \t]*\1[^\n]*$", re.MULTILINE | re.DOTALL)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_REF = r"(?:[A-Za-z0-9][\w.-]*/[\w.-]+)?#\d+\b"
_SEP = r"\s*,?\s*(?:(?:and|&)\s*)?"
_DECL = re.compile(
    rf"(?<!\bnot\s)\b(?:depends\s+on|blocked\s+by)\b\s*:?\s*(?P<refs>{_REF}(?:{_SEP}{_REF})*)",
    re.IGNORECASE,
)
_ONE_REF = re.compile(r"(?:(?P<repo>[A-Za-z0-9][\w.-]*/[\w.-]+))?#(?P<n>\d+)\b")


def parse_dependencies(
    text: str | None, *, repo: str | None = None, own: int | None = None
) -> tuple[int, ...]:
    """The same-repo issue numbers ``text`` declares as dependencies, sorted, unique.
    ``repo``: the ticket's repo (an ``owner/repo#N`` naming it counts); ``own``: the
    issue's own number (dropped)."""
    if not text:
        return ()
    plain = _INLINE_CODE.sub(" ", _FENCE.sub(" ", text))
    plain = plain.replace("*", "").replace("_", "")
    found: set[int] = set()
    for m in _DECL.finditer(plain):
        for ref in _ONE_REF.finditer(m.group("refs")):
            other = ref.group("repo")
            if other is not None and (repo is None or other.lower() != _strip(repo).lower()):
                continue
            n = int(ref.group("n"))
            if n > 0 and n != own:
                found.add(n)
    return tuple(sorted(found))


def _strip(repo: str) -> str:
    return repo.replace("_", "")  # emphasis stripping above removed underscores


def ticket_dependencies(repo: str, issue_number: int, body: str | None) -> list[int]:
    """What ``tickets.depends_on`` stores for an issue body."""
    return list(parse_dependencies(body, repo=repo, own=issue_number))


# --------------------------------------------------------------------------- GitHub state


def dep_cursor(issue_number: int) -> str:
    """The ``poll_cursors`` name under which the poller caches issue ``#N``'s state."""
    return f"dep:{issue_number}"


MISSING = json.dumps({"state": "missing"}, sort_keys=True)


def issue_state(issue: Any, agent_label: str = "agent") -> str:
    """The cached value for a ``github.client.Issue`` (state, close reason, agent label)."""
    if getattr(issue, "is_pull_request", False):
        return json.dumps({"state": "pull_request"}, sort_keys=True)
    agent = any(x.lower() == agent_label.lower() for x in issue.labels)
    return json.dumps(
        {"state": issue.state, "reason": issue.state_reason, "agent": agent}, sort_keys=True
    )


def _cached(store: Store, repo: str, n: int) -> dict[str, Any] | None:
    raw = store.get_cursor(repo, dep_cursor(n))
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def needs_github(store: Store, repo: str, n: int) -> bool:
    """Is issue ``#N``'s GitHub state needed? Not while a ticket for it is done or open."""
    return not any(
        t.column == "done" or t.column in OPEN_COLUMNS for t in store.tickets_for_issue(repo, n)
    )


# --------------------------------------------------------------------------- the check


@dataclass(frozen=True)
class DepCheck:
    """``waits``: one ``fman status`` text per unmet dependency; ``problem``: the flag
    reason when a dependency can never be satisfied as written. Ready: neither."""

    waits: tuple[str, ...] = ()
    problem: str | None = None

    @property
    def ready(self) -> bool:
        return not self.waits and self.problem is None


def _one(store: Store, repo: str, n: int) -> tuple[str, str | None]:
    """``("ok", None)``, ``("wait", text)`` or ``("bad", why)`` for dependency ``#N``."""
    tickets = store.tickets_for_issue(repo, n)
    if any(t.column == "done" for t in tickets):
        return "ok", None
    if any(t.column in OPEN_COLUMNS for t in tickets):
        return "wait", f"on issue #{n} (not merged yet)"
    info = _cached(store, repo, n)
    if info is None:
        return "wait", f"on issue #{n} (checking it on GitHub)"
    state = info.get("state")
    if state == "missing":
        return "bad", f"#{n} does not exist in {repo}"
    if state == "pull_request":
        return "bad", f"#{n} is a pull request; name the issue it closes instead"
    if state == "closed":
        reason = info.get("reason") or "completed"
        if reason == "completed":
            return "ok", None
        return "bad", f"#{n} was closed as {str(reason).replace('_', ' ')}"
    if tickets:
        return "bad", f"#{n}'s ticket was dropped without a merge (the issue is still open)"
    if info.get("agent"):
        return "wait", f"on issue #{n} (not merged yet)"
    return "wait", f"on issue #{n} (not merged yet; no `agent` label: it may be done by hand)"


def find_cycle(store: Store, t: Ticket) -> tuple[int, ...] | None:
    """A dependency cycle through ``t``'s issue among the repo's ``todo`` tickets, as
    issue numbers starting with ``t``'s, or None. Only ``todo`` tickets can deadlock:
    a started ticket does not wait on anything."""
    edges: dict[int, set[int]] = {}
    for o in store.list_tickets(column="todo", repo=t.repo):
        edges.setdefault(o.issue_number, set()).update(o.depends_on)
    start = t.issue_number
    stack: list[tuple[int, list[int]]] = [(start, [start])]
    seen: set[int] = set()
    while stack:
        node, path = stack.pop()
        for nxt in sorted(edges.get(node, ()), reverse=True):
            if nxt == start:
                return tuple(path)
            if nxt in edges and nxt not in seen:
                seen.add(nxt)
                stack.append((nxt, [*path, nxt]))
    return None


def check(store: Store, t: Ticket) -> DepCheck:
    """Is ``t`` free to start as far as its dependencies go? See the module docstring."""
    deps = [n for n in t.depends_on if n != t.issue_number]
    if not deps:
        return DepCheck()
    cycle = find_cycle(store, t)
    if cycle is not None and t.issue_number == max(cycle):
        path = " → ".join(f"#{n}" for n in (*cycle, cycle[0]))
        return DepCheck(problem=f"{FLAG_DEPENDENCY}: dependency cycle {path}")
    waits: list[str] = []
    for n in deps:
        kind, text = _one(store, t.repo, n)
        if kind == "bad":
            return DepCheck(problem=f"{FLAG_DEPENDENCY}: {text}")
        if kind == "wait" and text is not None:
            waits.append(text)
    return DepCheck(waits=tuple(waits))


def referenced(tickets: Iterable[Ticket]) -> set[int]:
    """Every issue number the ``todo`` tickets among ``tickets`` depend on."""
    return {n for t in tickets if t.column == "todo" for n in t.depends_on}


__all__ = [
    "FLAG_DEPENDENCY",
    "MISSING",
    "DepCheck",
    "check",
    "dep_cursor",
    "find_cycle",
    "issue_state",
    "needs_github",
    "parse_dependencies",
    "referenced",
    "ticket_dependencies",
]
