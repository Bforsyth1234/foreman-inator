"""GLM Coding Plan quota (#85): estimated credits and pauses at z.ai's quota errors.

z.ai has no API for a plan's remaining quota (the dashboard shows it), so this module
works from what the worker itself sees:

* **Credits.** The proxy estimates each plan call's credits from its token counts
  (``proxy.pricing.plan_credits``) and ``Spend`` stores them on the call's ``plan = 1``
  ledger row (migration 014). ``usage`` sums them over the last 5 hours and the last 7
  days. Both are estimates: z.ai's 5-hour window starts at the first call after a reset
  and its weekly window at purchase, not on rolling local windows, and calls made
  outside this worker (another machine, the z.ai chat) are not seen.
* **Pauses.** A 429 quota error (``proxy.zai_quota``) pauses the plan's account until the
  reset time it names (or ``FALLBACK_RETRY`` from now when it names none; an expired
  plan until the user says it is renewed). The pause is kept in the store's
  ``poll_cursors`` table (repo ``""``, name ``plan_pause:<account>``) so a restart keeps
  it.
* **Prices** (#169). A plan call is written to the ledger at list price, but what it
  really cost is its credits' share of the subscription's monthly fee
  (``PlanQuota.prices``): the fee over every credit the subscription used in the call's
  calendar month, to compare with the allowance rate (the fee over the month's credit
  allowance, ``PlanMonth``).

One account is one API key (``api_key_ref``, else the base URL; ``config.plan_account``):
every model on it shares the plan's quota, so credits are summed and a pause covers them all.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING

from foreman_inator.config import plan_account
from foreman_inator.proxy.pricing import PLAN_LIMITS, amortised_usd, plan_allowance
from foreman_inator.proxy.zai_quota import FALLBACK_RETRY, QuotaHit, plausible_reset

if TYPE_CHECKING:
    from collections.abc import Iterable

    from foreman_inator.config import ModelEndpoint
    from foreman_inator.db.rows import SpendEntry
    from foreman_inator.db.store import Store

FIVE_HOURS = timedelta(hours=5)
WEEK = timedelta(days=7)
_CURSOR_REPO = ""  # poll_cursors rows not tied to a repo


#: The plan account a model's calls count against: the one "same subscription" rule.
account_of = plan_account


@dataclass(frozen=True)
class PlanPause:
    account: str
    code: int
    kind: str  # zai_quota.QuotaKind
    until: datetime | None  # UTC; None: until the user renews (code 1309)
    message: str


@dataclass(frozen=True)
class PlanCredits:
    """One plan account's estimated credits against its limits, for `fman status`."""

    models: tuple[str, ...]
    tier: str
    used_5h: float
    limit_5h: int
    used_week: float
    limit_week: int
    paused: PlanPause | None = None


@dataclass(frozen=True)
class PlanMonth:
    """#169: one subscription's plan in one calendar month, what its calls are priced
    against. ``credits`` is the whole month's, whatever range the priced calls come
    from, so a call's share of the fee does not depend on the range it is shown in; in
    the current month (``partial``) it is the credits used so far."""

    account: str
    models: tuple[str, ...]
    fee_usd: float  # the first model's, as ``spend.PlanUse`` shows it
    start: datetime  # UTC [start, end) of the calendar month
    end: datetime
    credits: float
    partial: bool  # the month is not over yet
    #: The monthly credit allowance: the tier's weekly limit over the month's days
    #: (``pricing.plan_allowance``); None when the models have no ``plan_tier``.
    allowance_credits: float | None

    @property
    def unused(self) -> bool:
        """No plan credits that month: none of the fee was used (no call has a share)."""
        return self.credits <= 0

    @property
    def amortised_rate(self) -> float | None:
        """USD per credit: the fee over the credits used (None: the fee is unused)."""
        return None if self.unused else self.fee_usd / self.credits

    @property
    def allowance_rate(self) -> float | None:
        """USD per credit had the whole allowance been used: the fee over the allowance
        (None: no tier). A month used past its allowance amortises below it."""
        if self.allowance_credits is None:
            return None
        return self.fee_usd / self.allowance_credits


