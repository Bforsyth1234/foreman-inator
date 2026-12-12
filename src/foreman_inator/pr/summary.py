"""The one-line summary comment posted on the issue when a ticket closes (todo #20).

SPEC "Metrics view": "When an issue closes, it also posts a one-line summary comment on
the issue: model, attempts, kickbacks and cost." The line also gives the tier, the
starting tier when the ticket was escalated, and the time from label to merge.

The comment is counts, model names and money only. It never carries reasoning, file
contents, verify output, prompts or kickback notes: traces stay on the Mac (7c).

``summary_line`` is pure. ``post_summary`` reads the store and posts through the
``GitHubAPI``; it is idempotent: before posting it lists the issue's comments and skips
the post when one written by the bot already carries this ticket's marker
``<!-- foreman-inator:summary ticket=<id> -->``. A re-labelled issue gets a new ticket id,
so it gets its own summary.

ab:pair (#34, GH #16, wave 23): for a side of a pair, ``post_summary`` adds the pair
total, both sides' spend (``experiments.pair.ticket_cost``: attempts plus non-shadow
reviews), right after the ticket's own cost: ``pair total $1.20 (both sides)``. The
loser's spend is part of what the merged change cost. Unpaired lines are unchanged.

#172 (part 4 of 5 of #166): the cost is what the ticket really cost, by the #169
pricing (``plan_quota.PlanQuota.prices``): a plan call at its share of its plan's
monthly fee, a metered call as recorded, the list price beside them for reference:
``cost $5.18, 150 credits (plan, estimated), $1.58 at list price``. ``post_summary``
needs the configured models for it (``models=``); without them, or with a plan call
that cannot be priced, the cost is as recorded (``format_spend``), as before.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from foreman_inator.config import AttemptBudget, attempt_budget_of
from foreman_inator.db.store import Attempt, Kickback, PlanSpend, Review, Store, Ticket
from foreman_inator.github.client import Comment, GitHubAPI
from foreman_inator.pr.publisher import (
    format_cost,
    format_credits,
    format_spend,
    plan_paid_usd,
)

if TYPE_CHECKING:
    from foreman_inator.config import ModelEndpoint
    from foreman_inator.plan_quota import Cost

#: ``format_spend``'s separator inside the summary line, whose parts are joined by " · ".
_SPEND_SEP = ", "

SUMMARY_PREFIX = "foreman-inator summary:"


def summary_marker(ticket_id: int) -> str:
    """Hidden marker that identifies this ticket's summary comment."""
    return f"<!-- foreman-inator:summary ticket={int(ticket_id)} -->"


def format_duration(seconds: float | None) -> str:
    """``45s``, ``12m``, ``2h 5m``, ``3d 4h``; ``unknown`` for None."""
    if seconds is None:
        return "unknown"
    s = max(0, int(round(seconds)))
    if s < 60:
        return f"{s}s"
    m, _ = divmod(s, 60)
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m}m" if m else f"{h}h"
    d, h = divmod(h, 24)
    return f"{d}d {h}h" if h else f"{d}d"


