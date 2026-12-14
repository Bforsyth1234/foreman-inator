"""The local metrics page (todo #20, SPEC.md "Metrics view").

``create_app(store_path)`` is a Starlette app with:

* ``GET /``: one server-rendered HTML page: filter form (a plain GET form: model,
  repo, date range, trend bucket), the writer table (6 core metrics plus AI kickbacks
  per ticket, one row per writer model), the reviewer miss rate per reviewer model,
  writer + reviewer vs. strong writer alone, the two trend lines as inline SVG, and the
  latest closed tickets. No JavaScript, no external fonts, scripts or styles. With no
  local writer model configured (#167) the local-share line and the "Solved locally"
  headline part are left out.
* ``GET /api/metrics``: the same numbers as JSON (both come from ``queries.report``).

Each request opens its own ``Store(path, read_only=True)`` (the worker writes
concurrently in another process) and closes it. Everything from the database is
HTML-escaped (issue titles are untrusted GitHub text). Requests whose ``Host`` header is
not a loopback name are refused (DNS-rebinding guard), and ``serve`` / ``MetricsServer``
bind to loopback only (invariant 7c: the page is local only).

Wave 9 (#29): ``full_app`` (what ``fman metrics`` serves) mounts the trace view (#28,
``/traces``, with each ticket's stored explore decision), ``/failures`` (failure steps per
writer variant, ``reviewer_miss`` per reviewer variant, the unlabeled share) and
``/experiments`` (champions, running and ended experiments with their replay comparison
and live judgment). All read-only, escaped, no JavaScript, behind the same loopback guard.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import html
import ipaddress
import logging
import math
import socket
import sqlite3
import threading
import time
from bisect import bisect_left, insort
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import BaseRoute, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from foreman_inator.db.store import Store
from foreman_inator.metrics import queries as q
from foreman_inator.pr.publisher import PLAN_COST_NOTE, format_cost, format_spend, plan_paid_usd
from foreman_inator.pr.summary import format_duration
from foreman_inator.resources import snapshot as res

log = logging.getLogger("foreman_inator.metrics")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8642
NO_DATA = "no data"
#: #170: what the amortised cost of a flat-fee plan call means, and the notes that go
#: with it, said once wherever such a figure is shown (``_plan_notes``).
PLAN_COST_LEAD = (
    "A call on a flat-fee plan is counted at its share of the plan's monthly fee (its "
    "credits over all the credits the plan used that month). Its list price, what the "
    "same call would cost per token, is shown beside it, and so is the cost if the "
    "whole plan were used (the fee over the month's credit allowance)."
)
PLAN_COST_NOTES = (
    "This month's figures will fall as more of the plan is used.",
    "Credits are this app's own estimate, made from token counts.",
    "A month with no plan credits shows the fee as unused.",
)


def is_loopback(host: str) -> bool:
    host = host.strip("[]")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _host_name(header: str) -> str:
    header = header.strip()
    if header.startswith("["):  # [::1]:8642
        return header[1:].split("]", 1)[0]
    return header.rsplit(":", 1)[0] if header.count(":") == 1 else header


#: The path of the request being served, so ``render_page`` can mark the current nav link.
_CURRENT_PATH: contextvars.ContextVar[str] = contextvars.ContextVar("current_path", default="")


class LoopbackHostOnly:
    """Refuse requests whose Host header is not a loopback name (DNS rebinding)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            host = headers.get(b"host", b"").decode("latin-1")
            if not is_loopback(_host_name(host)):
                resp = PlainTextResponse("metrics are served to localhost only", 403)
                await resp(scope, receive, send)
                return
            _CURRENT_PATH.set(scope.get("path", ""))
        await self.app(scope, receive, send)


# --- request parsing ------------------------------------------------------------------


class BadRequest(ValueError):
    pass


def parse_filter(params: Any) -> tuple[q.MetricsFilter, str]:
    """Query string → (filter, bucket). Raises ``BadRequest`` on a bad value."""

    def text(name: str) -> str | None:
        v = (params.get(name) or "").strip()
        return v or None

    def day(name: str) -> date | None:
        v = text(name)
        if v is None:
            return None
        try:
            return date.fromisoformat(v)
        except ValueError:
            raise BadRequest(f"{name} must be a date like 2026-11-23") from None

    bucket = text("bucket") or "week"
    if bucket not in q.BUCKETS:
        raise BadRequest(f"bucket must be one of {', '.join(q.BUCKETS)}")
    try:
        filt = q.MetricsFilter(
            model=text("model"), repo=text("repo"), since=day("since"), until=day("until")
        )
    except ValueError as e:
        raise BadRequest(str(e)) from None
    return filt, bucket


