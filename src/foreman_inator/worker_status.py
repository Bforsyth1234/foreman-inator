"""``fman status`` and ``fman repo set-verify`` (todo #14, #21).

``render_status`` reads the store only (open it with ``read_only=True``), so it works
whether or not the worker is running. Since #21 it also shows which tickets wait on file
locks held by other tickets (#19) or on a spend approval (#18), and ends with the cloud
spend line when given the config. Wave 6b: a ticket waiting on ``needs-info`` (#44) or on
GitHub CI (#41) says so, and with the config the sandbox line (#40) comes last, loudly
when the sandbox is off. Wave 9: the champion lines (#24, including "PROMPT CHANGED ...
(not promoted)") and the running experiments count. ``set_verify_command`` saves a repo's verify
command and lifts the "no verify command" flag from that repo's open tickets, so the
running worker picks them up on its next pass. #51: one ``Profile <repo>: ...`` line per
repo whose profile is not ``default``, and ``set_profile`` for ``fman repo set-profile``.
Wave 15: with ``ollama_host`` the "Ollama: N loaded (X GB)" / "Ollama: unreachable (...)"
line (#35, ``resources.ollama``), and with ``plugins`` one line per plugin (#45).
Wave 21: the spend line carries chat spend (#71) and a ticket with a carried spend
approval shows what it still allows (#82, ``Spend.approval_note``).
Wave 23 (#34 ``ab:pair``, GH #16): each side of a pair is its own ticket line, tagged
``pair #k A · <model>`` / ``pair #k B · <model>`` (``pair_tag``); once both sides' PRs
are ready for you, both lines say ``WAITING: on your pick: merge #x or #y``
(``pair_pick_wait``). Unpaired lines are unchanged. A ``todo`` ticket whose issue says
``Depends on #N`` shows ``WAITING: on issue #N (not merged yet)`` until it is merged
(``tickets.depends``).
#194: a PR in testing whose re-check on its moved base is due or running shows
``RE-CHECK: on <base> at <sha> (checks re-run, no model call)``; one whose re-check
failed shows ``RE-CHECK FAILED: on <base> at <sha>; ...`` until a rebase attempt
replaces the change on the PR (``worker_rebase.recheck_waiting`` / ``recheck_failed``).
#196: with ``file_locks = "optimistic"`` a ticket that wants files another ticket holds
is not WAITING; it and the other ticket each show ``OVERLAPS: ticket #k (PR #p), ...``
(the open tickets it was let run beside, ``locks.overlapped_with``, plus the live
conflicts). A ``File locks: ...`` line counts the tickets that overlapped and the rebase
attempts an allowed overlap led to (``locks.overlap_counts``); it is shown in optimistic
mode, or in strict once any overlap was recorded.
#171: with the config, an attempt on a flat-fee plan also shows what its calls cost in
real dollars (#169's pricing: their share of the plan's monthly fee, "amortised") beside
its credits, marked as the estimate they are, and the list price (``_plan_text``).
GH #207: an attempt on a model whose ``reasoning_effort`` is set (``config.models``) says
``tier N, reasoning effort <it>`` in its line.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta

import httpx

from foreman_inator.config import AttemptBudget, Config, attempt_budget_of
from foreman_inator.db.store import COLUMNS, Attempt, Pair, PlanSpend, Store, Ticket
from foreman_inator.experiments import variants
from foreman_inator.locks import Locks, overlap_counts, overlapped_with
from foreman_inator.plan_quota import Cost
from foreman_inator.plugins import PluginSet
from foreman_inator.plugins import status_lines as plugin_status_lines
from foreman_inator.pr.publisher import (
    _PAID_EPSILON,
    format_cost,
    format_credits,
    format_spend,
    plan_paid_usd,
)
from foreman_inator.resources.ollama import STATUS_TIMEOUT_SECONDS, Unreachable, loaded_models
from foreman_inator.routing import profile as prof
from foreman_inator.runner import sandbox
from foreman_inator.spend import FLAG_SPEND_CAP, Spend
from foreman_inator.tickets import depends
from foreman_inator.tickets.lifecycle import clarify_cursor
from foreman_inator.worker_policy import FLAG_NO_VERIFY
from foreman_inator.worker_queue import open_pr_wait_text
from foreman_inator.worker_rebase import recheck_failed, recheck_waiting

_TITLES = {
    "todo": "TODO",
    "in_progress": "IN PROGRESS",
    "testing": "TESTING (waiting for your review)",
    "done": "DONE",
    "dropped": "DROPPED",
}
TITLE_WIDTH = 40


def _usd(value: float) -> str:
    return f"${value:.2f}"


def _attempt_text(
    attempts: Sequence[Attempt],
    budget_usd: AttemptBudget = None,
    plan_models: frozenset[str] = frozenset(),
    plan: PlanSpend | None = None,
    efforts: Mapping[str, str] | None = None,
    *,
    cost: Cost | None = None,
) -> str:
    """``plan``: the latest attempt's flat-fee plan calls (``Store.attempt_plan_spend``);
    with them its cost reads ``165 credits (plan) · $0.85 at list price`` (or ``$0.05 paid
    · ...`` when it also made metered calls) instead of dollars (``format_spend``).
    ``cost`` (#171, ``fman status`` with the config): what those calls cost in real
    dollars, #169's pricing (``_plan_cost``); with it the plan part is ``_plan_text``.
    ``efforts`` (GH #207): each model's ``reasoning_effort`` by name; when the attempt's
    model has one, its tier reads ``tier N, reasoning effort <it>``."""
    if not attempts:
        return "not started"
    a = attempts[-1]
    if a.ended_at is None:
        state = "running"
    elif a.outcome is None:
        state = "checks passed" if a.tests_passed else "finished"
    else:
        state = a.outcome.replace("_", " ")
    cost_text = ""
    if plan is not None and plan.calls:
        cost_text = f", {_plan_text(a.cost_usd, plan, cost)}"
    elif a.cost_usd:
        cost_text = f", {_usd(a.cost_usd)}"
        # #58: the attempt's spend against its budget. A flat-fee plan model's calls skip
        # the USD budget (their cost is list price only), so no "of $budget" for them.
        limit = attempt_budget_of(budget_usd, a.model)  # the model's own, when it has one
        if limit is not None and a.model not in plan_models:
            cost_text += f" of {_usd(limit)}"
    effort = (efforts or {}).get(a.model)
    tier = f"tier {a.tier}, reasoning effort {effort}" if effort else f"tier {a.tier}"
    return f"attempt {len(attempts)} ({a.trigger}, {a.model}, {tier}{cost_text}): {state}"


def _plan_text(total_usd: float, plan: PlanSpend, cost: Cost | None) -> str:
    """The plan part of an attempt's cost (``plan``: its flat-fee plan calls). Without
    ``cost`` it is ``format_spend``, as on the other cost displays. With it (#171): ``165
    credits (plan, estimated) · $0.99 amortised so far · $0.85 at list price``, or
    ``$0.05 paid · ...`` when the attempt also made metered calls. The credits are the
    proxy's estimate, hence "estimated". The amortised figure is the calls' share of the
    plan's monthly fee (#169, ``_plan_cost``), "so far" while their month runs: it falls
    as the plan uses more credits. A call that could not be priced (``Cost.unpriced``)
    leaves the figure out rather than understate it."""
    if cost is None:
        return format_spend(total_usd, plan, money=_usd)
    parts: list[str] = []
    paid = plan_paid_usd(total_usd, plan)
    if paid > _PAID_EPSILON:
        parts.append(f"{_usd(paid)} paid")
    unknown = "" if plan.calls_without_credits >= plan.calls else ", estimated"
    parts.append(f"{format_credits(plan)} (plan{unknown})")
    if not cost.unpriced:
        so_far = " so far" if cost.partial else ""
        parts.append(f"{format_cost(cost.usd)} amortised{so_far}")
    parts.append(f"{_usd(plan.list_usd)} at list price")
    return " · ".join(parts)


def latest_plan(store: Store | None, attempts: Sequence[Attempt]) -> PlanSpend | None:
    """The latest attempt's flat-fee plan calls, for ``_attempt_text``; None without a
    store, an attempt or any plan call."""
    if store is None or not attempts:
        return None
    return store.attempt_plan_spend([attempts[-1].id]).get(attempts[-1].id)


def _plan_cost(store: Store, a: Attempt, spend: Spend) -> Cost:
    """#171: what attempt ``a``'s flat-fee plan calls cost in real dollars: #169's pricing
    (``PlanQuota.prices``, with ``spend``'s plan models and clock), so ``Cost.usd`` is
    the calls' share of the plan's monthly fee. The calls are the ones ``latest_plan``
    counts for ``a``: its ``plan = 1`` ledger rows, from its start up to its end."""
    until = None if a.ended_at is None else a.ended_at + timedelta(microseconds=1)
    rows = [
        e
        for e in store.spend_entries(since=a.started_at, until=until)
        if e.plan and e.attempt_id == a.id
    ]
    prices = spend.quota.prices(rows, now=spend.now())
    return sum((prices.calls[e.id].cost for e in rows), Cost())


def _line(
    t: Ticket,
    attempts: Sequence[Attempt],
    waits: dict[int, tuple[int, ...]] | None = None,
    store: Store | None = None,
    budget_usd: AttemptBudget = None,
    open_pr_cap: int | None = None,
    chat_waits: dict[int, tuple[int, ...]] | None = None,
    spend: Spend | None = None,
    pairs: dict[int, Pair] | None = None,
    plan_models: frozenset[str] = frozenset(),
    overlaps: dict[int, str] | None = None,
    efforts: Mapping[str, str] | None = None,
) -> str:
    title = " ".join(t.title.split())
    if len(title) > TITLE_WIDTH:
        title = title[: TITLE_WIDTH - 1] + "…"
    parts = [f"  #{t.id:<4} {t.repo}#{t.issue_number:<5} {title:<{TITLE_WIDTH}}"]
    pair = (pairs or {}).get(t.id)
    if pair is not None:
        parts.append(pair_tag(pair, t, attempts))
    plan = latest_plan(store, attempts)
    # #171: with the config, what the plan calls cost in real dollars (#169's pricing)
    cost = None if plan is None or spend is None else _plan_cost(store, attempts[-1], spend)
    parts.append(_attempt_text(attempts, budget_usd, plan_models, plan, efforts, cost=cost))
    if t.pr_number is not None:
        parts.append(f"PR #{t.pr_number}")
    line = "  ".join(parts)
    if t.column in ("done", "dropped"):
        return line  # #50: a closed ticket's flag is history, not something for the user
    if t.flag_reason and t.flag_reason.startswith(FLAG_SPEND_CAP):
        line += (
            f"\n         WAITING: spend approval ({t.flag_reason}); run `fman approve-spend {t.id}`"
        )
    elif t.flag_reason:
        line += f"\n         FLAGGED: {t.flag_reason}"
    note = spend.approval_note(t.id) if spend is not None else None
    if note:  # #82: a paused or cut-short ticket's carried approval: what it still allows
        line += f"\n         SPEND: {note} (carried to the next attempt)"
    blockers = (waits or {}).get(t.id)
    if blockers:
        held = ", ".join(f"#{b}" for b in blockers)
        line += f"\n         WAITING: on files held by ticket(s) {held}"
        line += _release_hint(blockers, store)
    chats = (chat_waits or {}).get(t.id)
    if chats:
        line += f"\n         WAITING: on files held by {_chat_holders(chats)}"
        line += " (released on /pr, /discard or when the session ends)"
    for why in _waits(t, attempts, store, open_pr_cap):
        line += f"\n         WAITING: {why}"
    overlap = (overlaps or {}).get(t.id)
    if overlap:
        line += f"\n         OVERLAPS: {overlap}"
    if store is not None:
        line += recheck_text(store, t, attempts)
    pick = pair_pick_wait(store, pair) if pair is not None and store is not None else None
    if pick:
        line += f"\n         WAITING: {pick}"
    return line


def overlap_map(
    store: Store, tickets: Sequence[Ticket], live: dict[int, tuple[int, ...]]
) -> dict[int, str]:
    """#196: open ticket id -> ``ticket #3 (PR #12), ticket #5 (no PR yet) ...``: the
    open tickets it runs beside, recorded (``overlapped_with``) and ``live`` (ticket ->
    tickets holding files it wants; given in optimistic mode), on both sides."""
    by_id = {t.id: t for t in tickets}
    open_ids = {t.id for t in tickets if t.column not in ("done", "dropped")}
    beside: dict[int, set[int]] = {}
    for t in tickets:
        if t.id not in open_ids:
            continue
        for o in (*overlapped_with(store, t), *live.get(t.id, ())):
            if o in open_ids and o != t.id:
                beside.setdefault(t.id, set()).add(o)
                beside.setdefault(o, set()).add(t.id)
    out = {}
    for tid, others in beside.items():
        names = ", ".join(
            f"ticket #{o} (PR #{by_id[o].pr_number})"
            if by_id[o].pr_number is not None
            else f"ticket #{o} (no PR yet)"
            for o in sorted(others)
        )
        out[tid] = (
            f"{names} touch the same files (file_locks = optimistic); whichever merges "
            "second is rebased or re-checked"
        )
    return out


def overlap_lines(store: Store, optimistic: bool) -> list[str]:
    """#196: how often an allowed overlap led to a rebase attempt (the trade-off)."""
    tickets, rebases = overlap_counts(store)
    if not optimistic and not tickets:
        return []
    mode = "optimistic" if optimistic else "strict"
    return [
        f"File locks: {mode}; {tickets} ticket(s) ran beside another's files, "
        f"{rebases} rebase attempt(s) after an allowed overlap (on the strongest writer)"
    ]


def recheck_text(store: Store, t: Ticket, attempts: Sequence[Attempt]) -> str:
    """#194: the re-check lines of ``t`` (each starting with a newline), or ""."""
    out = ""
    pending = recheck_waiting(store, t, list(attempts))
    if pending is not None:
        out += (
            f"\n         RE-CHECK: on {t.base_branch} at {pending[:12]} "
            "(the base moved; checks re-run, no model call)"
        )
    failed = recheck_failed(store, t, list(attempts))
    if failed is not None:
        then = "a rebase attempt fixes it" if not t.flag_reason else "handed to you"
        out += f"\n         RE-CHECK FAILED: on {t.base_branch} at {failed[0][:12]}; {then}"
    return out


# --------------------------------------------------------------------- ab:pair (#34)


def pair_map(store: Store) -> dict[int, Pair]:
    """Every pair (any status) by both of its ticket ids; {} on a database from before
    migration 016."""
    try:
        pairs = store.list_pairs()
    except Exception:
        return {}
    out: dict[int, Pair] = {}
    for p in pairs:
        out[p.ticket_a] = p
        out[p.ticket_b] = p
    return out


def pair_side(pair: Pair, ticket_id: int) -> str:
    """``A`` or ``B``."""
    return "A" if ticket_id == pair.ticket_a else "B"


def _opponent_model(pair: Pair) -> str:
    from foreman_inator.experiments.pair import _model_of

    return _model_of(pair.opponent_variant)


def pair_model(pair: Pair, t: Ticket, attempts: Sequence[Attempt]) -> str | None:
    """The side's model: its latest attempt's; before one, side B's opponent."""
    if attempts:
        return attempts[-1].model
    if t.id == pair.ticket_b:
        return _opponent_model(pair)
    return None


def pair_tag(pair: Pair, t: Ticket, attempts: Sequence[Attempt]) -> str:
    """``pair #3 A · qwen3-coder`` (``, won`` / ``, lost`` once decided)."""
    model = pair_model(pair, t, attempts)
    tag = f"pair #{pair.id} {pair_side(pair, t.id)}" + (
        f" · {' '.join(model.split())}" if model else ""
    )
    if pair.status == "decided" and pair.winner_ticket_id is not None:
        tag += ", won" if pair.winner_ticket_id == t.id else ", lost"
    return tag


def pair_side_ready(store: Store, t: Ticket) -> bool:
    """The side's PR is waiting on you: in testing with a PR, the attempt over and past
    CI and the AI review (reviewed, or handed over with a flag). A spend pause is not."""
    if t.column != "testing" or t.pr_number is None:
        return False
    if (t.flag_reason or "").startswith(FLAG_SPEND_CAP):
        return False
    attempts = store.list_attempts(t.id)
    last = attempts[-1] if attempts else None
    if last is None or last.ended_at is None:
        return False
    return bool(t.flag_reason) or bool(store.list_reviews(attempt_id=last.id, shadow=False))


def pair_pick_wait(store: Store, pair: Pair) -> str | None:
    """``on your pick: merge #12 or #13`` once both sides of a running pair are ready."""
    if pair.status != "running":
        return None
    a, b = store.get_ticket(pair.ticket_a), store.get_ticket(pair.ticket_b)
    if not (pair_side_ready(store, a) and pair_side_ready(store, b)):
        return None
    return f"on your pick: merge #{a.pr_number} or #{b.pr_number}"


def _chat_holders(chats: Sequence[int]) -> str:
    """#71 decision 6: ``chat session 3`` or ``chat sessions 3, 4``."""
    ids = ", ".join(str(c) for c in chats)
    return f"chat session {ids}" if len(chats) == 1 else f"chat sessions {ids}"


def _release_hint(blockers: Sequence[int], store: Store | None) -> str:
    """#55: for a blocker that is flagged for the user, say what releases its files.
    #83: a blocker paused at a spend cap is waiting, not flagged: name the approve command."""
    if store is None:
        return ""
    hints = []
    for b in blockers:
        bt = store.get_ticket(b)
        if bt.flag_reason and bt.flag_reason.startswith(FLAG_SPEND_CAP):
            hints.append(f"#{b} waits for spend approval: run `fman approve-spend {b}`")
        elif bt.flag_reason:
            hints.append(f"#{b} is flagged: close or re-label issue {bt.repo}#{bt.issue_number}")
    return f" ({'; '.join(hints)})" if hints else ""


def _waits(
    t: Ticket, attempts: Sequence[Attempt], store: Store | None, open_pr_cap: int | None = None
) -> list[str]:
    """#44's needs-info wait, #41's CI wait and (with ``open_pr_cap``, the config's
    ``max_open_prs_per_repo``) #77's open-PR cap wait, from the store alone. A ``todo``
    ticket held on its dependencies (``tickets.depends``) shows one wait per dependency."""
    if store is None or t.flag_reason:
        return []
    if t.column == "todo" and t.depends_on:
        held = depends.check(store, t).waits
        if held:
            return list(held)
    if t.column == "todo" and store.get_cursor(t.repo, clarify_cursor(t.id)) == "asked":
        return ["needs-info: answer the question on the issue, or remove the label"]
    last = attempts[-1] if attempts else None
    if (
        t.column == "testing"
        and last is not None
        and last.tests_passed
        and last.outcome is None
        and last.ci_status is None
        and not store.list_reviews(attempt_id=last.id, shadow=False)
    ):
        return ["GitHub CI on the PR head"]
    if open_pr_cap is not None:
        held = open_pr_wait_text(store, t, open_pr_cap)
        if held is not None:
            return [held]
    return []


def render_status(
    store: Store,
    *,
    closed_limit: int = 5,
    config: Config | None = None,
    ollama_host: str | None = None,
    ollama_transport: httpx.BaseTransport | None = None,
    plugins: PluginSet | None = None,
) -> str:
    """Tickets by column with their current attempt, flags, waits and PR numbers; with
    ``config``, the cloud spend line last. With ``ollama_host`` (see ``local_ollama_host``)
    the Ollama line, asked over ``ollama_transport`` (tests); with ``plugins``, the plugin
    lines. Both are off by default, so no caller asks Ollama by accident."""
    tickets = store.list_tickets()
    locks = Locks(store)
    waiters = [w for repo in sorted({t.repo for t in tickets}) for w in locks.waiting(repo)]
    optimistic = getattr(config, "file_locks", "strict") == "optimistic"  # #196
    waits = {w.ticket_id: w.blockers for w in waiters}  # () when only a chat holds the files
    overlaps = overlap_map(store, tickets, waits if optimistic else {})
    if optimistic:  # tickets do not wait on tickets; a chat's lock still holds one
        waits = {w.ticket_id: () for w in waiters if w.chats}
    chat_waits = {w.ticket_id: w.chats for w in waiters if w.chats}
    budget = config.attempt_budget_for if config is not None else None
    models = config.models if config is not None else ()
    plans = frozenset(m.name for m in models if m.plan_usd_month is not None)
    efforts = {m.name: m.reasoning_effort for m in models if m.reasoning_effort}  # GH #207
    cap = int(config.max_open_prs_per_repo) if config is not None else None
    spend = Spend(store, config) if config is not None else None
    pairs = pair_map(store)
    by_col: dict[str, list[Ticket]] = {c: [] for c in COLUMNS}
    for t in tickets:
        by_col[t.column].append(t)
    out: list[str] = []
    for col in COLUMNS:
        items = by_col[col]
        shown = items
        if col in ("done", "dropped") and closed_limit >= 0:
            shown = items[-closed_limit:] if closed_limit else []
        header = f"{_TITLES[col]} ({len(items)})"
        if len(shown) < len(items):
            header += f", latest {len(shown)}"
        out.append(header)
        out.extend(
            _line(
                t,
                store.list_attempts(t.id),
                waits,
                store,
                budget,
                cap,
                chat_waits,
                spend,
                pairs,
                plans,
                overlaps,
                efforts,
            )
            for t in shown
        )
        if not items:
            out.append("  (none)")
        out.append("")
    flagged = sum(
        1
        for t in tickets
        if t.flag_reason
        and t.column not in ("done", "dropped")
        and not t.flag_reason.startswith(FLAG_SPEND_CAP)
    )
    waiting = sum(
        1
        for t in tickets
        if t.column not in ("done", "dropped")
        and (
            t.id in waits
            or (t.flag_reason or "").startswith(FLAG_SPEND_CAP)
            or _waits(t, store.list_attempts(t.id), store, cap)
            or (t.id in pairs and pair_pick_wait(store, pairs[t.id]))
        )
    )
    out.append(f"{len(tickets)} ticket(s), {flagged} flagged for you, {waiting} waiting.")
    out.extend(_champion_lines(store))
    out.extend(profile_lines(store, sorted({t.repo for t in tickets})))
    out.extend(local_only_lines(store))
    out.extend(overlap_lines(store, optimistic))
    if config is not None and spend is not None:
        out.append(repos_line(config))
        out.append(spend.summary().status_line())  # wave 21: with the chat figure
        line = sandbox.describe(
            config.sandbox, dict(config.sandbox_network), dict(config.sandbox_install)
        )  # type: ignore[arg-type]
        out.append(f"!!! {line} !!!" if config.sandbox == "off" else line)
    if ollama_host is not None:
        out.append(ollama_line(ollama_host, transport=ollama_transport))
    if plugins is not None:
        out.extend(plugin_status_lines(plugins))
    return "\n".join(out)


def local_ollama_host(config: Config) -> str | None:
    """#35: the base URL of the first local model in ``config`` (its Ollama), else the
    ``classifier_model``'s, or None (then there is no Ollama to ask)."""
    for m in config.models:
        if m.kind == "local":
            return m.base_url
    clf = config.classifier()
    return clf.base_url if clf is not None else None


def ollama_line(host: str, *, transport: httpx.BaseTransport | None = None) -> str:
    """#35: ``Ollama: 2 loaded (21.3 GB): a, b``, ``Ollama: slow (no reply ... in 5s)``
    (it took the connection but did not answer in time: busy, not down) or ``Ollama:
    unreachable (reason)``. Neither is ever shown as zero models."""
    got = loaded_models(host, transport=transport, timeout=STATUS_TIMEOUT_SECONDS)
    if isinstance(got, Unreachable):
        return f"Ollama: {'slow' if got.slow else 'unreachable'} ({got.reason})"
    gb = sum(m.size for m in got) / 1e9
    line = f"Ollama: {len(got)} loaded ({gb:.1f} GB)"
    if got:
        line += ": " + ", ".join(m.name for m in got)
    return line


def repos_line(config: Config) -> str:
    """#56: how many repos the worker polls, loudly when more than the warning threshold."""
    from foreman_inator.config import REPOS_WARN_THRESHOLD, listing_requests_per_hour

    n = len(config.repos)
    line = f"Repos: {n} in config.toml (`fman repo list`)"
    if n > REPOS_WARN_THRESHOLD:
        per_hour = listing_requests_per_hour(n, config.poll_interval_seconds)
        line += f": about {per_hour:,} GitHub requests an hour; `fman repo remove` trims it"
    return line + "."


def _champion_lines(store: Store) -> list[str]:
    """#24: the champion per role, with the "PROMPT CHANGED ... (not promoted)" line when a
    champion's prompt file was edited since it was promoted; running experiments."""
    try:
        lines = [f"Champion {line}" for line in variants.status_lines(store)]
        running = store.list_experiments(status="running")
    except Exception as exc:  # an old database without the wave 8 tables
        return [f"(champions unavailable: {type(exc).__name__})"]
    if running:
        lines.append(f"Experiments running: {len(running)} (`fman experiment status` for details)")
    return lines


def profile_lines(store: Store, repos: Sequence[str]) -> list[str]:
    """#51: ``Profile me/toy: prototype (writer fast, review off)`` for each repo (of
    ``repos``, plus every repo with a stored profile) whose profile is not ``default``."""
    try:
        stored = [
            r["repo"]
            for r in store.query(
                "SELECT repo FROM repo_settings"
                " WHERE writer_mode IS NOT NULL OR review_mode IS NOT NULL"
            )
        ]
    except Exception:  # a database from before migration 008
        return []
    lines = []
    for repo in sorted(set(repos) | set(stored)):
        p = prof.profile_of(store.get_repo_settings(repo))
        if p != prof.DEFAULT:
            lines.append(f"Profile {repo}: {prof.describe(p)}")
    return lines


def local_only_lines(store: Store) -> list[str]:
    """#49: ``Local only (cloud = false): me/secret, me/other`` when any repo is."""
    try:
        repos = sorted(store.local_only_repos())
    except Exception:  # a database from before migration 010
        return []
    if not repos:
        return []
    return [f"Local only (cloud = false, `fman repo set-cloud`): {', '.join(repos)}"]


def set_profile(
    store: Store,
    repo: str,
    preset: str | None = None,
    *,
    writer: str | None = None,
    review: str | None = None,
) -> prof.Profile:
    """``fman repo set-profile <repo> [<preset>] [--writer W] [--review R]``: save the
    repo's profile and return it. ``ProfileError`` (an unknown preset or mode) names the
    valid ones; nothing is saved then. Takes effect on the worker's next decision."""
    current = prof.profile_of(store.get_repo_settings(repo))
    p = prof.resolve(preset, writer=writer, review=review, current=current)
    store.set_profile(repo, p.writer, p.review)
    return p


def set_verify_command(store: Store, repo: str, command: str | None) -> list[int]:
    """Save ``repo``'s verify command (None clears it) and unflag the open tickets that
    were waiting for one. Returns their ids."""
    cleared: list[int] = []
    with store.transaction():
        store.set_verify_command(repo, command.strip() if command else None)
        if command and command.strip():
            for t in store.list_tickets(column=("todo", "in_progress", "testing"), repo=repo):
                if t.flag_reason and t.flag_reason.startswith(FLAG_NO_VERIFY):
                    store.clear_flag(t.id)
                    cleared.append(t.id)
    return cleared


__all__ = [
    "local_ollama_host",
    "local_only_lines",
    "ollama_line",
    "pair_map",
    "pair_model",
    "pair_pick_wait",
    "pair_side",
    "pair_side_ready",
    "pair_tag",
    "profile_lines",
    "render_status",
    "repos_line",
    "set_profile",
    "set_verify_command",
]