def _name(value: str) -> str:
    """A model name made safe for one markdown line (no newlines, no marker forgery)."""
    text = " ".join(str(value).split())
    return text.replace("<!--", "").replace("-->", "").replace("`", "'")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def summary_line(
    ticket: Ticket,
    attempts: Sequence[Attempt],
    reviews: Sequence[Review],
    kickbacks: Sequence[Kickback],
    *,
    now: datetime | None = None,
    attempt_budget_usd: AttemptBudget = None,
    pair_total_usd: float | None = None,
    plan: PlanSpend | None = None,
    attempt_plans: Mapping[int, PlanSpend] | None = None,
    pair_plan: PlanSpend | None = None,
    priced: Cost | None = None,
) -> str:
    """One line: who solved it, attempts, kickbacks, cost and time.

    * model / tier: the accepted attempt's (``ticket.accepted_attempt_id``); if none is
      set, the last attempt's, said as "last tried".
    * attempts: every attempt except ``superseded`` ones (runs interrupted by a crash or
      restart and re-run, not separate tries).
    * kickbacks: all of the ticket's kickbacks, split into yours and the AI reviewer's.
    * cost: every attempt plus every non-shadow review (shadow reviews are experiment
      spend). With ``priced`` (#172, ``priced_cost``: the ticket's ledger rows by the #169
      pricing) and every plan call priced, it is ``_cost_part``'s real cost: ``cost
      $5.18, 150 credits (plan, estimated), $1.58 at list price``. Otherwise the figure
      as recorded, formatted like the PR body. With ``attempt_budget_usd`` (#58: one
      amount, or a lookup by model name such as ``Config.attempt_budget_for``) it adds
      the most one attempt spent against the limit of that attempt's model, and how many
      attempts stopped at their budget (``end_reason`` ``budget``) whenever any did.
    * pair total (``pair_total_usd``, #34): both sides' spend when the ticket is a side
      of an ``ab:pair``.
    * flat-fee plan calls: ``plan`` (the ticket's, ``Store.ticket_plan_spend``) and
      ``pair_plan`` (both sides') turn those costs into plan credits plus list price
      (``format_spend``): ``cost 165 credits (plan), $0.85 at list price`` or ``cost
      $0.05 paid, 165 credits (plan, $0.85 at list price)``. ``attempt_plans`` (attempt
      id -> its writer's plan calls) makes the per-attempt maximum count money paid only,
      since plan calls skip the attempt budget; it is left out when every attempt ran on
      a plan.
    * time: ``created_at`` → ``done_at`` (or ``now`` while ``done_at`` is not set yet).
    """
    ordered = sorted(attempts, key=lambda a: a.id)
    accepted = next((a for a in ordered if a.id == ticket.accepted_attempt_id), None)
    tries = [a for a in ordered if a.outcome != "superseded"]
    parts: list[str] = []
    if accepted is not None:
        who = f"solved by {_name(accepted.model)} (tier {accepted.tier})"
        first = tries[0] if tries else accepted
        if first.tier != accepted.tier:
            who += f", started on tier {first.tier}"
        parts.append(who)
    elif ordered:
        last = ordered[-1]
        parts.append(f"last tried {_name(last.model)} (tier {last.tier})")
    else:
        parts.append("no attempts")
    parts.append(_plural(len(tries), "attempt"))
    user = sum(1 for k in kickbacks if k.by == "user")
    ai = sum(1 for k in kickbacks if k.by == "reviewer")
    kb = _plural(user + ai, "kickback")
    if user or ai:
        kb += f" ({user} yours, {ai} AI reviewer)"
    parts.append(kb)
    cost = sum(a.cost_usd for a in attempts) + sum(r.cost_usd for r in reviews if not r.shadow)
    parts.append(f"cost {_cost_part(cost, plan, priced)}")
    if pair_total_usd is not None:
        pair = format_spend(pair_total_usd, pair_plan, sep=_SPEND_SEP)
        parts.append(f"pair total {pair} (both sides)")
    budget = _attempt_budget_part(tries, attempt_budget_usd, attempt_plans or {})
    if budget:
        parts.append(budget)
    end = ticket.done_at or now
    if end is not None:
        secs = (end - ticket.created_at).total_seconds()
        parts.append(f"{format_duration(secs)} from label to merge")
    return f"{SUMMARY_PREFIX} " + " · ".join(parts)


def _cost_part(cost: float, plan: PlanSpend | None, priced: Cost | None) -> str:
    """The cost figure (#172). With ``priced`` and every plan call priced, what the
    ticket really cost: ``$5.18, 150 credits (plan, estimated), $1.58 at list price``,
    with the plan calls' credits (an estimate: the plan meters them) and the list price
    for reference. Without (no models to price by, no plan call, or a plan call that
    cannot be priced) ``format_spend`` on the recorded cost, which never shows a plan
    call as money paid: ``$0.63``, ``165 credits (plan), $0.85 at list price``."""
    if priced is None or not priced.plan_calls or priced.unpriced:
        return format_spend(cost, plan, sep=_SPEND_SEP)
    credits = format_credits(PlanSpend(credits=priced.credits, calls=priced.plan_calls))
    total, listed = format_cost(priced.usd), format_cost(priced.list_usd)
    return f"{total}, {credits} (plan, estimated), {listed} at list price"


def _attempt_budget_part(
    tries: Sequence[Attempt], budget: AttemptBudget, plans: Mapping[int, PlanSpend]
) -> str:
    """``max $0.42 per attempt of $1.50 limit``, ``1 stopped at its budget`` (#58). The
    maximum is money paid: attempts that ran only on a flat-fee plan are left out (their
    calls skip the USD budget), and with none left so is the maximum. The limit is that
    of the attempt with the maximum (a model can have its own budget)."""
    bits: list[str] = []
    metered = [
        (plan_paid_usd(a.cost_usd, plans.get(a.id)), a)
        for a in tries
        if a.id not in plans or plan_paid_usd(a.cost_usd, plans[a.id]) > 1e-6
    ]
    if budget is not None and metered:
        top, at = max(metered, key=lambda pair: pair[0])
        limit = attempt_budget_of(budget, at.model)
        bits.append(f"max {format_cost(top)} per attempt of {format_cost(limit or 0.0)} limit")
    stopped = sum(1 for a in tries if getattr(a, "end_reason", None) == "budget")
    if stopped:
        bits.append(f"{stopped} stopped at the attempt budget")
    return ", ".join(bits)