def jsonable(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return jsonable(asdict(obj))
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [jsonable(v) for v in obj]
    if isinstance(obj, date):
        return obj.isoformat()
    return obj


# --- formatting -----------------------------------------------------------------------

e = html.escape


def fmt_rate(r: q.Rate) -> str:
    if r.value is None:
        return NO_DATA
    return f"{r.value * 100:.0f}% <small>({r.numerator}/{r.denominator})</small>"


def fmt_mean(m: q.Mean, *, unit: str = "") -> str:
    if m.value is None:
        return NO_DATA
    return f"{m.value:.2f}{unit} <small>({m.total:g} over {m.count})</small>"


def fmt_plan_secondary(p: q.PlanCost, per: int = 1) -> str:
    """#170: the figures beside an amortised plan cost, as plain text (callers escape
    it): the list price of the same calls and their cost had the whole plan been used,
    both per ``per`` accepted tickets. A figure whose plan calls could not be priced
    says it is at list price, and why."""
    if p.at_list_price:
        why = (
            "plan credits not recorded" if p.unrecorded == p.calls else "model no longer on a plan"
        )
        return f"at list price ({why})"
    out = f"list price {format_cost(p.list_usd / per)}"
    if p.whole_plan_usd is not None:
        out += f" · {format_cost(p.whole_plan_usd / per)} if the whole plan were used"
    if p.unpriced:
        out += f" · {p.unpriced} of {p.calls} plan calls at list price"
    return out


def fmt_cost(m: q.Mean) -> str:
    """A cost per accepted ticket, as recorded (plan calls at list price)."""
    if m.value is None:
        return NO_DATA
    return f"{e(format_cost(m.value))} <small>({m.count} accepted)</small>"


def fmt_plan_cost(m: q.Mean) -> str:
    """#170: a cost per accepted ticket with flat-fee plan calls behind it: their share
    of the plan's monthly fee, then the list price beside it. Without a plan call
    behind it, the figure as recorded (``fmt_cost``)."""
    if m.value is None:
        return NO_DATA
    if m.plan is None:
        return fmt_cost(m)
    return (
        f"{e(format_cost(m.real_value))} <small>({m.count} accepted)</small>"
        f" <small>({e(fmt_plan_secondary(m.plan, m.count))})</small>"
    )


def fmt_per_accepted(m: q.Mean, *, unit: str = "") -> str:
    """A per-accepted-ticket mean, shown like cost: value then the accepted count."""
    if m.value is None:
        return NO_DATA
    return f"{m.value:.1f}{e(unit)} <small>({m.count} accepted)</small>"


def fmt_kickbacks(k: q.KickbackStats) -> str:
    if k.value is None:
        return NO_DATA
    out = f"{k.value:.2f} <small>({k.total} over {k.tickets})</small>"
    if k.by_tag:
        tags = " · ".join(f"{e(tag)} {(k.per_tag[tag] or 0):.2f}" for tag in sorted(k.by_tag))
        out += f"<br><small>{tags}</small>"
    return out


def fmt_after_merge(n: int, of: int) -> str:
    """``n`` of ``of`` accepted tickets, with the share; "no data" with none accepted."""
    if not of:
        return NO_DATA
    return f"{n} <small>of {of} ({n / of * 100:.0f}%)</small>"


def fmt_duration(d: q.Duration) -> str:
    if d.median_seconds is None:
        return NO_DATA
    return f"{e(format_duration(d.median_seconds))} <small>(median of {d.count})</small>"


def fmt_bytes(n: Any) -> str:
    """Bytes as decimal GB (``21.3 GB``, as ``fman status`` shows Ollama), "-" if unknown."""
    if not isinstance(n, int | float) or isinstance(n, bool):
        return "-"
    return f"{n / 1e9:.1f} GB"


def fmt_age(seconds: float) -> str:
    s = int(seconds)
    if s < 120:
        return f"{s}s"
    if s < 7200:
        return f"{s // 60} min"
    return f"{s // 3600} h"


# --- resources (#60) ------------------------------------------------------------------


def _as_of(reading: res.Reading) -> str:
    age = reading.age_seconds or 0.0
    text = f"as of {fmt_age(age)} ago"
    if reading.stale:
        return (
            f'<span class="error">{e(text)}: stale (older than '
            f"{int(res.STALE_AFTER_SECONDS // 60)} min), the worker may not be running</span>"
        )
    return f"<small>{e(text)}</small>"


def _ollama_summary(part: Any) -> str:
    if part is None:
        return "Ollama: no local model configured"
    if not isinstance(part, dict):
        return "Ollama: unknown"
    if "unreachable" in part:
        word = "slow" if part.get("slow") else "unreachable"
        return f"Ollama: {e(word)} ({e(str(part.get('unreachable')))})"
    models = [m for m in part.get("models") or [] if isinstance(m, dict)]
    total = sum(m.get("size") or 0 for m in models if isinstance(m.get("size"), int))
    return f"Ollama: {len(models)} loaded ({e(fmt_bytes(total))})"


def _memory_summary(mem: Any) -> str:
    if not isinstance(mem, dict):
        return "Memory: unknown"
    used, total = mem.get("used_bytes"), mem.get("total_bytes")
    text = f"Memory: {e(fmt_bytes(used))} of {e(fmt_bytes(total))} used"
    if isinstance(mem.get("free_pct"), int):
        text += f", {mem['free_pct']}% free"
    return text + f", pressure {e(str(mem.get('pressure') or 'unknown'))}"


def _slots_summary(slots: Any) -> str:
    if not isinstance(slots, dict):
        return "Local inference slots: unknown (no proxy)"
    return (
        f"Local inference slots: {e(str(slots.get('in_use')))} of {e(str(slots.get('cap')))} in use"
    )


def render_resources_block(reading: res.Reading) -> str:
    """The short resource block on the main page (links to ``/resources``)."""
    link = '<a href="/resources">details</a>'
    if reading.data is None:
        return (
            f'<p class="resources"><small>Resources: {e(reading.error or "")} · {link}</small></p>'
        )
    d = reading.data
    parts = [_ollama_summary(d.get("ollama")), _memory_summary(d.get("memory"))]
    parts.append(_slots_summary(d.get("local_slots")))
    return f'<p class="resources">{" · ".join(parts)} · {_as_of(reading)} · {link}</p>'


def render_resources(reading: res.Reading, *, nav: Sequence[tuple[str, str]] = ()) -> str:
    """The ``/resources`` page: loaded models, memory and local slots from the snapshot."""
    head = (
        "<h1>Resources</h1>"
        '<p class="lede">What the worker saw on its last poll: the models Ollama holds, '
        "the machine's memory and the local inference slots in use against the cap.</p>"
    )
    if reading.data is None:
        return render_page(
            "Resources", head + f'<p class="empty">{e(reading.error or "")}</p>', nav=nav
        )
    d = reading.data
    body = head + f"<p>{_as_of(reading)}</p>"
    body += f"<h2>Local inference slots</h2><p>{_slots_summary(d.get('local_slots'))}</p>"
    body += f"<h2>Memory</h2><p>{_memory_summary(d.get('memory'))}</p>"
    part = d.get("ollama")
    host = part.get("host") if isinstance(part, dict) else None
    body += "<h2>Loaded models</h2>"
    if host:
        body += f"<p><small>Ollama at {e(str(host))}</small></p>"
    models = part.get("models") if isinstance(part, dict) else None
    if isinstance(models, list) and models:
        rows = "".join(
            f"<tr><td>{e(str(m.get('name')))}</td><td>{e(fmt_bytes(m.get('size')))}</td>"
            f"<td>{e(fmt_bytes(m.get('size_vram')))}</td>"
            f"<td>{e(str(m.get('expires_at') or '-'))}</td></tr>"
            for m in models
            if isinstance(m, dict)
        )
        body += (
            '<div class="scroll"><table><thead><tr><th>Model</th><th>Size</th>'
            f"<th>In GPU memory</th><th>Unloads at</th></tr></thead><tbody>{rows}</tbody>"
            "</table></div>"
        )
    elif isinstance(models, list):
        body += '<p class="empty">No model loaded.</p>'
    else:
        body += f"<p>{_ollama_summary(part)}</p>"
    return render_page("Resources", body, nav=nav)


def resources_routes(
    resources_path: str | Path, *, nav: Sequence[tuple[str, str]] = ()
) -> list[BaseRoute]:
    """``GET /resources``: read-only, from the snapshot file the worker writes."""

    def page(request: Request) -> Response:
        return HTMLResponse(render_resources(res.load(resources_path), nav=nav))

    return [Route("/resources", page, methods=["GET"])]


# --- SVG charts -----------------------------------------------------------------------


def nice_max(value: float) -> float:
    """The smallest 1/2/5 × 10^n above ``value``, for a y axis that ends on a round
    number (``1.77 → 2``, ``0.88 → 1``, ``0.03 → 0.05``); ``1`` for zero or less."""
    if value <= 0:
        return 1.0
    exp = math.floor(math.log10(value))
    for mantissa in (1, 2, 5):
        top = mantissa * 10.0**exp
        if top > value:
            return top
    return 10.0 ** (exp + 1)


def line_chart(
    points: Sequence[tuple[str, float | None]],
    *,
    label: str,
    fmt: Callable[[float], str],
    y_max: float | None = None,
    counts: Sequence[int] | None = None,
    titles: Sequence[str] | None = None,
    partial: Sequence[bool] | None = None,
    notes: Sequence[str] | None = None,
) -> str:
    """An inline SVG line chart; None values leave a gap, whose ends a dashed segment
    joins. Without ``y_max`` the axis ends on a round number above the data
    (``nice_max``). ``counts`` (the accepted tickets behind each point) go into each
    dot's ``<title>``, which starts with ``titles[i]`` (default: the point's label) and
    ends with ``notes[i]`` (default: nothing), both in parentheses after the value.
    A point flagged in ``partial`` (a period not over yet, #186) is a hollow dot.
    Beside each dot sits a transparent, full-height hit column with the same
    ``<title>``, so the value shows from a wide area around the point, not only on the
    dot itself (#191). Escapes every label."""
    if not any(v is not None for _, v in points):
        return f'<p class="empty">{e(label)}: no accepted tickets in this range.</p>'
    w, h, left, right, top, bottom = 640, 220, 64, 16, 16, 40
    pw, ph = w - left - right, h - top - bottom
    data_max = max(v for _, v in points if v is not None)
    top_v = y_max if y_max is not None else nice_max(data_max)
    n = len(points)

    def x(i: int) -> float:
        return left + (pw / 2 if n == 1 else i * pw / (n - 1))

    def y(v: float) -> float:
        return top + ph - (v / top_v) * ph

    parts = [
        f'<svg class="chart" viewBox="0 0 {w} {h}" role="img" aria-label="{e(label)}"'
        ' xmlns="http://www.w3.org/2000/svg">',
        f"<title>{e(label)}</title>",
    ]
    for frac in (0.0, 0.5, 1.0):
        gy = y(top_v * frac)
        parts.append(
            f'<line class="grid" x1="{left}" x2="{w - right}" y1="{gy:.1f}" y2="{gy:.1f}"/>'
        )
        parts.append(
            f'<text class="axis" x="{left - 6}" y="{gy + 4:.1f}" text-anchor="end">'
            f"{e(fmt(top_v * frac))}</text>"
        )
    runs: list[list[str]] = [[]]
    for i, (_, v) in enumerate(points):
        if v is None:
            if runs[-1]:
                runs.append([])
        else:
            runs[-1].append(f"{x(i):.1f},{y(v):.1f}")
    runs = [run for run in runs if run]
    for before, after in zip(runs, runs[1:], strict=False):
        parts.append(f'<polyline class="line gap" points="{before[-1]} {after[0]}"/>')
    for run in runs:
        if len(run) > 1:
            parts.append(f'<polyline class="line" points="{" ".join(run)}"/>')
    # Each point's hit target (#191) is a transparent column beside its dot, as high as
    # the plot and reaching halfway to the points drawn next to it (the plot's edge
    # where there is none). The columns share edges and never overlap, so no point's
    # target hides a neighbour's, however close together the points are.
    plotted = [i for i, (_, v) in enumerate(points) if v is not None]
    edges = [left] + [(x(a) + x(b)) / 2 for a, b in zip(plotted, plotted[1:], strict=False)]
    edges.append(w - right)
    for j, i in enumerate(plotted):
        k, v = points[i]
        behind = [f"{counts[i]} accepted"] if counts is not None else []
        if notes is not None and notes[i]:
            behind.append(notes[i])
        tail = f" ({'; '.join(behind)})" if behind else ""
        name = titles[i] if titles is not None else k
        title = f"{e(name)}: {e(fmt(v))}{tail}"
        parts.append(
            f'<rect class="hit" fill="transparent" x="{edges[j]:.1f}" y="{top}"'
            f' width="{edges[j + 1] - edges[j]:.1f}" height="{ph}">'
            f"<title>{title}</title></rect>"
        )
        cls = "dot partial" if partial is not None and partial[i] else "dot"
        parts.append(
            f'<circle class="{cls}" cx="{x(i):.1f}" cy="{y(v):.1f}" r="3.5">'
            f"<title>{title}</title></circle>"
        )
    shown = sorted({0, n - 1, (n - 1) // 2}) if n > 2 else list(range(n))
    for i in shown:
        anchor = "start" if i == 0 and n > 1 else "end" if i == n - 1 and n > 1 else "middle"
        parts.append(
            f'<text class="axis" x="{x(i):.1f}" y="{h - bottom + 18}" text-anchor="{anchor}">'
            f"{e(points[i][0])}</text>"
        )
    parts.append("</svg>")
    return "".join(parts)


# --- page -----------------------------------------------------------------------------

_CSS = """
:root { --bg: #f6f7f9; --fg: #16181d; --muted: #5f6673; --faint: #8a919c; --line: #e3e6eb;
  --accent: #4f46e5; --accent-soft: #eef0ff; --accent-fg: #fff; --row: #f8f9fb;
  --card: #fff; --side: #fff; --btn: #fff; --btn-hover: #f1f3f6; --head: #fafbfc;
  --danger: #d93a2b; --danger-soft: #fdecea; --ok: #15803d; --ok-soft: #e7f6ec;
  --warn: #b45309; --warn-soft: #fef3e2; --radius: 10px;
  --shadow: 0 1px 2px rgba(16,24,40,.05), 0 1px 3px rgba(16,24,40,.04);
  --mono: ui-monospace, SFMono-Regular, Menlo, monospace; color-scheme: light dark; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #0c0d10; --fg: #e7e9ee; --muted: #9ba3b0; --faint: #6b7280; --line: #23272f;
    --accent: #8b85ff; --accent-soft: #1d1b3a; --accent-fg: #0c0d10; --row: #15171c;
    --card: #121419; --side: #101216; --btn: #1a1d23; --btn-hover: #23272f; --head: #15171c;
    --danger: #ff7b6b; --danger-soft: #2c1512; --ok: #4ade80; --ok-soft: #10261a;
    --warn: #fbbf24; --warn-soft: #2a1f0b;
    --shadow: 0 1px 2px rgba(0,0,0,.4); } }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 14.5px/1.5 -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", system-ui, sans-serif;
  -webkit-font-smoothing: antialiased; }
.shell { display: grid; grid-template-columns: 220px minmax(0, 1fr); min-height: 100vh; }
aside.side { position: sticky; top: 0; height: 100vh; overflow-y: auto;
  background: var(--side); border-right: 1px solid var(--line); padding: 18px 12px; }
.brand { display: flex; align-items: center; gap: 0.55rem; padding: 0 0.5rem 1rem;
  font-weight: 700; font-size: 0.98rem; letter-spacing: -0.01em; color: var(--fg); }
.brand:hover { text-decoration: none; }
.brand .mark { width: 26px; height: 26px; border-radius: 7px; display: grid;
  place-items: center; background: var(--accent); color: var(--accent-fg);
  font-size: 0.8rem; font-weight: 800; }
nav.side-nav { display: flex; flex-direction: column; gap: 1px; }
nav.side-nav .group { font-size: 0.68rem; font-weight: 600; text-transform: uppercase;
  letter-spacing: 0.08em; color: var(--faint); padding: 0.9rem 0.6rem 0.3rem; }
nav.side-nav a { display: block; padding: 0.38rem 0.6rem; border-radius: 7px;
  color: var(--muted); font-weight: 500; font-size: 0.9rem; }
nav.side-nav a:hover { background: var(--btn-hover); color: var(--fg); text-decoration: none; }
nav.side-nav a.active { background: var(--accent-soft); color: var(--accent); }
main { max-width: 1180px; width: 100%; margin: 0 auto; padding: 28px 32px 64px; overflow-x: auto; }
@media (max-width: 820px) {
  .shell { grid-template-columns: 1fr; }
  aside.side { position: sticky; z-index: 5; height: auto; padding: 10px 12px;
    border-right: 0; border-bottom: 1px solid var(--line); display: flex;
    align-items: center; gap: 0.75rem; overflow-x: auto; }
  .brand { padding: 0; } .brand span:not(.mark) { display: none; }
  nav.side-nav { flex-direction: row; gap: 2px; }
  nav.side-nav .group { display: none; }
  nav.side-nav a { white-space: nowrap; }
  main { padding: 18px 16px 48px; } }
h1 { font-size: 1.55rem; font-weight: 700; letter-spacing: -0.02em; margin: 0 0 0.3rem; }
h2 { font-size: 1.05rem; font-weight: 650; letter-spacing: -0.01em; margin: 2rem 0 0.7rem; }
section.card > h2:first-child, h1 + h2 { margin-top: 0.4rem; }
h3 { font-size: 0.88rem; font-weight: 600; margin: 1.3rem 0 0.5rem; color: var(--muted); }
p { margin: 0.4rem 0 0.8rem; }
p.lede { font-size: 0.95rem; max-width: 75ch; }
p.lede, small, .empty { color: var(--muted); }
.empty { font-style: italic; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
code { font: 0.86em var(--mono); background: var(--row); border: 1px solid var(--line);
  padding: 0.05em 0.35em; border-radius: 5px; }
pre code { background: none; border: 0; padding: 0; }
section.card { background: var(--card); border: 1px solid var(--line); box-shadow: var(--shadow);
  border-radius: var(--radius); padding: 1.1rem 1.25rem; margin: 1.1rem 0; overflow-x: auto; }
section.card table { border: 0; box-shadow: none; border-radius: 0; }
form { display: flex; flex-wrap: wrap; gap: 0.7rem 1rem; align-items: end;
  padding: 0.9rem 1rem; background: var(--card); border: 1px solid var(--line);
  border-radius: var(--radius); box-shadow: var(--shadow); margin: 0.8rem 0; }
form.inline, td form, li form { display: inline-flex; padding: 0; border: 0; gap: 0;
  margin: 0; vertical-align: middle; background: none; box-shadow: none; }
label { display: flex; flex-direction: column; gap: 0.25rem; font-size: 0.78rem;
  font-weight: 500; color: var(--muted); }
select, input, textarea { font: inherit; font-size: 0.9rem; color: var(--fg);
  background: var(--bg); padding: 0.4rem 0.6rem; border: 1px solid var(--line);
  border-radius: 7px; min-height: 34px; }
input[type=checkbox], input[type=radio] { min-height: 0; accent-color: var(--accent); }
select:focus, input:focus, textarea:focus { outline: none; border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-soft); }
button { font: inherit; font-size: 0.85rem; font-weight: 550; color: var(--fg);
  background: var(--btn); border: 1px solid var(--line); border-radius: 7px;
  padding: 0.38rem 0.85rem; min-height: 34px; cursor: pointer; white-space: nowrap;
  box-shadow: var(--shadow); transition: background .12s, border-color .12s; }
button:hover { background: var(--btn-hover); }
button:focus-visible, a:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
form:not(.inline) > button:last-child { background: var(--accent); color: var(--accent-fg);
  border-color: var(--accent); }
form:not(.inline) > button:last-child:hover { filter: brightness(1.08); }
td form, li form { margin-left: 0.3rem; }
td button, li button, .actions button { min-height: 28px; padding: 0.2rem 0.65rem;
  font-size: 0.8rem; }
.actions { display: flex; flex-wrap: nowrap; justify-content: flex-end;
  align-items: center; gap: 0.35rem; }
.actions form { margin: 0; }
.actions a { font-size: 0.85rem; padding: 0 0.3rem; }
form.danger button { color: var(--danger); }
form.danger button:hover { background: var(--danger); color: #fff; border-color: var(--danger); }
.scroll { overflow-x: auto; }
table { border-collapse: separate; border-spacing: 0; width: 100%; background: var(--card);
  border: 1px solid var(--line); border-radius: var(--radius); box-shadow: var(--shadow);
  font-variant-numeric: tabular-nums; margin: 0.4rem 0 0.8rem; }
thead tr:first-child th:first-child, table > tr:first-child > th:first-child {
  border-top-left-radius: var(--radius); }
thead tr:first-child th:last-child, table > tr:first-child > th:last-child {
  border-top-right-radius: var(--radius); }
label:has(> input[type=checkbox]) { flex-direction: row; align-items: center; gap: 0.45rem;
  font-size: 0.85rem; color: var(--fg); }
th, td { text-align: left; padding: 0.55rem 0.8rem; border-bottom: 1px solid var(--line);
  vertical-align: middle; }
tr:last-child td { border-bottom: 0; }
tbody tr:hover td, table tr:not(:first-child):hover td { background: var(--row); }
th { font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.06em; background: var(--head);
  color: var(--faint); font-weight: 600; white-space: nowrap; }
td.muted { color: var(--muted); font-size: 0.86rem; }
tr.all td { background: var(--accent-soft); font-weight: 600; }
.headline { font-size: 1rem; padding: 0.8rem 1rem; background: var(--card);
  border: 1px solid var(--line); border-left: 3px solid var(--accent);
  border-radius: var(--radius); box-shadow: var(--shadow); }
.charts { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: 1rem; }
svg.chart { width: 100%; height: auto; }
svg .grid { stroke: var(--line); stroke-width: 1; }
svg .axis { fill: var(--faint); font-size: 11px; }
svg .line { fill: none; stroke: var(--accent); stroke-width: 2.25; stroke-linejoin: round; }
svg .line.gap { stroke-dasharray: 5 4; stroke-width: 1.75; }
svg .dot { fill: var(--accent); }
svg .dot.partial { fill: var(--card); stroke: var(--accent); stroke-width: 2; }
svg .ticket { stroke: var(--card); stroke-width: 1; }
.legend { display: flex; flex-wrap: wrap; gap: 0.25rem 1.1rem; margin: 0.3rem 0 0;
  font-size: 0.85rem; color: var(--muted); }
.legend .swatch { display: inline-block; width: 0.62rem; height: 0.62rem; border-radius: 50%;
  margin-right: 0.3rem; vertical-align: -0.02rem; }
.error { color: var(--danger); }
details > summary { cursor: pointer; color: var(--accent); font-size: 0.88rem; }
hr { border: 0; border-top: 1px solid var(--line); margin: 1.5rem 0; }
"""

#: Sidebar groups by path; links not listed here land in "More".
_NAV_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Live", ("/activity", "/chat")),
    ("Insights", ("/", "/traces", "/failures", "/experiments", "/resources")),
    ("Configure", ("/experiments/manage", "/settings", "/tiers")),
)


def _active_href(links: Sequence[tuple[str, str]], path: str) -> str | None:
    """The link for ``path``: an exact match, else the longest ``href/`` prefix."""
    hits = [h for h, _ in links if h == path or (h != "/" and path.startswith(h + "/"))]
    return max(hits, key=len, default=None)


def _nav_html(links: Sequence[tuple[str, str]]) -> str:
    active = _active_href(links, _CURRENT_PATH.get())
    placed: set[str] = set()
    out: list[str] = []
    by_href = dict(links)
    groups = [*_NAV_GROUPS, ("More", tuple(h for h, _ in links))]
    for name, hrefs in groups:
        items = [h for h in hrefs if h in by_href and h not in placed]
        if not items:
            continue
        out.append(f'<div class="group">{e(name)}</div>')
        for h in items:
            placed.add(h)
            cur = ' class="active" aria-current="page"' if h == active else ""
            out.append(f'<a{cur} href="{e(h)}">{e(by_href[h])}</a>')
    return "".join(out)


def render_page(title: str, body: str, *, nav: Sequence[tuple[str, str]] = ()) -> str:
    """The shared layout. ``title`` and ``nav`` are escaped; ``body`` is trusted HTML."""
    links = [("/", "Metrics"), *nav]
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{e(title)} · foreman-inator</title><style>{_CSS}</style></head>"
        '<body><div class="shell"><aside class="side">'
        '<a class="brand" href="/"><span class="mark">fi</span><span>foreman-inator</span></a>'
        f'<nav class="side-nav">{_nav_html(links)}</nav></aside>'
        f"<main>{body}</main></div></body></html>"
    )


def _select(name: str, label: str, options: Sequence[str], current: str | None) -> str:
    opts = ['<option value="">all</option>']
    for o in options:
        sel = " selected" if o == current else ""
        opts.append(f'<option value="{e(o)}"{sel}>{e(o)}</option>')
    return f'<label>{e(label)}<select name="{e(name)}">{"".join(opts)}</select></label>'


def _form(filt: q.MetricsFilter, bucket: str, opts: q.FilterOptions) -> str:
    models = sorted(set(opts.writer_models) | set(opts.reviewer_models))
    if filt.model and filt.model not in models:
        models.append(filt.model)
    repos = list(opts.repos)
    if filt.repo and filt.repo not in repos:
        repos.append(filt.repo)
    since = filt.since.isoformat() if filt.since else ""
    until = filt.until.isoformat() if filt.until else ""
    buckets = "".join(
        f'<option value="{b}"{" selected" if b == bucket else ""}>{b}</option>' for b in q.BUCKETS
    )
    return (
        '<form method="get" action="/">'
        + _select("model", "Model", models, filt.model)
        + _select("repo", "Repo", repos, filt.repo)
        + f'<label>From<input type="date" name="since" value="{e(since)}"></label>'
        + f'<label>To<input type="date" name="until" value="{e(until)}"></label>'
        + f'<label>Trend by<select name="bucket">{buckets}</select></label>'
        + '<button type="submit">Apply</button> <a href="/">Clear</a></form>'
    )


def _writer_table(rep: q.Report) -> str:
    head = (
        "<tr><th>Writer model (start)</th><th>First-try accept</th><th>Kickbacks / ticket"
        "</th><th>Escalation rate</th><th>Cost / accepted ticket</th>"
        "<th>Attempt minutes / accepted ticket</th><th>Your reviews / accepted ticket</th>"
        "<th>Time to accept</th><th>Router hit rate</th><th>AI kickbacks / ticket</th>"
        "<th>Accepted on this model</th><th>Accepted, then reverted</th>"
        "<th>Accepted, then followed up</th></tr>"
    )

    def row(r: q.WriterRow, cls: str = "") -> str:
        name = "All models" if r.model is None else e(r.model)
        pm = r.post_merge
        return (
            f'<tr class="{cls}"><td>{name}</td><td>{fmt_rate(r.first_try_accept_rate)}</td>'
            f"<td>{fmt_kickbacks(r.kickbacks_per_ticket)}</td>"
            f"<td>{fmt_rate(r.escalation_rate)}</td>"
            f"<td>{fmt_plan_cost(r.cost_per_accepted_ticket)}</td>"
            f"<td>{fmt_per_accepted(r.attempt_minutes_per_accepted_ticket, unit=' min')}</td>"
            f"<td>{fmt_per_accepted(r.user_reviews_per_accepted_ticket)}</td>"
            f"<td>{fmt_duration(r.time_to_accept)}</td>"
            f"<td>{fmt_rate(r.router_hit_rate)}</td>"
            f"<td>{fmt_mean(r.ai_kickbacks_per_ticket)}</td>"
            f"<td>{pm.accepted}</td>"
            f"<td>{fmt_after_merge(pm.reverted, pm.accepted)}</td>"
            f"<td>{fmt_after_merge(pm.followup, pm.accepted)}</td></tr>"
        )

    rows = [] if rep.filter.model else [row(rep.overall, "all")]
    rows += [row(w) for w in rep.writers]
    return f'<div class="scroll"><table>{head}{"".join(rows)}</table></div>'


def _reviewer_table(rep: q.Report) -> str:
    if not rep.reviewers:
        return '<p class="empty">No AI reviews in this range.</p>'
    rows = "".join(
        f"<tr><td>{e(r.reviewer_model or 'All reviewers')}</td>"
        f"<td>{fmt_rate(r.miss_rate)}</td></tr>"
        for r in rep.reviewers
    )
    return (
        '<div class="scroll"><table><tr><th>Reviewer model</th>'
        "<th>Miss rate (your kickbacks after its approval)</th></tr>"
        f"{rows}</table></div>"
    )


def _pipeline(rep: q.Report) -> str:
    p = rep.pipeline
    return (
        '<div class="scroll"><table><tr><th>Pipeline</th><th>Cost / accepted ticket</th></tr>'
        f"<tr><td>Writer (tier 1–2) + AI reviewer</td><td>{fmt_cost(p.writer_reviewer)}</td>"
        f"</tr><tr><td>Strong writer alone (tier 3 start, review cost left out)</td>"
        f"<td>{fmt_cost(p.strong_writer_alone)}</td></tr></table></div>"
    )


def _pairs(rep: q.Report) -> str:
    """#16: head-to-head (``ab:pair``) W-L and cost per win per model pair (escaped)."""
    if not rep.pairs:
        return '<p class="empty">No decided head-to-head pairs in this range.</p>'

    def cpw(x: float | None) -> str:
        return NO_DATA if x is None else e(format_cost(x))

    rows = "".join(
        f"<tr><td>{e(r.a)}</td><td>{e(r.b)}</td><td>{r.a_wins}-{r.b_wins}</td>"
        f"<td>{cpw(r.a_cost_per_win)}</td><td>{cpw(r.b_cost_per_win)}</td></tr>"
        for r in rep.pairs
    )
    return (
        '<div class="scroll"><table><tr><th>Side A</th><th>Side B (opponent)</th>'
        "<th>W-L (A-B)</th><th>A cost / win</th><th>B cost / win</th></tr>"
        f"{rows}</table></div>"
    )


def _recent(rep: q.Report) -> str:
    if not rep.recent:
        return '<p class="empty">No closed tickets in this range.</p>'
    rows = "".join(
        f"<tr><td>{e(t.repo)}#{t.issue_number}</td><td>{e(t.title)}</td>"
        f"<td>{e(t.start_model)}</td>"
        f"<td>{e(t.accepted_model or '')}"
        f"{f' (tier {t.accepted_tier})' if t.accepted_tier else ''}</td>"
        f"<td>{t.attempts}</td><td>{e(format_spend(t.spend_usd, t.plan))}</td>"
        f"<td>{e((t.done_at or '')[:10])}</td></tr>"
        for t in rep.recent
    )
    note = ""
    if any(t.plan is not None for t in rep.recent):
        note = f'<p class="note"><small>{e(PLAN_COST_NOTE)}</small></p>'
    return (
        '<div class="scroll"><table><tr><th>Issue</th><th>Title</th><th>Started on</th>'
        "<th>Accepted on</th><th>Attempts</th><th>Cost</th><th>Merged</th></tr>"
        f"{rows}</table></div>{note}"
    )


def _spend_block(rep: q.Report) -> str:
    """#60/#71: ledger spend in the range split tickets · chat · experiments, chat's
    activity, and this month's chat sub-cap (option C: chat counts toward
    ``monthly_usd``, at most ``chat_monthly_usd`` of it)."""
    sp = rep.spend
    if sp is None:
        return ""
    sub = sp.chat_subcap
    share = f" ({sub.share * 100:.0f}%)" if sub.share is not None else ""
    statuses = ", ".join(f"{n} {k}" for k, n in sorted(sp.chat_turns_by_status.items()))
    rows = (
        ("Tickets (live)", format_cost(sp.tickets_usd), ""),
        (
            "Chat (live)",
            format_cost(sp.chat_usd),
            f"{sp.chat_sessions} session(s), {sp.chat_turns} message(s)"
            + (f": {statuses}" if statuses else "")
            + f"; {sp.chat_fallback_turns} used the cloud fallback (local slot busy)",
        ),
        ("Experiments", format_cost(sp.experiments_usd), ""),
        ("Live total (what the daily and monthly caps count)", format_cost(sp.live_usd), ""),
        (
            "Chat sub-cap this month",
            f"{format_cost(sub.used_usd)} of {format_cost(sub.cap_usd)}{share}",
            f"{format_cost(sub.remaining_usd)} left",
        ),
    )
    rows += tuple(_plan_rows(sp))
    body = "".join(
        f'<tr><td>{e(a)}</td><td>{e(b)}</td><td class="muted">{e(c)}</td></tr>' for a, b, c in rows
    )
    return (
        '<section class="card"><h2>Spend: tickets · chat · experiments</h2>'
        '<div class="scroll"><table><tr><th>Who</th><th>Spend in range</th><th>Notes</th>'
        f"</tr>{body}</table></div></section>"
    )


def _plan_rows(sp: q.SpendSplit) -> list[tuple[str, str, str]]:
    """#170: the flat-fee plan side of the spend block: the plan calls in the range at
    their share of the plan's fee, then each plan month they were charged to, with its
    fee. Nothing when no plan call is in the range."""
    if sp.plan is None:
        return []
    return [
        ("Calls on a flat-fee plan", format_cost(sp.plan.usd), fmt_plan_secondary(sp.plan)),
        *(
            (f"Plan fee, {_plan_month_label(m)}", format_cost(m.fee_usd), _plan_month_note(m))
            for m in sp.plan_months
        ),
    ]


def _plan_month_label(m: q.PlanMonthCost) -> str:
    """``Dec 2026 (glm)``: the month on the plan's calendar, and the models on its plan."""
    return f"{_MONTHS[m.month.month - 1]} {m.month.year} ({', '.join(m.models)})"


def _plan_month_note(m: q.PlanMonthCost) -> str:
    """#170: how much of a plan month's credits its calls have used so far."""
    if m.unused:  # no call has a share of the fee: it is not in any figure
        so_far = " so far" if m.partial else ""
        return f"no plan credits recorded{so_far}: the fee shows as unused"
    used = (
        f"used so far: {m.credits:,.0f} credits" if m.partial else f"used: {m.credits:,.0f} credits"
    )
    if m.allowance_credits is not None:
        used += f" of a {m.allowance_credits:,.0f} credit allowance"
    return used


def _plan_notes(rep: q.Report) -> str:
    """#170: what an amortised plan cost means and the notes that go with it, said once
    under the headline, and only when the page shows such a figure."""
    means = [
        rep.overall.cost_per_accepted_ticket,
        *(w.cost_per_accepted_ticket for w in rep.writers),
    ]
    shown = any(m.plan is not None for m in means) or any(p.plan is not None for p in rep.trend)
    if getattr(rep.spend, "plan", None) is not None or getattr(rep.spend, "plan_months", ()):
        shown = True
    if not shown:
        return ""
    items = "".join(f"<li><small>{e(n)}</small></li>" for n in PLAN_COST_NOTES)
    return f'<div class="note"><small>{e(PLAN_COST_LEAD)}</small><ul>{items}</ul></div>'


def has_local_writer(cfg: Any) -> bool:
    """#167: whether a ``[[models]]`` entry is ``kind = "local"``. Only writers count:
    the embedding model and a ``classifier_model`` that is not also a ``[[models]]`` entry
    never write a change, so they do not make the page show a local share."""
    return any(m.kind == "local" for m in cfg.models)


def local_today() -> date:
    """Today on the Mac's local calendar, the one the date filter uses (#186)."""
    return date.today()


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True, slots=True)
class BucketSpan:
    """One trend bucket's dates (#186). ``end`` is its last day (inclusive); ``partial``
    is True for the bucket that contains today, which is not over yet."""

    start: date
    end: date
    partial: bool


