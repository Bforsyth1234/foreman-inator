"""GLM Coding Plan quota (#85): estimated credits and pauses at z.ai's quota errors.

z.ai has no API for a plan's remaining quota (the dashboard shows it), so this module
works from what the worker itself sees:

* **Credits.** The proxy estimates each plan call's credits from its token counts
  (``proxy.pricing.plan_credits``) and ``Spend`` stores them on the call's ``plan = 1``
  ledger row (migration 014). ``usage`` sums them over the plan's own two windows
  (#175): the week from one weekly reset to the next (``ModelEndpoint.plan_week_reset``;
  without it the last 7 days, rolling), and the 5-hour window that opens at the plan's
  first call after the last one ended (worked out from the ledger). Both are estimates:
  calls made outside this worker (another machine, the z.ai chat) are not seen, so
  z.ai's windows may have opened earlier.
* **Pauses.** A 429 quota error (``proxy.zai_quota``) pauses the plan's account until the
  reset time it names (or ``FALLBACK_RETRY`` from now when it names none; an expired
  plan until the user says it is renewed). The pause is kept in the store's
  ``poll_cursors`` table (repo ``""``, name ``plan_pause:<account>``) so a restart keeps
  it. The reset time also sets the end of the window it is for (#175), kept beside it.
* **Prices** (#169). A plan call is written to the ledger at list price, but what it
  really cost is its credits' share of the subscription's monthly fee
  (``PlanQuota.prices``): the fee over every credit the subscription used in the call's
  calendar month, to compare with the allowance rate (the fee over the month's credit
  allowance, ``PlanMonth``).
* **Purchases** (#205). One-off money paid for a plan on top of its fee (a limit reset)
  is kept in the store's ``plan_purchases`` table, by ``fman plan-purchase``. It adds
  to the plan's cost of the month it was paid in (``PlanMonth.cost_usd``, which the
  prices above amortise), never to the spend caps. With ``--reset`` it also lifts the
  pause and starts both windows afresh (``PlanQuota.reset``): the credits counted from
  then on are those of the calls made after it, as z.ai counts them.

One account is one API key (``api_key_ref``, else the base URL; ``config.plan_account``):
every model on it shares the plan's quota, so credits are summed and a pause covers them all.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING

from foreman_inator.config import plan_account
from foreman_inator.proxy.pricing import PLAN_LIMITS, amortised_usd, plan_allowance
from foreman_inator.proxy.zai_quota import FALLBACK_RETRY, QuotaHit, plausible_reset

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from typing import Any

    from foreman_inator.config import ModelEndpoint
    from foreman_inator.db.rows import SpendEntry
    from foreman_inator.db.store import Store

log = logging.getLogger(__name__)

FIVE_HOURS = timedelta(hours=5)
WEEK = timedelta(days=7)
#: #175: how far the weekly reset a quota error names may be from the configured
#: ``plan_week_reset`` before it replaces it (a minute read off z.ai's dashboard and
#: z.ai's own clock need not agree to the second).
ANCHOR_SLACK = timedelta(minutes=5)
_CURSOR_REPO = ""  # poll_cursors rows not tied to a repo

#: ``plan_week_reset``: ``Saturday 00:19 +08:00``, ``Sat 00:19 +0800``, ``saturday 0:19:00 +08:00``.
_WEEK_RESET = re.compile(
    r"(mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nes(?:day)?|s)?|thu(?:r(?:s(?:day)?)?)?"
    r"|fri(?:day)?|sat(?:ur(?:day)?)?|sun(?:day)?)"
    r"\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([+-]\d{2}:?\d{2})",
    re.IGNORECASE,
)
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")  # as ``datetime.weekday()``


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
    #: #175: when the open 5-hour window ends (UTC); None when none is open, so
    #: ``used_5h`` is 0 and the plan's next call starts one.
    resets_5h: datetime | None = None
    #: #175: when the plan's week ends (UTC); None when no weekly reset is known, so
    #: ``used_week`` covers the last 7 days.
    resets_week: datetime | None = None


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
    #: #205: one-off money paid for the plan in this month (``plan_purchases`` rows
    #: with ``purchased_at`` in it), and how many purchases that is.
    purchases_usd: float = 0.0
    purchases: int = 0

    @property
    def unused(self) -> bool:
        """No plan credits that month: none of the fee was used (no call has a share)."""
        return self.credits <= 0

    @property
    def cost_usd(self) -> float:
        """What the plan cost that month: the fee plus that month's purchases (#205)."""
        return self.fee_usd + self.purchases_usd

    @property
    def amortised_rate(self) -> float | None:
        """USD per credit: the cost over the credits used (None: the fee is unused)."""
        return None if self.unused else self.cost_usd / self.credits

    @property
    def allowance_rate(self) -> float | None:
        """USD per credit had the whole allowance been used: the cost over the allowance
        (None: no tier). A month used past its allowance amortises below it."""
        if self.allowance_credits is None:
            return None
        return self.cost_usd / self.allowance_credits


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
        reset = plausible_reset(hit.resets_at, now)
        until = reset if reset is not None or hit.kind == "expired" else now + FALLBACK_RETRY
        p = PlanPause(account_of(ep), hit.code, hit.kind, until, hit.message)
        value = {
            "code": p.code,
            "kind": p.kind,
            "until": until.isoformat() if until else None,
            "message": p.message,
        }
        self.store.set_cursor(_CURSOR_REPO, json.dumps(value), _key(p.account))
        if reset is not None:  # #175: it is also the end of the window the error is for
            self._fix_window(self.accounts.get(p.account) or [ep], hit.kind, reset, now)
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

    def reset(self, models: Sequence[ModelEndpoint], at: datetime) -> None:
        """#205: a limit reset was bought for the ``models``' account at ``at``
        (`fman plan-purchase --reset`). Lifts its pause and starts both its windows
        afresh there, so the credits counted against each are those of the calls made
        from ``at`` on, as z.ai now counts them: the 5-hour window open at ``at`` (a
        known one too) ends at ``at`` and a new one opens; the week starts at ``at``
        (``_week_span``) and ends at the plan's next weekly reset, or 7 days later
        without one. Nothing is sent to the provider."""
        account = account_of(models[0])
        at = _utc(at)
        state = self._learned(account)
        # Known windows before ``at`` stay (one open at ``at`` ends there); the rest go.
        kept = [(a, at if a < at < b else b) for a, b in self._fixed_windows(account) if a < at]
        windows = [*kept, (at, at + FIVE_HOURS)]
        state["five_hour"] = [[a.isoformat(), b.isoformat()] for a, b in windows]
        state["reset"] = at.isoformat()
        self.store.set_cursor(_CURSOR_REPO, json.dumps(state), _windows_key(account))
        self.clear(account)

    # ------------------------------------------------------------------ windows (#175)

    def _learned(self, account: str) -> dict[str, Any]:
        """What z.ai has said about the account's windows (``_fix_window``), kept in the
        store's ``poll_cursors`` table (repo ``""``, name ``plan_windows:<account>``)
        so a restart keeps it; a broken record counts as nothing said."""
        raw = self.store.get_cursor(_CURSOR_REPO, _windows_key(account))
        try:
            state = json.loads(raw) if raw else {}
        except ValueError:
            return {}
        return state if isinstance(state, dict) else {}

    def _fix_window(
        self, models: Sequence[ModelEndpoint], kind: str, reset: datetime, now: datetime
    ) -> None:
        """A quota error of ``kind`` names when the window it is for ends: ``reset``.
        A ``"weekly"`` one makes that the plan's weekly reset from then on, also when
        it is not the one configured (``plan_week_reset``): z.ai's time is the newer
        word, and the disagreement is logged. A ``"five_hour"`` one ends the 5-hour
        window open at ``now``, whose start the ledger gives when it has one."""
        account = account_of(models[0])
        state = self._learned(account)
        if kind == "weekly":
            configured = _configured_anchor(models)
            state["week"] = reset.isoformat()
            state["instead_of"] = configured.isoformat() if configured is not None else None
            if configured is not None and _apart(configured, reset) > ANCHOR_SLACK:
                log.warning(
                    "plan_quota: z.ai resets the week of %s at %s local, %s from the"
                    " configured plan_week_reset %r; the week is counted from z.ai's time",
                    ", ".join(m.name for m in models),
                    f"{reset.astimezone():%Y-%m-%d %H:%M}",
                    _apart(configured, reset),
                    next(m.plan_week_reset for m in models if m.plan_week_reset),
                )
        elif kind == "five_hour":
            if reset - now > FIVE_HOURS + ANCHOR_SLACK:
                return  # not the end of a window that is open now
            known = self._fixed_windows(account)
            calls = self._calls(models, now)
            open_now = _open_window(_five_hour_windows(calls, known), known, now)
            start = reset - FIVE_HOURS
            if open_now is not None and reset - open_now[0] <= FIVE_HOURS + ANCHOR_SLACK:
                start = open_now[0]
            state["five_hour"] = [
                [a.isoformat(), b.isoformat()] for a, b in known if now - WEEK < b <= start
            ] + [[start.isoformat(), reset.isoformat()]]
        else:
            return
        self.store.set_cursor(_CURSOR_REPO, json.dumps(state), _windows_key(account))

    def _fixed_windows(self, account: str) -> tuple[tuple[datetime, datetime], ...]:
        """The 5-hour windows z.ai has named (``_fix_window``), oldest first; one that
        could not be a 5-hour window, or that overlaps the one before it, is dropped."""
        out: list[tuple[datetime, datetime]] = []
        for item in self._learned(account).get("five_hour") or ():
            if isinstance(item, (list, tuple)) and len(item) == 2:
                start, end = _instant(item[0]), _instant(item[1])
                if (
                    start is not None
                    and end is not None
                    and start < end <= start + FIVE_HOURS + ANCHOR_SLACK
                    and (not out or start >= out[-1][1])
                ):
                    out.append((start, end))
        return tuple(out)

    def _calls(
        self, models: Sequence[ModelEndpoint], now: datetime
    ) -> list[tuple[datetime, float]]:
        """The ``models``' plan calls of the last week up to ``now``, oldest first, as
        ``(created_at, credits)``: the ledger the 5-hour windows are worked out from."""
        calls = self.store.plan_call_credits([m.name for m in models], since=now - WEEK)
        return [(at, c) for at, c in calls if _utc(at) <= now]

    def _week_span(
        self, account: str, models: Sequence[ModelEndpoint], now: datetime
    ) -> tuple[datetime, datetime] | None:
        """The plan's week holding ``now`` as UTC ``[start, end)``; None when no weekly
        reset is known, so the last 7 days are counted instead. z.ai's reset
        (``_fix_window``) stands while it replaces the setting it met; a
        ``plan_week_reset`` changed since then is the newer word. A bought reset
        (``reset``, #205) inside the week starts it there (its end stays the next weekly
        reset); with no weekly reset, the week is the 7 days from it."""
        configured = _configured_anchor(models)
        state = self._learned(account)
        learned = _instant(state.get("week"))
        if learned is not None and not _same(_instant(state.get("instead_of")), configured):
            learned = None
        if learned is not None and (
            configured is None or _apart(configured, learned) > ANCHOR_SLACK
        ):
            configured = learned
        reset = _instant(state.get("reset"))
        if configured is not None:
            start, end = week_window(configured, now)
            return (reset if reset is not None and start < reset <= now else start), end
        if reset is not None and reset <= now < reset + WEEK:
            return reset, reset + WEEK
        return None

    # ------------------------------------------------------------------ credits

    def usage(self, now: datetime) -> tuple[PlanCredits, ...]:
        """Each account that has a ``plan_tier``: its estimated credits in the plan's
        two windows (#175), each with when it ends. The 5-hour window is the one open
        at ``now`` (``resets_5h`` None: none is, so no credits); the week is the plan's
        (``_week_span``), from its last weekly reset or a bought one (#205), else the
        last 7 days (``resets_week`` None)."""
        now = _utc(now)
        out = []
        for account, models in self.accounts.items():
            tier = next((m.plan_tier for m in models if m.plan_tier), None)
            if tier is None:
                continue
            limit_5h, limit_week = PLAN_LIMITS[tier]
            calls = self._calls(models, now)
            known = self._fixed_windows(account)
            window = _open_window(_five_hour_windows(calls, known), known, now)
            week = self._week_span(account, models, now)
            out.append(
                PlanCredits(
                    tuple(m.name for m in models),
                    tier,
                    sum(c for at, c in calls if window is not None and at >= window[0]),
                    limit_5h,
                    sum(c for at, c in calls if week is None or at >= week[0]),
                    limit_week,
                    self.paused(account, now),
                    resets_5h=window[1] if window is not None else None,
                    resets_week=week[1] if week is not None else None,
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
        (``PlanMonth.partial``). The month's cost is its fee plus that month's
        purchases (#205, ``PlanMonth.cost_usd``): the calls add up to both."""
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
                else amortised_usd(month.cost_usd, e.credits, month.credits)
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
        ``days`` days: its credits are the whole month's, from the ledger; its
        purchases too (#205), from ``plan_purchases``."""
        names = [m.name for m in models]
        tier = next((m.plan_tier for m in models if m.plan_tier), None)  # as ``usage``
        bought = self.store.plan_purchases(account=account_of(models[0]), since=start, until=end)
        return PlanMonth(
            account_of(models[0]),
            tuple(names),
            float(models[0].plan_usd_month or 0.0),
            start,
            end,
            self.store.plan_credits_of(names, since=start, until=end),
            end > now,
            None if tier is None else plan_allowance(PLAN_LIMITS[tier][1], days),
            purchases_usd=sum(p.usd for p in bought),
            purchases=len(bought),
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


def _windows_key(account: str) -> str:
    return f"plan_windows:{account}"


# ------------------------------------------------------------------ the plan's week (#175)


def week_anchor(text: str | None) -> datetime | None:
    """A ``plan_week_reset`` setting as one instant (UTC) on the lattice of weekly
    resets it names: ``"Saturday 00:19 +08:00"`` (also ``"Sat 00:19 +0800"``,
    ``"saturday 0:19:00 +08:00"``) is the Saturday 00:19 UTC+8 of 2024's first week,
    and every seventh day before and after it is a reset too (``week_window``). None
    when ``text`` is not a weekday, a time and a UTC offset."""
    found = _WEEK_RESET.fullmatch(text.strip()) if isinstance(text, str) else None
    if found is None:
        return None
    day, hour, minute, second, offset = found.groups()
    try:
        return datetime(
            2024,
            1,
            1 + _WEEKDAYS.index(day[:3].lower()),  # 2024-01-01 was a Monday
            int(hour),
            int(minute),
            int(second or 0),
            tzinfo=_utc_offset(offset),
        ).astimezone(UTC)
    except ValueError:  # 25:00, 00:60, an offset of 24 hours
        return None


def week_window(anchor: datetime, now: datetime) -> tuple[datetime, datetime]:
    """The plan's week holding ``now``: from the latest instant on ``anchor``'s lattice
    (``week_anchor``) that is at or before ``now``, until the next one."""
    start = anchor + WEEK * ((_utc(now) - anchor) // WEEK)
    return start, start + WEEK


def _apart(a: datetime, b: datetime) -> timedelta:
    """How far ``a`` is from ``b`` around the week (at most 3.5 days): two weekly resets
    are compared by where in the week they fall."""
    d = (a - b) % WEEK
    return min(d, WEEK - d)


def _same(a: datetime | None, b: datetime | None) -> bool:
    """Whether two weekly resets (``week_anchor``) are the same one, to the slack."""
    if a is None or b is None:
        return a is b
    return _apart(a, b) <= ANCHOR_SLACK


def _utc_offset(text: str) -> timezone:
    """``"+08:00"`` or ``"-0500"`` as a ``timezone``."""
    minutes = int(text[1:3]) * 60 + int(text[-2:])
    return timezone(timedelta(minutes=-minutes if text[0] == "-" else minutes))


def _configured_anchor(models: Iterable[ModelEndpoint]) -> datetime | None:
    """The ``plan_week_reset`` the ``models`` of one plan set, if any (they agree:
    ``config`` validates it)."""
    for m in models:
        anchor = week_anchor(m.plan_week_reset)
        if anchor is not None:
            return anchor
    return None


def _utc(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _instant(value: Any) -> datetime | None:
    """A stored instant (``PlanQuota._fix_window``) as UTC; None without one, or
    when it cannot be read."""
    if not isinstance(value, str):
        return None
    try:
        return _utc(datetime.fromisoformat(value))
    except ValueError:
        return None


# ------------------------------------------------------------------ the plan's 5-hour window (#175)


def _five_hour_windows(
    calls: Sequence[tuple[datetime, float]], known: Sequence[tuple[datetime, datetime]] = ()
) -> list[tuple[datetime, datetime]]:
    """The plan's 5-hour windows in which the ledger ``calls`` fall, oldest first, as
    ``(start, end)``. From the ledger alone (z.ai's rule): a call made while no window
    is open starts one that ends 5 hours later. A window z.ai has named (``known``,
    from a quota error) stands as it is: a call inside it starts nothing, and a window
    the ledger had opened before it ends when it starts (``_give_way``)."""
    out: list[tuple[datetime, datetime]] = []
    for at, _ in calls:
        _give_way(out, known)
        if not out or at >= out[-1][1]:
            out.append(next((w for w in known if w[0] <= at < w[1]), None) or (at, at + FIVE_HOURS))
    _give_way(out, known)
    return out


def _give_way(
    out: list[tuple[datetime, datetime]], known: Sequence[tuple[datetime, datetime]]
) -> None:
    """Settle the last window of ``out`` against the first known one it meets: a window
    the ledger opened inside a known one is that known one, and one it opened before a
    known one starts ends there."""
    if not out:
        return
    start, end = out[-1]
    first = next((w for w in known if w[1] > start), None)
    if first is None or first[0] >= end:
        return
    out[-1] = first if first[0] <= start else (start, first[0])


def _open_window(
    windows: Iterable[tuple[datetime, datetime]],
    known: Iterable[tuple[datetime, datetime]],
    now: datetime,
) -> tuple[datetime, datetime] | None:
    """The 5-hour window open at ``now``, or None. A known one with no call of ours in
    it is not among the ledger's ``windows``, so ``known`` is looked at too."""
    return next((w for w in (*windows, *known) if w[0] <= now < w[1]), None)


__all__ = [
    "ANCHOR_SLACK",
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
    "week_anchor",
    "week_window",
]