@dataclass(frozen=True)
class CallPrice:
    """#169: what one ledger row cost in real dollars. ``usd`` is a metered call's
    recorded cost, or a plan call's share of its month's fee (``month``). ``unpriced``:
    a plan call that cannot be priced, so it keeps its list price rather than a guess:
    no credits were recorded (a row from before migration 014, a plan model without
    credit multipliers), or its model is no longer a configured plan model."""

    entry: SpendEntry
    usd: float
    month: PlanMonth | None = None
    unpriced: bool = False

    @property
    def cost(self) -> Cost:
        """This one call as a ``Cost``, to sum with others."""
        e = self.entry
        return Cost(
            usd=self.usd,
            list_usd=e.cost_usd,
            credits=e.credits or 0.0,
            calls=1,
            plan_calls=int(e.plan),
            unpriced=int(self.unpriced),
            months=(self.month,) if self.month is not None else (),
        )


@dataclass(frozen=True)
class Cost:
    """#169: what some calls cost in real dollars (``CallPrice.cost`` summed). ``usd`` is
    the metered calls' cost plus the plan calls' share of their fees; ``list_usd`` is
    the same calls as recorded (plan calls at list price)."""

    usd: float = 0.0
    list_usd: float = 0.0
    credits: float = 0.0  # the plan calls' recorded credits
    calls: int = 0
    plan_calls: int = 0
    unpriced: int = 0  # plan calls kept at list price (``CallPrice.unpriced``)
    months: tuple[PlanMonth, ...] = ()  # the plan months the plan calls were charged to

    @property
    def partial(self) -> bool:
        """A plan call's month is not over: its share is of the credits used so far."""
        return any(m.partial for m in self.months)

    def __add__(self, other: Cost) -> Cost:
        return Cost(
            self.usd + other.usd,
            self.list_usd + other.list_usd,
            self.credits + other.credits,
            self.calls + other.calls,
            self.plan_calls + other.plan_calls,
            self.unpriced + other.unpriced,
            self.months + tuple(m for m in other.months if m not in self.months),
        )


@dataclass(frozen=True)
class CallPrices:
    """#169: ``PlanQuota.prices``' result: the real-dollar price of some ledger rows."""

    calls: dict[int, CallPrice]  # per ledger row id
    months: tuple[PlanMonth, ...]  # each plan month a plan call is charged to
    #: Per ticket id, its live rows summed (shadow reviews are experiments spend, as in
    #: ``Store.ticket_plan_spend``); the rows priced, not the ticket's whole history.
    tickets: dict[int, Cost]