def bucket_span(start: str, bucket: str, *, today: date, until: date | None = None) -> BucketSpan:
    """The span of the ``bucket`` starting on ``start``. A filter range that ends before
    ``today`` has no partial bucket."""
    d = date.fromisoformat(start)
    if bucket == "day":
        end = d
    elif bucket == "week":
        end = d + timedelta(days=6)
    else:
        end = date(d.year + (d.month == 12), d.month % 12 + 1, 1) - timedelta(days=1)
    partial = d <= today <= end and (until is None or until >= today)
    return BucketSpan(d, end, partial)


def trend_spans(rep: q.Report, today: date) -> list[BucketSpan]:
    return [
        bucket_span(p.bucket, rep.bucket, today=today, until=rep.filter.until) for p in rep.trend
    ]


def _md(d: date) -> str:
    return f"{_MONTHS[d.month - 1]} {d.day}"


def bucket_label(span: BucketSpan, bucket: str) -> str:
    """The x-axis label: ``Dec 7 - 13`` for a week, ``Dec 2026`` for a month, the ISO
    date for a day; the bucket that is not over ends at ``today``."""
    s = span.start
    if bucket == "day":
        return s.isoformat()
    if span.partial:
        return f"{_md(s)} - today"
    if bucket == "month":
        return f"{_MONTHS[s.month - 1]} {s.year}"
    return (
        f"{_md(s)} - {span.end.day}" if span.end.month == s.month else f"{_md(s)} - {_md(span.end)}"
    )