def summary_comment(
    ticket: Ticket,
    attempts: Sequence[Attempt],
    reviews: Sequence[Review],
    kickbacks: Sequence[Kickback],
    *,
    now: datetime | None = None,
    attempt_budget_usd: AttemptBudget = None,
    pair_total_usd: float | None = None,
    plan: PlanSpend | None = None,
    attempt_plans: Mapping[int, PlanSpend] | None = None,
    pair_plan: PlanSpend | None = None,
    priced: Cost | None = None,
) -> str:
    """The comment body: the hidden marker, then the one visible line."""
    line = summary_line(
        ticket,
        attempts,
        reviews,
        kickbacks,
        now=now,
        attempt_budget_usd=attempt_budget_usd,
        pair_total_usd=pair_total_usd,
        plan=plan,
        attempt_plans=attempt_plans,
        pair_plan=pair_plan,
        priced=priced,
    )
    return f"{summary_marker(ticket.id)}\n{line}"


@dataclass(frozen=True)
class SummaryResult:
    posted: bool  # False when an earlier summary for this ticket was found
    comment: Comment | None  # the new or the existing comment
    body: str


def find_summary(api: GitHubAPI, ticket: Ticket) -> Comment | None:
    """The bot's existing summary comment for this ticket, if any."""
    marker = summary_marker(ticket.id)
    bot = api.bot_login()
    for c in api.list_issue_comments(ticket.repo, ticket.issue_number):
        if c.author == bot and marker in c.body:
            return c
    return None


def pair_total(store: Store, ticket_id: int) -> float | None:
    """Both sides' spend when the ticket is a side of a pair, else None (also on a
    database from before migration 016)."""
    try:
        pair = store.pair_for_ticket(ticket_id)
    except Exception:
        return None
    if pair is None:
        return None
    from foreman_inator.experiments.pair import ticket_cost

    return ticket_cost(store, pair.ticket_a) + ticket_cost(store, pair.ticket_b)


def pair_plan(store: Store, ticket_id: int) -> PlanSpend | None:
    """Both sides' flat-fee plan calls when the ticket is a side of a pair (the plan part
    of ``pair_total``), else None."""
    try:
        pair = store.pair_for_ticket(ticket_id)
    except Exception:
        return None
    if pair is None:
        return None
    plans = store.ticket_plan_spend([pair.ticket_a, pair.ticket_b])
    a, b = plans.get(pair.ticket_a), plans.get(pair.ticket_b)
    if a is None or b is None:
        return a or b
    return a + b


def priced_cost(
    store: Store,
    ticket: Ticket,
    models: Sequence[ModelEndpoint] = (),
    *,
    now: datetime | None = None,
) -> Cost | None:
    """#172: what the ticket's live calls really cost, its ledger rows by the #169
    pricing (``PlanQuota.prices``): a plan call at its share of its plan's monthly fee,
    a metered call as recorded; ``Cost.list_usd`` is the same calls at list price. The
    calendar is the system zone's, as ``Spend``'s when it is given no ``tz``. None
    without ``models`` (a plan's fee is its model's ``plan_usd_month``). A plan call
    that cannot be priced (no credits recorded, or its model no longer configured) is
    kept at list price and flagged, ``Cost.unpriced``."""
    if not models:
        return None
    from foreman_inator.plan_quota import PlanQuota

    entries = [e for e in store.spend_entries(since=ticket.created_at) if e.ticket_id == ticket.id]
    return PlanQuota(store, models).prices(entries, now=now or store.now()).tickets.get(ticket.id)


def post_summary(
    api: GitHubAPI,
    store: Store,
    ticket_id: int,
    *,
    attempt_budget_usd: AttemptBudget = None,
    models: Sequence[ModelEndpoint] = (),
) -> SummaryResult:
    """Post the ticket's summary on its issue once; a retry finds it and does not repost.

    Reads the store when called, so call it after the accept is recorded (the worker's
    deferred GitHub write runs after the event's transaction commits).

    ``models`` (the configured ones, ``Config.models``) prices the ticket's plan calls at
    what they really cost (#172); without them the cost line is as recorded.
    """
    ticket = store.get_ticket(ticket_id)
    attempts = store.list_attempts(ticket.id)
    now = store.now()
    body = summary_comment(
        ticket,
        attempts,
        store.list_reviews(ticket_id=ticket.id, shadow=False),
        store.list_kickbacks(ticket_id=ticket.id),
        now=now,
        attempt_budget_usd=attempt_budget_usd,
        pair_total_usd=pair_total(store, ticket.id),
        plan=store.ticket_plan_spend([ticket.id]).get(ticket.id),
        attempt_plans=store.attempt_plan_spend(a.id for a in attempts),
        pair_plan=pair_plan(store, ticket.id),
        priced=priced_cost(store, ticket, models, now=now),
    )
    existing = find_summary(api, ticket)
    if existing is not None:
        return SummaryResult(posted=False, comment=existing, body=existing.body)
    comment = api.post_comment(ticket.repo, ticket.issue_number, body)
    return SummaryResult(posted=True, comment=comment, body=body)


__all__ = [
    "SUMMARY_PREFIX",
    "SummaryResult",
    "find_summary",
    "format_duration",
    "pair_plan",
    "pair_total",
    "post_summary",
    "priced_cost",
    "summary_comment",
    "summary_line",
    "summary_marker",
]