class PlanQuota:
    def __init__(self, store: Store, models: Iterable[ModelEndpoint], *, tz: tzinfo | None = None):
        self.store = store
        #: The calendar of ``prices``' months (None: the system zone, as ``Spend`` counts
        #: its months); ``Spend`` passes its own.
        self.tz = tz
        self.accounts: dict[str, list[ModelEndpoint]] = {}
        for m in models:
            if m.plan_usd_month is not None:
                self.accounts.setdefault(account_of(m), []).append(m)

    # ------------------------------------------------------------------ pauses

    def pause(self, ep: ModelEndpoint, hit: QuotaHit, now: datetime) -> PlanPause:
        until = plausible_reset(hit.resets_at, now)
        if until is None and hit.kind != "expired":
            until = now + FALLBACK_RETRY
        p = PlanPause(account_of(ep), hit.code, hit.kind, until, hit.message)
        value = {
            "code": p.code,
            "kind": p.kind,
            "until": until.isoformat() if until else None,
            "message": p.message,
        }
        self.store.set_cursor(_CURSOR_REPO, json.dumps(value), _key(p.account))
        return p

    def paused(self, ep_or_account: ModelEndpoint | str, now: datetime) -> PlanPause | None:
        """The account's pause, or None (an elapsed pause is cleared)."""
        account = ep_or_account if isinstance(ep_or_account, str) else account_of(ep_or_account)
        raw = self.store.get_cursor(_CURSOR_REPO, _key(account))
        if not raw:
            return None
        try:
            v = json.loads(raw)
        except ValueError:
            return None
        until = datetime.fromisoformat(v["until"]) if v.get("until") else None
        if until is not None and until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        if until is not None and until <= now:
            self.clear(account)
            return None
        return PlanPause(account, int(v["code"]), str(v["kind"]), until, str(v.get("message", "")))

    def clear(self, account: str) -> None:
        self.store.set_cursor(_CURSOR_REPO, "", _key(account))

    # ------------------------------------------------------------------ credits

    def usage(self, now: datetime) -> tuple[PlanCredits, ...]:
        """Each account that has a ``plan_tier``: credits in the last 5 h and 7 days."""
        out = []
        for account, models in self.accounts.items():
            tier = next((m.plan_tier for m in models if m.plan_tier), None)
            if tier is None:
                continue
            limit_5h, limit_week = PLAN_LIMITS[tier]
            names = tuple(m.name for m in models)
            used_5h = sum(self.store.plan_credits(n, since=now - FIVE_HOURS) for n in names)
            used_week = sum(self.store.plan_credits(n, since=now - WEEK) for n in names)
            out.append(
                PlanCredits(
                    names, tier, used_5h, limit_5h, used_week, limit_week, self.paused(account, now)
                )
            )
        return tuple(out)

    # ------------------------------------------------------------------ prices (#169)

    def prices(self, entries: Iterable[SpendEntry], *, now: datetime) -> CallPrices:
        """#169: what each of these ledger rows cost in real dollars. A metered call: its
        recorded cost. A plan call: ``pricing.amortised_usd``, its credits' share of its
        subscription's monthly fee over every credit the subscription used in the call's
        calendar month (``PlanMonth``). The month's credits are read whole, whatever
        range ``entries`` come from, so a ticket's cost does not depend on the range it
        is shown in; one fee per subscription, so the models on one account share it and
        their credits are summed. A plan call that cannot be priced keeps its list price,
        flagged (``CallPrice.unpriced``). ``now`` tells whether a month is still running
        (``PlanMonth.partial``)."""
        now = now if now.tzinfo else now.replace(tzinfo=UTC)
        plans = {m.name: models for models in self.accounts.values() for m in models}
        months: dict[tuple[str, datetime], PlanMonth] = {}
        calls: dict[int, CallPrice] = {}
        for e in entries:
            models = plans.get(e.model) if e.plan else None
            if models is None:  # metered, or a plan call whose model is not configured
                calls[e.id] = CallPrice(e, e.cost_usd, unpriced=e.plan)
                continue
            start, end, days = _month_window(e.created_at, self.tz)
            account = account_of(models[0])
            month = months.get((account, start))
            if month is None:
                month = months[(account, start)] = self._plan_month(models, start, end, days, now)
            usd = (
                e.cost_usd
                if e.credits is None
                else amortised_usd(month.fee_usd, e.credits, month.credits)
            )
            calls[e.id] = CallPrice(e, usd, month, unpriced=e.credits is None)
        order = {account: i for i, account in enumerate(self.accounts)}
        by_month = tuple(sorted(months.values(), key=lambda m: (order[m.account], m.start)))
        tickets: dict[int, Cost] = {}
        for c in calls.values():
            if c.entry.bucket == "live" and c.entry.ticket_id is not None:
                tickets[c.entry.ticket_id] = tickets.get(c.entry.ticket_id, Cost()) + c.cost
        return CallPrices(calls, by_month, tickets)

    def _plan_month(
        self, models: list[ModelEndpoint], start: datetime, end: datetime, days: int, now: datetime
    ) -> PlanMonth:
        """``PlanMonth`` of one account's ``models`` for the month ``[start, end)`` of
        ``days`` days: its credits are the whole month's, from the ledger."""
        names = [m.name for m in models]
        tier = next((m.plan_tier for m in models if m.plan_tier), None)  # as ``usage``
        return PlanMonth(
            account_of(models[0]),
            tuple(names),
            float(models[0].plan_usd_month or 0.0),
            start,
            end,
            self.store.plan_credits_of(names, since=start, until=end),
            end > now,
            None if tier is None else plan_allowance(PLAN_LIMITS[tier][1], days),
        )


def _month_window(at: datetime, tz: tzinfo | None) -> tuple[datetime, datetime, int]:
    """The calendar month holding ``at`` in ``tz`` (None: the system zone, as ``Spend``
    counts its months; a naive ``at`` is UTC): its UTC [start, end) and its days."""
    local = at if at.tzinfo else at.replace(tzinfo=UTC)
    local = local.astimezone() if tz is None else local.astimezone(tz)
    first = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = (first + timedelta(days=32)).replace(day=1)
    return first.astimezone(UTC), nxt.astimezone(UTC), (nxt.date() - first.date()).days


def _key(account: str) -> str:
    return f"plan_pause:{account}"


__all__ = [
    "FIVE_HOURS",
    "WEEK",
    "CallPrice",
    "CallPrices",
    "Cost",
    "PlanCredits",
    "PlanMonth",
    "PlanPause",
    "PlanQuota",
    "account_of",
]