def bucket_hover(span: BucketSpan, today: date) -> str:
    """The full range with the year, for a dot's ``<title>``."""
    end = today if span.partial else span.end

    def full(d: date) -> str:
        return f"{_md(d)}, {d.year}"

    text = full(span.start) if span.start == end else f"{full(span.start)} - {full(end)}"
    return f"{text}, so far" if span.partial else text


# --- cost per merged ticket (#197) ------------------------------------------------------


#: Dot colours for ``ticket_cost_chart``, one per model that wrote an accepted change.
_TICKET_COLOURS = (
    "#4f46e5",
    "#0891b2",
    "#d97706",
    "#16a34a",
    "#9333ea",
    "#db2777",
    "#0284c7",
    "#ea580c",
    "#14b8a6",
    "#dc2626",
    "#7c3aed",
    "#4d7c0f",
)
_TICKET_R = 3.5  # a dot's radius: the trend charts' dot size
#: Two dots nearer than this on both axes hide each other from the pointer.
_TICKET_SEP = 2 * _TICKET_R + 1


def _utc(stored: str) -> datetime:
    """A stored timestamp (``2026-11-03T12:00:00.000000+00:00``) as an aware datetime."""
    at = datetime.fromisoformat(stored)
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _midnight(d: date | datetime) -> datetime:
    """Midnight UTC on the date of ``d`` (a datetime is read in its own zone)."""
    if isinstance(d, datetime):
        d = (d.astimezone(UTC) if d.tzinfo is not None else d).date()
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def _ticket_colours(models: Iterable[str | None]) -> dict[str | None, str]:
    """Model → the colour of its dots, in sorted name order (no model last), cycling
    past the palette; the dict's order is the legend's."""
    ordered = sorted(set(models), key=lambda m: (m is None, m or ""))
    return {m: _TICKET_COLOURS[i % len(_TICKET_COLOURS)] for i, m in enumerate(ordered)}


def _place_dot(
    px: float,
    py: float,
    rows: dict[int, list[tuple[float, float]]],
    *,
    low: float,
    high: float,
) -> float:
    """Put a dot meant for (``px``, ``py``) with the dots placed so far and return the
    x it went to. ``rows`` holds those dots by band of ``_TICKET_SEP`` px of cost, each
    band sorted by x. ``px`` itself when it is a dot's width from every one of them on
    both axes; else the nearest free spot as far right or left of it (right first),
    inside ``low..high``; ``px`` again when nothing is free (a crowded chart beats a
    lost ticket). Only x ever moves, so a moved dot's cost stays exact."""
    band = math.floor(py / _TICKET_SEP)
    # A dot of the band two away is a dot's width off in cost, so it never overlaps.
    near = [rows.get(b, []) for b in (band - 1, band, band + 1)]

    def free(sx: float) -> bool:
        if not low <= sx <= high:
            return False
        return all(
            abs(sx - x) >= _TICKET_SEP or abs(py - y) >= _TICKET_SEP
            for row in near
            for x, y in row[
                bisect_left(row, (sx - _TICKET_SEP,)) : bisect_left(row, (sx + _TICKET_SEP,))
            ]
        )

    def candidates() -> Iterator[float]:
        yield px
        step = _TICKET_SEP
        while px + step <= high or px - step >= low:
            yield from (px + step, px - step)
            step += _TICKET_SEP

    spot = next((sx for sx in candidates() if free(sx)), px)
    insort(rows.setdefault(band, []), (spot, py))
    return spot


def _ticket_hover(t: q.TicketCost, at: datetime) -> str:
    """A dot's ``<title>`` (unescaped): the ticket, its merge time, its cost (the plan
    part apart from the money paid), its attempts and the model that wrote the change."""
    cost = f"cost {format_cost(t.spend_usd)}"
    if t.plan is not None and t.plan.calls:
        paid = plan_paid_usd(t.spend_usd, t.plan)
        cost += (
            f" ({format_cost(paid)} paid"
            f" + {format_cost(t.plan.list_usd)} on the plan at list price)"
        )
    n = t.attempts
    return (
        f"{t.repo}#{t.issue_number} {t.title} · merged {at:%Y-%m-%d %H:%M} UTC · {cost}"
        f" · {n} attempt{'' if n == 1 else 's'} · accepted on {t.accepted_model or 'no model'}"
    )


def ticket_cost_chart(
    tickets: Sequence[q.TicketCost], *, since: date | None, until: date | None
) -> str:
    """The cost-per-merged-ticket scatter (#197) with its legend and caption: one dot per
    ticket, its merge time (``done_at``, which the cost trend buckets by) against
    everything it cost, in the colour of the model that wrote the accepted change.

    The x axis covers whole UTC days: from the earlier of ``since`` and the first merge
    to the day after the later of ``until`` and the last merge (a ticket created before
    ``until`` may merge after it), so it always spans the selected range. Over two days
    or less the labels go to the minute. A dot that would sit on another is slid
    sideways to the nearest free spot (``_place_dot``), so each stays hoverable and its
    cost exact; a note says how many moved. ``since`` and ``until`` are the page's
    dates (None for an open end). Escapes every label."""
    label = "Cost per merged ticket"
    if not tickets:
        return f'<p class="empty">{e(label)}: no accepted tickets in this range.</p>'
    w, h, left, right, top, bottom = 1180, 240, 64, 16, 16, 40
    pw, ph = w - left - right, h - top - bottom
    merged = [_utc(t.done_at) for t in tickets]
    lo, hi = _midnight(min(merged)), _midnight(max(merged)) + timedelta(days=1)
    if since is not None:
        lo = min(lo, _midnight(since))
    if until is not None:
        hi = max(hi, _midnight(until) + timedelta(days=1))
    span = hi - lo
    top_v = nice_max(max(t.spend_usd for t in tickets))

    def x(at: datetime) -> float:
        return left + (at - lo) / span * pw

    def y(v: float) -> float:
        return top + ph - (v / top_v) * ph

    parts = [
        f'<svg class="chart" viewBox="0 0 {w} {h}" role="img" aria-label="{e(label)}"'
        ' xmlns="http://www.w3.org/2000/svg">',
        f"<title>{e(label)}</title>",
    ]
    for frac in (0.0, 0.5, 1.0):
        gy = y(top_v * frac)
        parts.append(
            f'<line class="grid" x1="{left}" x2="{w - right}" y1="{gy:.1f}" y2="{gy:.1f}"/>'
        )
        parts.append(
            f'<text class="axis" x="{left - 6}" y="{gy + 4:.1f}" text-anchor="end">'
            f"{e(format_cost(top_v * frac))}</text>"
        )
    colours = _ticket_colours(t.accepted_model for t in tickets)
    rows: dict[int, list[tuple[float, float]]] = {}
    moved = 0
    for t, at in zip(tickets, merged, strict=True):
        px, py = x(at), y(t.spend_usd)
        spot = _place_dot(px, py, rows, low=left, high=w - right)
        moved += spot != px
        parts.append(
            f'<circle class="ticket" cx="{spot:.1f}" cy="{py:.1f}" r="{_TICKET_R}"'
            f' fill="{colours[t.accepted_model]}"><title>{e(_ticket_hover(t, at))}</title></circle>'
        )
    by_minute = (hi - lo).days <= 2
    end = hi if by_minute else hi - timedelta(microseconds=1)
    marks = ((lo, "start", left), (lo + span / 2, "middle", left + pw / 2), (end, "end", w - right))
    for at, anchor, lx in marks:
        text = f"{at:%Y-%m-%d %H:%M}" if by_minute else f"{at:%Y-%m-%d}"
        parts.append(
            f'<text class="axis" x="{lx:.1f}" y="{h - bottom + 18}" text-anchor="{anchor}">'
            f"{e(text)}</text>"
        )
    parts.append("</svg>")
    legend = "".join(
        f'<span><i class="swatch" style="background:{colour}"></i>{e(name or "no model")}</span>'
        for name, colour in colours.items()
    )
    note = (
        f'<p class="caption"><small>{moved} of {len(tickets)} dots were moved sideways where'
        " they overlapped another, so that each can be hovered; hover shows the real merge"
        " time.</small></p>"
        if moved
        else ""
    )
    caption = (
        '<p class="caption"><small>Each dot is one ticket merged in the range: when it was'
        " accepted (UTC) against everything it cost, failed attempts and AI reviews included,"
        " counted like cost per accepted ticket (calls on a flat-fee plan at their list"
        " price). Its colour is the model that wrote the accepted change. Hover a dot for"
        " the ticket.</small></p>"
    )
    return "".join(parts) + f'<p class="legend">{legend}</p>' + note + caption


def render_report(
    rep: q.Report,
    opts: q.FilterOptions,
    *,
    nav: Sequence[tuple[str, str]] = (),
    resources: res.Reading | None = None,
    show_local: bool = True,
    today: date | None = None,
) -> str:
    """The main page. ``show_local`` False (no local writer model is configured, #167)
    leaves out the local-share chart and the "Solved locally" part of the headline: with
    no local model the share can only be 0% from now on. The cost chart stays and fills
    the row on its own (``.charts`` is an auto-fit grid). Trend points are labelled by
    their bucket's range, and the bucket holding ``today`` (default: the local date) is
    marked as the period so far (#186)."""
    today = today if today is not None else local_today()
    spans = trend_spans(rep, today)
    labels = [bucket_label(s, rep.bucket) for s in spans]
    counts = [p.accepted for p in rep.trend]
    titles = [bucket_hover(s, today) for s in spans]
    partial = [s.partial for s in spans]
    caption = (
        f'<p class="caption"><small>The last point (hollow dot) is the {e(rep.bucket)} '
        "so far: it runs to today and is not over yet.</small></p>"
        if any(partial)
        else ""
    )
    # #170: a plan call at its share of the plan's fee; the list price is in the dot's title
    points = rep.trend
    cost_points = [(lbl, p.real_cost_per_accepted) for lbl, p in zip(labels, points, strict=True)]
    notes = [fmt_plan_secondary(p.plan, p.accepted) if p.plan is not None else "" for p in points]
    cost = f"Cost per accepted ticket: {fmt_plan_cost(rep.overall.cost_per_accepted_ticket)}"
    headline = (
        f'<p class="headline">Solved locally: {fmt_rate(rep.local_share)} · {cost}</p>'
        if show_local
        else f'<p class="headline">{cost}</p>'
    )
    charts = (
        '<div class="charts"><div><h3>Cost per accepted ticket</h3>'
        + line_chart(
            cost_points,
            label="Cost per accepted ticket",
            fmt=format_cost,
            counts=counts,
            titles=titles,
            partial=partial,
            notes=notes,
        )
        + caption
        + "</div>"
    )
    if show_local:
        local_points = [(lbl, p.local_share) for lbl, p in zip(labels, rep.trend, strict=True)]
        charts += (
            "<div><h3>Share of tickets solved locally</h3>"
            + line_chart(
                local_points,
                label="Share of tickets solved locally",
                fmt=lambda v: f"{v * 100:.0f}%",
                y_max=1.0,
                counts=counts,
                titles=titles,
                partial=partial,
            )
            + caption
            + "</div>"
        )
    charts += "</div>"
    body = (
        "<h1>foreman-inator metrics</h1>"
        '<p class="lede">Which model should handle which kind of work, and what each '
        "accepted change costs. Dropped tickets are left out; failed exploration attempts "
        "never count against a model. The last three writer columns count tickets by the "
        "model that wrote the accepted change and what happened after you merged it. "
        "Cost per accepted ticket (the headline, the Writers table and the trend) counts "
        "a call on a flat-fee plan at its share of the plan's monthly fee, with its list "
        "price beside it; the pipeline table and the head-to-head count plan calls at "
        "list price.</p>"
        + _form(rep.filter, rep.bucket, opts)
        + headline
        + _plan_notes(rep)
        + (render_resources_block(resources) if resources is not None else "")
        + _spend_block(rep)
        + "<h2>Writers</h2>"
        + _writer_table(rep)
        + "<h2>AI reviewers</h2>"
        + _reviewer_table(rep)
        + "<h2>Writer + reviewer vs. strong writer alone</h2>"
        + _pipeline(rep)
        + "<h2>Head-to-head (ab:pair)</h2>"
        + _pairs(rep)
        + f"<h2>Trends (by {e(rep.bucket)} the ticket was accepted)</h2>"
        + charts
        + "<h3>Cost per merged ticket</h3>"
        + ticket_cost_chart(rep.ticket_costs, since=rep.filter.since, until=rep.filter.until)
        + "<h2>Latest closed tickets</h2>"
        + _recent(rep)
    )
    return render_page("foreman-inator metrics", body, nav=nav)


# --- app ------------------------------------------------------------------------------


def open_store(store_path: str | Path) -> Store:
    """A read-only store for one request. Raises ``FileNotFoundError`` if there is none."""
    path = Path(store_path)
    if not path.exists():
        raise FileNotFoundError(path)
    return Store(path, read_only=True)


def metrics_routes(
    store_path: str | Path,
    *,
    nav: Sequence[tuple[str, str]] = (),
    resources_path: str | Path | None = None,
    config: Any = None,
) -> list[BaseRoute]:
    """``GET /`` and ``GET /api/metrics``. With ``resources_path`` the page shows the
    short resource block (#60) read from that snapshot file. ``config`` (default
    ``Config()``) gives the spend block its chat sub-cap and the caps' local month, and
    decides whether the page shows the local share at all (#167: only with a local
    writer model; ``/api/metrics`` returns it whatever the config)."""
    from foreman_inator.config import Config
    from foreman_inator.spend import Spend

    cfg = config if config is not None else Config()
    show_local = has_local_writer(cfg)

    def load(request: Request) -> tuple[q.Report, q.FilterOptions]:
        filt, bucket = parse_filter(request.query_params)
        store = open_store(store_path)
        try:
            sp = Spend(store, cfg)
            rep = q.report(
                store,
                filt,
                bucket=bucket,  # type: ignore[arg-type]
                chat_monthly_usd=cfg.spend_caps.chat_monthly_usd,
                month=sp.month_window(),  # the month the caps count
                models=cfg.models,  # #170: prices the flat-fee plan calls
                tz=sp.tz,
            )
            return rep, q.filter_options(store)
        finally:
            store.close()

    def page(request: Request) -> Response:
        try:
            rep, opts = load(request)
        except BadRequest as err:
            body = f'<h1>foreman-inator metrics</h1><p class="error">{e(str(err))}</p>'
            return HTMLResponse(render_page("Bad filter", body, nav=nav), 400)
        except (FileNotFoundError, sqlite3.OperationalError):
            body = "<h1>foreman-inator metrics</h1><p>No database yet: run the worker first.</p>"
            return HTMLResponse(render_page("No data", body, nav=nav), 503)
        reading = res.load(resources_path) if resources_path is not None else None
        return HTMLResponse(
            render_report(rep, opts, nav=nav, resources=reading, show_local=show_local)
        )

    def api(request: Request) -> Response:
        try:
            rep, opts = load(request)
        except BadRequest as err:
            return JSONResponse({"error": str(err)}, 400)
        except (FileNotFoundError, sqlite3.OperationalError):
            return JSONResponse({"error": "no database yet"}, 503)
        report = jsonable(rep)
        for point, span in zip(report["trend"], trend_spans(rep, local_today()), strict=True):
            point["bucket_end"] = span.end.isoformat()
            point["partial"] = span.partial
        return JSONResponse({"report": report, "options": jsonable(opts)})

    return [Route("/", page, methods=["GET"]), Route("/api/metrics", api, methods=["GET"])]


def create_app(
    store_path: str | Path,
    *,
    extra_routes: Sequence[BaseRoute] = (),
    nav: Sequence[tuple[str, str]] = (),
    resources_path: str | Path | None = None,
    config: Any = None,
    on_shutdown: Sequence[Callable[[], Any]] = (),
) -> ASGIApp:
    """The metrics app. ``extra_routes`` and ``nav`` are for later pages (#29);
    ``resources_path`` adds the resource block to the main page (#60); ``config`` is for
    the spend block's chat sub-cap; ``on_shutdown`` runs when the server stops (the chat
    manager's ``shutdown``, wave 21)."""
    routes = metrics_routes(store_path, nav=nav, resources_path=resources_path, config=config)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            for fn in on_shutdown:
                try:
                    await run_in_threadpool(fn)
                except Exception:  # noqa: BLE001 - one failing hook must not skip the rest
                    log.exception("metrics shutdown hook failed")

    app = Starlette(routes=[*routes, *extra_routes], lifespan=lifespan)
    return LoopbackHostOnly(app)


# --- milestone 4 pages (#29) -----------------------------------------------------------

#: Nav links of the pages ``full_app`` adds (the trace view's first).
M4_NAV: tuple[tuple[str, str], ...] = (
    ("/traces", "Traces"),
    ("/failures", "Failure steps"),
    ("/experiments", "Experiments"),
    ("/resources", "Resources"),
)


def _steps_table(rows: Sequence[q.FailureSteps]) -> str:
    if not rows:
        return '<p class="empty">No kickbacks yet.</p>'
    labels = sorted({k for r in rows for k in r.steps})
    head = "".join(f"<th>{e(lb)}</th>" for lb in labels)
    body = "".join(
        f"<tr><td>{e(r.variant_id)}</td>"
        + "".join(f"<td>{r.steps.get(lb, 0)}</td>" for lb in labels)
        + f"<td>{r.total}</td><td>{fmt_rate(r.unlabeled_share)}</td></tr>"
        for r in rows
    )
    total = sum(r.total for r in rows)
    unlabeled = q.Rate(sum(r.unlabeled for r in rows), total)
    return (
        f'<p class="headline">Unlabeled: {fmt_rate(unlabeled)} of {total} kickback(s)</p>'
        '<div class="scroll"><table><tr><th>Writer variant</th>'
        f"{head}<th>Kickbacks</th><th>Unlabeled</th></tr>{body}</table></div>"
    )


def _misses_table(rows: Sequence[q.ReviewerMisses]) -> str:
    if not rows:
        return '<p class="empty">No judged AI approvals yet.</p>'
    body = "".join(f"<tr><td>{e(r.variant_id)}</td><td>{fmt_rate(r.rate)}</td></tr>" for r in rows)
    return (
        '<div class="scroll"><table><tr><th>Reviewer variant</th>'
        "<th>reviewer_miss (of its judged approvals)</th></tr>"
        f"{body}</table></div>"
    )


def render_failures(
    writers: Sequence[q.FailureSteps],
    reviewers: Sequence[q.ReviewerMisses],
    *,
    nav: Sequence[tuple[str, str]] = (),
) -> str:
    body = (
        "<h1>Failure steps per variant</h1>"
        '<p class="lede">Where kicked-back attempts went wrong, as labeled from their '
        "recordings (SPEC Tracing). Failed exploration attempts and dropped tickets are left "
        "out; reviewer_miss is charged to the reviewer that approved the change.</p>"
        "<h2>Writer variants</h2>"
        + _steps_table(writers)
        + "<h2>Reviewer variants</h2>"
        + _misses_table(reviewers)
    )
    return render_page("Failure steps", body, nav=nav)


def _experiment_rows(store: Store, min_cases: int, min_sample: int) -> list[dict[str, str]]:
    from foreman_inator.experiments import replay_runner as rr
    from foreman_inator.experiments import shadow

    out = []
    for x in reversed(store.list_experiments()):
        result = ""
        if x.mode == "replay":
            try:
                c = rr.compare(store, x.id, min_cases=min_cases)
                result = (
                    f"replay {c.state}{f' ({c.stop_reason})' if c.stop_reason else ''}: "
                    f"{c.verdict} ({c.reason}); {c.scored_cases}/{c.total_cases} cases, "
                    f"{c.wins} won, {c.losses} lost, {c.ties} tied"
                )
            except LookupError:
                result = "no replay run"
        elif x.mode == "shadow" and x.role == "reviewer":
            cmp_ = shadow.score_experiment(store, x.id)
            j = shadow.judge_live(cmp_, min_sample=min_sample)
            result = (
                f"live {j.status}: {cmp_.paired} paired, {j.decided_pairs} decided by you "
                f"(of {min_sample})" + (f"; {'; '.join(j.reasons)}" if j.reasons else "")
            )
        out.append(
            {
                "id": str(x.id),
                "role": x.role,
                "mode": x.mode,
                "status": x.status,
                "champion": x.champion_variant,
                "challenger": x.challenger_variant,
                "dates": f"{x.started_at:%Y-%m-%d}"
                + (f" → {x.ended_at:%Y-%m-%d}" if x.ended_at else ""),
                "result": result,
            }
        )
    return out


def render_experiments(
    champions: Sequence[str], rows: Sequence[dict[str, str]], *, nav: Sequence[tuple[str, str]]
) -> str:
    cols = ("id", "role", "mode", "status", "champion", "challenger", "dates", "result")
    names = ("#", "Role", "Mode", "Status", "Champion", "Challenger", "Dates", "Result")

    def table(items: Sequence[dict[str, str]]) -> str:
        if not items:
            return '<p class="empty">None.</p>'
        head = "".join(f"<th>{n}</th>" for n in names)
        body = "".join(
            "<tr>" + "".join(f"<td>{e(r[c])}</td>" for c in cols) + "</tr>" for r in items
        )
        return f'<div class="scroll"><table><tr>{head}</tr>{body}</table></div>'

    champs = "".join(f"<li>{e(line)}</li>" for line in champions)
    body = (
        "<h1>Experiments</h1>"
        '<p class="lede">A challenger becomes champion only after it wins on replay and '
        "holds up live, and only when you run <code>fman experiment promote</code>.</p>"
        '<p><a href="/experiments/manage">Start, stop, propose or promote experiments</a></p>'
        f"<h2>Champions</h2><ul>{champs}</ul>"
        "<h2>Running</h2>"
        + table([r for r in rows if r["status"] == "running"])
        + "<h2>Ended</h2>"
        + table([r for r in rows if r["status"] != "running"])
    )
    return render_page("Experiments", body, nav=nav)


def m4_routes(
    store_path: str | Path,
    *,
    min_cases: int = 10,
    min_sample: int = 30,
    nav: Sequence[tuple[str, str]] = M4_NAV,
) -> list[BaseRoute]:
    """``GET /failures`` and ``GET /experiments`` (read-only, from a read-only store)."""

    def no_db() -> Response:
        body = "<h1>foreman-inator</h1><p>No database yet: run the worker first.</p>"
        return HTMLResponse(render_page("No data", body, nav=nav), 503)

    def failures(request: Request) -> Response:
        try:
            store = open_store(store_path)
        except (FileNotFoundError, sqlite3.OperationalError):
            return no_db()
        try:
            html_ = render_failures(
                q.failure_steps_by_variant(store), q.reviewer_misses_by_variant(store), nav=nav
            )
        finally:
            store.close()
        return HTMLResponse(html_)

    def experiments(request: Request) -> Response:
        from foreman_inator.experiments import variants

        try:
            store = open_store(store_path)
        except (FileNotFoundError, sqlite3.OperationalError):
            return no_db()
        try:
            champions = variants.status_lines(store)
            rows = _experiment_rows(store, min_cases, min_sample)
        finally:
            store.close()
        return HTMLResponse(render_experiments(champions, rows, nav=nav))

    return [
        Route("/failures", failures, methods=["GET"]),
        Route("/experiments", experiments, methods=["GET"]),
    ]


def full_app(
    store_path: str | Path,
    *,
    recordings_dir: str | Path,
    traces_dir: str | Path | None,
    config: Any = None,
    resources_path: str | Path | None = None,
    chat_manager: ChatManagerFactory | None = None,
) -> ASGIApp:
    """The page ``fman metrics`` serves: the metrics page, the trace view (#28), the
    failure-step and experiment pages and ``/resources`` (#60, from ``resources_path``,
    default ``<home>/run/resources.json``), ``/settings`` (#73), ``/tiers`` (#74),
    ``/activity`` (#76) with its Retry button (#79) and ``/chat`` (#75, wave 21), all
    behind the loopback guard and all sharing one nav.

    ``/chat``'s one ``ChatManager`` is built on first use by ``chat_manager()`` (a
    context manager; default ``chat_cli.default_manager(store_path)``, the same builder
    ``fman chat`` uses, over a writable store) and shut down (locks released, worktrees
    kept) when the app shuts down."""
    from foreman_inator.config import Config
    from foreman_inator.metrics import (
        activity_ui,
        chat_page,
        experiments_ui,
        settings_ui,
        tiers_ui,
        trace_view,
    )
    from foreman_inator.routing import escalation, explore

    cfg = config if config is not None else Config()
    nav = (  # #67 experiments, wave 18: settings #73, tiers #74, activity #76
        *M4_NAV,
        experiments_ui.NAV_ENTRY,
        activity_ui.NAV_ENTRY,
        settings_ui.NAV_ENTRY,
        tiers_ui.NAV_ENTRY,
        chat_page.NAV_ENTRY,  # wave 21: #75
    )
    chats = _ChatHolder(chat_manager or _default_chat_manager(store_path))
    res_path = resources_path if resources_path is not None else res.default_path()
    ladder = escalation.build_ladder(cfg.models)
    plain = trace_view.store_rows_for(
        store_path, ladder=ladder, recordings_dir=recordings_dir, traces_dir=traces_dir
    )

    def rows_for(ticket_id: int) -> Any:
        """The trace view's rows with the ticket's stored explore decision (#23)."""
        rows = plain(ticket_id)
        if rows is None:
            return None
        try:
            store = open_store(store_path)
        except (FileNotFoundError, sqlite3.Error):
            return rows
        try:
            t = rows.ticket
            flag = explore.decode(store.get_cursor(t.repo, explore.explore_cursor(t.id)))
        finally:
            store.close()
        return replace(rows, explore=flag) if flag != rows.explore else rows

    routes = [
        *trace_view.trace_routes(
            recordings_dir, traces_dir, store_path=store_path, ladder=ladder,
            rows_for=rows_for, nav=nav,
        ),
        *m4_routes(
            store_path,
            min_cases=cfg.experiments.min_cases,
            min_sample=cfg.experiments.live_min_sample,
            nav=nav,
        ),
        *resources_routes(res_path, nav=nav),
        # #67/#69: start, stop, cancel, promote and propose (POSTs behind forms.FormGuard).
        # config.toml per request (a model removed after start is not offered); the
        # startup config when the file is missing or cannot be read.
        *experiments_ui.routes(
            store_path, load_config=_per_request_config(cfg) if config is not None else None,
            nav=nav,
        ),
        *settings_ui.routes(store_path, nav=nav),  # #73: edit config.toml (FormGuard)
        *tiers_ui.routes(store_path, nav=nav),  # #74: models per tier (FormGuard)
        # #76: what runs now; #79: its Retry button (FormGuard). config.toml is read per
        # request (like /settings and /tiers), so Retry decides with the current models/caps.
        *activity_ui.routes(
            store_path,
            load_config=None,
            nav=nav,
            resources_path=res_path,
            traces_dir=traces_dir,
            api_factory=retry_github,
        ),
        # #75 (wave 21): the chat page; its manager is built on first use (FormGuard POSTs).
        *chat_page.routes(store_path, manager_factory=chats.get, nav=nav),
    ]  # fmt: skip
    return create_app(
        store_path, extra_routes=routes, nav=nav, resources_path=res_path, config=cfg,
        on_shutdown=(chats.close,),
    )  # fmt: skip


#: Builds the ``/chat`` page's ``ChatManager`` as a context manager (exit = shutdown).
ChatManagerFactory = Callable[[], contextlib.AbstractContextManager[Any]]


def _default_chat_manager(store_path: str | Path) -> ChatManagerFactory:
    def build() -> contextlib.AbstractContextManager[Any]:
        from foreman_inator.chat_cli import default_manager

        return default_manager(store_path)

    return build


class _ChatHolder:
    """The metrics process's one chat manager: entered on first ``get``, exited (its
    ``shutdown``) by ``close`` when the app shuts down. A failed build is not kept, so
    the next request tries again (the page shows "chat is unavailable" meanwhile)."""

    def __init__(self, factory: ChatManagerFactory) -> None:
        self._factory = factory
        self._stack: contextlib.ExitStack | None = None
        self._manager: Any = None
        self._lock = threading.Lock()

    def get(self) -> Any:
        with self._lock:
            if self._stack is None:
                stack = contextlib.ExitStack()
                self._manager = stack.enter_context(self._factory())
                self._stack = stack
            return self._manager

    def close(self) -> None:
        with self._lock:
            stack, self._stack, self._manager = self._stack, None, None
        if stack is not None:
            stack.close()


def _per_request_config(startup: Any) -> Any:
    """A loader that reads config.toml on each call (like /settings, /tiers and
    /activity), falling back to ``startup`` when the file is missing or invalid."""
    from foreman_inator import config as config_mod
    from foreman_inator import paths

    def load() -> Any:
        path = paths.config_path()
        if not path.exists():
            return startup
        try:
            return config_mod.load(path)
        except config_mod.ConfigError as exc:
            log.warning("experiments page: config.toml unreadable (%s); using startup config", exc)
            return startup

    return load


def retry_github(cfg: Any) -> Any:
    """The GitHub client ``fman retry`` builds (``/activity``'s Retry, #79): None without
    App credentials, or when GitHub cannot be reached (only a dropped ticket needs it)."""
    from foreman_inator import paths

    key_path = paths.app_key_path()
    if cfg.app_id is None or not cfg.installation_ids or not key_path.exists():
        return None
    from foreman_inator.worker_run import build_github

    try:
        return build_github(cfg, key_path)
    except Exception as exc:  # noqa: BLE001 - flagged tickets retry without it
        log.warning("retry: GitHub not reachable: %s", type(exc).__name__)
        return None


def metrics_url(host: str, port: int, **params: str) -> str:
    query = urlencode({k: v for k, v in params.items() if v})
    shown = f"[{host}]" if ":" in host else host
    return f"http://{shown}:{port}/" + (f"?{query}" if query else "")


# --- serving --------------------------------------------------------------------------


class MetricsServer:
    """Serve the page on loopback from a background thread (the worker) or in the
    foreground (``run``, for ``fman metrics``). ``port=0`` picks a free port."""

    def __init__(
        self,
        store_path: str | Path,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        app: ASGIApp | None = None,
    ) -> None:
        if not is_loopback(host):
            raise ValueError("the metrics page binds to loopback only (127.0.0.1 or ::1)")
        self.host, self.port = host, port
        self.app = app or create_app(store_path)
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None

    @property
    def url(self) -> str:
        return metrics_url(self.host, self.port)

    def _bind(self) -> tuple[uvicorn.Server, socket.socket]:
        family = socket.AF_INET6 if ":" in self.host.strip("[]") else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host.strip("[]"), self.port))
        sock.listen(128)
        self.port = sock.getsockname()[1]
        cfg = uvicorn.Config(
            self.app,
            log_level="warning",
            lifespan="on",  # wave 21: the app's shutdown ends the chat manager
            access_log=False,
            timeout_graceful_shutdown=2,
        )
        return uvicorn.Server(cfg), sock

    def run(self) -> None:
        """Serve in the foreground until interrupted (Ctrl-C)."""
        server, sock = self._bind()
        try:
            server.run(sockets=[sock])
        finally:
            sock.close()

    def start(self, timeout: float = 10.0) -> MetricsServer:
        if self._thread is not None:
            return self
        self._server, self._sock = self._bind()
        server, sock = self._server, self._sock
        self._thread = threading.Thread(
            target=lambda: asyncio.run(server.serve(sockets=[sock])),
            name="fman-metrics",
            daemon=True,
        )
        self._thread.start()
        deadline = time.monotonic() + timeout
        while not server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                self.stop()
                raise RuntimeError("metrics server failed to start")
            time.sleep(0.01)
        return self

    def stop(self, timeout: float = 10.0) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout)
        if self._sock is not None:
            self._sock.close()
        self._server = self._thread = self._sock = None

    def __enter__(self) -> MetricsServer:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


def serve(
    store_path: str | Path,
    *,
    port: int = DEFAULT_PORT,
    host: str = DEFAULT_HOST,
    config: Any = None,
    recordings_dir: str | Path | None = None,
    traces_dir: str | Path | None = None,
) -> None:
    """Serve the metrics page in the foreground (``fman metrics``). Loopback only. With
    ``recordings_dir``, the trace view and the failure-step and experiment pages too."""
    app = None
    if recordings_dir is not None:
        app = full_app(
            store_path, recordings_dir=recordings_dir, traces_dir=traces_dir, config=config
        )
    MetricsServer(store_path, host=host, port=port, app=app).run()


__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "BadRequest",
    "LoopbackHostOnly",
    "MetricsServer",
    "create_app",
    "fmt_bytes",
    "full_app",
    "has_local_writer",
    "is_loopback",
    "line_chart",
    "metrics_routes",
    "m4_routes",
    "metrics_url",
    "open_store",
    "parse_filter",
    "render_page",
    "render_report",
    "render_resources",
    "render_resources_block",
    "resources_routes",
    "serve",
]
