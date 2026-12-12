"""One plan before a small or normal ticket's first attempt (GH #164).

A ticket the router itself sends to tier 1 or 2 gets, before its first attempt, one call
to the tier 3 model through the model proxy (``proxy.context(label="plan")``, so a cloud
call is a traced ``llm.call`` inside the spend caps): the issue's title and body go in
and a short plan comes out. The worker stores the plan with the ticket (the
``plan:<ticket>`` cursor, ``lifecycle.plan_cursor``) and the writer's prompt shows it on
every attempt. Nothing here writes to GitHub or the store; ``worker_route`` wires the
pieces:

* ``eligible(route)``: the router's own pick is tier 1 or 2. Never a ``tier:N`` label (an
  explicit route), never a router fallback, never tier 3 (the router's ``large``: that
  ticket gets the split proposal instead, ``decompose``).
* ``skip_reason(...)``: the cheap, offline reasons not to plan (turned off, a paired
  ticket, no tier 3 model, a cloud tier 3 model on a repo that may not use cloud models).
* ``write(ticket, ...) -> Plan | Skipped``: one call inside a ``plan`` span, with the
  prompt version (``plan-v1@<hash[:8]>``) on it. The per-attempt budget (#58) is checked
  before anything is sent, on the proxy's own estimate. Never raises; any failure is
  ``Skipped`` with a ``plan fallback:`` reason, and the ticket starts as it would have
  without a plan.

The plan is a model's text about an untrusted issue. ``parse_answer`` keeps readable
text only (no control characters, no BEGIN/END look-alikes, bounded), and the writer
prompt shows it inside its own BEGIN/END section, which the writer's rules call
untrusted. It is never part of that prompt's trusted head or tail (``prompt.trusted_parts``).
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from importlib import resources
from string import Template
from typing import Any
from urllib.parse import urlparse

from fde_kit.prompts import PromptRef, load_prompt

from foreman_inator import tracing
from foreman_inator.config import (
    DEFAULT_ATTEMPT_BUDGET_USD,
    DEFAULT_ATTEMPT_MAX_INPUT_TOKENS_CLOUD,
    DEFAULT_ATTEMPT_MAX_INPUT_TOKENS_LOCAL,
    Config,
    ModelEndpoint,
)
from foreman_inator.routing import rules
from foreman_inator.tickets import decompose
from foreman_inator.tickets.prompt import PLAN_BUDGET, clip_head, defuse

log = logging.getLogger(__name__)

PLAN_PROMPT_NAME = "plan-v1"
SPAN_NAME = "plan"
PROXY_LABEL = "plan"
#: Module default for the ``plan_first_attempt`` config key.
DEFAULT_ENABLED = True
#: The tier whose model writes the plan; a ticket routed there is not planned.
PLAN_TIER = 3

DEFAULT_TIMEOUT = 180.0  # seconds, the whole call
DEFAULT_COLD_LOAD_ALLOWANCE = rules.DEFAULT_COLD_LOAD_ALLOWANCE
MAX_TOKENS = 2_500  # a plan of PLAN_BUDGET characters, plus hidden thinking
MAX_LINES = 50  # asked of the model (``$max_lines``); PLAN_BUDGET characters is what is kept

# Budgets (characters).
TITLE_BUDGET = 300
ISSUE_BODY_BUDGET = 12_000  # the whole ask
MAX_ANSWER_CHARS = 4 * PLAN_BUDGET  # a longer answer is a runaway, whatever it says

_SECTION = re.compile(r"^<!-- section: ([a-z_]+) -->$", re.MULTILINE)
_THINK = re.compile(r"^\s*<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"^`{3,}[a-zA-Z]*\s*\n(.*)\n`{3,}$", re.DOTALL)


# --------------------------------------------------------------------------- results


@dataclass(frozen=True, slots=True)
class Plan:
    """The plan the writer is shown: already cleaned and bounded (``parse_answer``)."""

    text: str
    planner: str | None = None  # config name of the model asked
    prompt_name: str | None = None
    prompt_hash: str | None = None

    @property
    def prompt_version(self) -> str | None:
        return _prompt_version(self.prompt_name, self.prompt_hash)


@dataclass(frozen=True, slots=True)
class Skipped:
    """No plan: the ticket starts as it would have without one. ``reason`` says why; a
    reason starting ``plan fallback:`` means a call was tried (or refused) and failed."""

    reason: str
    planner: str | None = None
    prompt_name: str | None = None
    prompt_hash: str | None = None

    @property
    def is_fallback(self) -> bool:
        return self.reason.startswith("plan fallback:")


Outcome = Plan | Skipped


class PlanError(Exception):
    """The answer could not be used; the message goes into the fallback reason."""


def _prompt_version(name: str | None, digest: str | None) -> str | None:
    return f"{name}@{digest[:8]}" if name and digest else None


def _always(_repo: str) -> bool:
    return True


# --------------------------------------------------------------------------- deciding


def eligible(route: Any) -> bool:
    """The router's own pick sends the ticket to tier 1 or 2. Never for a ``tier:N``
    override (an explicit route) or a router fallback, and never tier 3 (the router's
    ``large``: that ticket gets the split proposal instead)."""
    source = getattr(route, "source", None)
    tier = getattr(route, "tier", None)
    return (
        source in ("classifier", "knn")
        and getattr(route, "has_model", True)
        and isinstance(tier, int)
        and tier < PLAN_TIER
    )


def planner_for(models: Config | Iterable[ModelEndpoint]) -> ModelEndpoint | None:
    """The first configured tier 3 model (config order), or None."""
    eps = models.models if isinstance(models, Config) else tuple(models)
    return next((m for m in eps if m.tier == PLAN_TIER), None)


def skip_reason(
    *,
    repo: str,
    models: Config | Iterable[ModelEndpoint],
    enabled: bool = DEFAULT_ENABLED,
    paired: bool = False,
    cloud_allowed: Callable[[str], bool] = _always,
) -> str | None:
    """Why not to plan (no model call), or None to plan.

    ``paired``: the ticket is one side of an ``ab:pair`` (#16), which runs one route
    twice to compare two models, so it is planned like a ``tier:N`` route: not at all.
    ``cloud_allowed(repo)`` is False for a local-only repo (``repo_settings.cloud = 0``,
    #49): a cloud tier 3 model is then never sent the issue."""
    if not enabled:
        return "planning is off"
    if paired:
        return "a ticket in an ab:pair gets no plan"
    ep = planner_for(models)
    if ep is None:
        return f"no tier {PLAN_TIER} model configured to plan with"
    try:
        allowed = bool(cloud_allowed(repo))
    except Exception as exc:  # fail closed: an unreadable setting keeps the issue local
        log.warning("plan: cloud check for %s raised %s; treating as local-only", repo, exc)
        allowed = False
    if ep.is_cloud and not allowed:
        return f"model {ep.name} is a cloud model and {repo} is local-only; not planning"
    return None


# --------------------------------------------------------------------------- template


def load_plan_template(name: str = PLAN_PROMPT_NAME) -> PromptRef:
    """Load the plan prompt from the package's ``prompts/`` folder (package data)."""
    folder = resources.files("foreman_inator") / "prompts"
    with resources.as_file(folder / f"{name}.md") as path:
        return load_prompt(str(path))


def _sections(text: str) -> dict[str, Template]:
    parts = _SECTION.split(text)
    out: dict[str, Template] = {}
    for name, body in zip(parts[1::2], parts[2::2], strict=True):
        if name in out:
            raise ValueError(f"plan template has section {name!r} twice")
        out[name] = Template(body.strip("\n"))
    missing = {"system", "user"} - set(out)
    if missing:
        raise ValueError(f"plan template lacks section(s) {sorted(missing)}")
    return out


def build_messages(
    *, repo: str, title: str, body: str, template: PromptRef
) -> list[dict[str, str]]:
    """The chat messages: system rules, then the fenced, defused, bounded issue."""
    s = _sections(template.text)
    system = s["system"].substitute(max_lines=MAX_LINES)
    user = s["user"].substitute(
        repo=defuse(clip_head(repo, TITLE_BUDGET)),
        issue_title=defuse(clip_head(title, TITLE_BUDGET).replace("\n", " ")),
        issue_body=defuse(clip_head(body, ISSUE_BODY_BUDGET)).strip() or "(no description)",
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


# --------------------------------------------------------------------------- parsing


def _clean(text: str) -> str:
    """Readable text only: no control or format characters but newline and tab, no
    trailing blanks, no runs of blank lines."""
    kept = [ch for ch in text.replace("\r\n", "\n") if ch in "\n\t" or not _is_control(ch)]
    lines = [line.rstrip() for line in "".join(kept).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _is_control(ch: str) -> bool:
    return unicodedata.category(ch)[0] == "C"


def parse_answer(text: Any) -> str:
    """The plan in the model's answer: one leading ``<think>`` block and one outer code
    fence removed, the rest cleaned (``_clean``), defused and bounded to ``PLAN_BUDGET``
    characters. Raises ``PlanError`` when there is no plan to use."""
    if not isinstance(text, str):
        raise PlanError("the model returned no text")
    if len(text) > MAX_ANSWER_CHARS:
        raise PlanError(f"the answer is over {MAX_ANSWER_CHARS} characters")
    answer = _THINK.sub("", text, count=1).strip()
    if not answer:
        raise PlanError("the model returned an empty answer")
    if answer.lower().startswith("<think"):
        raise PlanError("the model returned only its reasoning")
    fenced = _FENCE.match(answer)
    if fenced:
        answer = fenced.group(1)
    plan = _clean(answer)
    if not plan:
        raise PlanError("the model returned an empty answer")
    return defuse(clip_head(plan, PLAN_BUDGET))


# --------------------------------------------------------------------------- write


def write(
    ticket: Any,
    *,
    config: Config | Iterable[ModelEndpoint],
    proxy: rules.ProxyLike | None = None,
    base_url: str | None = None,
    planner: ModelEndpoint | None = None,
    cloud_allowed: Callable[[str], bool] = _always,
    timeout: float = DEFAULT_TIMEOUT,
    template: PromptRef | None = None,
    watch: rules.ModelWatch | None = None,
    cold_load_allowance: float = DEFAULT_COLD_LOAD_ALLOWANCE,
    attempt_budget_usd: float | None = DEFAULT_ATTEMPT_BUDGET_USD,
    max_input_tokens_cloud: int | None = DEFAULT_ATTEMPT_MAX_INPUT_TOKENS_CLOUD,
    max_input_tokens_local: int | None = DEFAULT_ATTEMPT_MAX_INPUT_TOKENS_LOCAL,
) -> Outcome:
    """Write the plan for ``ticket`` (anything with ``title``, ``request``, ``repo``).
    One model call, inside a ``plan`` span; never raises. ``proxy`` / ``base_url`` /
    ``watch`` / ``cold_load_allowance`` work as in ``routing.route``."""
    models = config.models if isinstance(config, Config) else tuple(config)
    with tracing.span(SPAN_NAME) as span:
        result = _write(
            ticket,
            models=models,
            proxy=proxy,
            base_url=base_url,
            planner=planner,
            cloud_allowed=cloud_allowed,
            timeout=timeout,
            template=template,
            watch=watch,
            cold_load_allowance=cold_load_allowance,
            limits=(attempt_budget_usd, max_input_tokens_cloud, max_input_tokens_local),
        )
        attrs = {
            "plan.result": "written" if isinstance(result, Plan) else "skipped",
            "plan.reason": result.reason if isinstance(result, Skipped) else None,
            "plan.chars": len(result.text) if isinstance(result, Plan) else 0,
            "plan.planner": result.planner,
            "plan.prompt_version": _prompt_version(result.prompt_name, result.prompt_hash),
        }
        for k, v in attrs.items():
            if v is not None:
                span.set_attribute(k, v)
    return result


def _write(
    ticket: Any,
    *,
    models: tuple[ModelEndpoint, ...],
    proxy: rules.ProxyLike | None,
    base_url: str | None,
    planner: ModelEndpoint | None,
    cloud_allowed: Callable[[str], bool],
    timeout: float,
    template: PromptRef | None,
    watch: rules.ModelWatch | None,
    cold_load_allowance: float,
    limits: tuple[float | None, int | None, int | None],
) -> Outcome:
    name: str | None = None
    digest: str | None = None
    ep = planner
    repo = str(getattr(ticket, "repo", "") or "")

    def fallback(why: str) -> Skipped:
        log.warning("plan fallback for ticket %s: %s", getattr(ticket, "id", "?"), why)
        return Skipped(
            reason=f"plan fallback: {why}",
            planner=ep.name if ep else None,
            prompt_name=name,
            prompt_hash=digest,
        )

    try:
        ref = template or load_plan_template()
        name, digest = ref.name, ref.sha256
        if ep is None:
            ep = planner_for(models)
        if ep is None:
            return fallback(f"no tier {PLAN_TIER} model configured")
        if ep.is_cloud:
            try:
                allowed = bool(cloud_allowed(repo))
            except Exception:
                allowed = False
            if not allowed:  # 7c and #49: a local-only repo's issue never leaves the Mac
                return fallback(f"model {ep.name} is a cloud model and the repo is local-only")
        messages = build_messages(
            repo=repo,
            title=str(getattr(ticket, "title", "") or ""),
            body=str(getattr(ticket, "request", "") or ""),
            template=ref,
        )
        pv = _prompt_version(name, digest)
        body = _body(ep, messages)
        over = decompose.budget_refusal(
            ep,
            body,
            attempt_budget_usd=limits[0],
            max_input_tokens_cloud=limits[1],
            max_input_tokens_local=limits[2],
        )
        if over is not None:
            return fallback(over)
        wait = (timeout, watch, cold_load_allowance)
        if proxy is not None:
            with proxy.context(label=PROXY_LABEL, prompt_version=pv) as ctx:
                raw = decompose._call(ctx.base_url, ep, body, pv, *wait)
        elif base_url is not None:
            if not rules._is_loopback(urlparse(base_url).hostname or ""):
                return fallback("base_url is not the local model proxy; refusing to send")
            raw = decompose._call(base_url, ep, body, pv, *wait)
        else:
            return fallback("no model proxy given")
        text = parse_answer(raw)
    except (PlanError, rules.RouterError) as exc:
        return fallback(str(exc))
    except Exception as exc:  # a plan must never take the worker down
        return fallback(f"error ({type(exc).__name__})")
    return Plan(text=text, planner=ep.name, prompt_name=name, prompt_hash=digest)


def _body(ep: ModelEndpoint, messages: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "model": ep.name,
        "messages": messages,
        "temperature": 0,
        "max_tokens": MAX_TOKENS,
        "stream": False,
    }


__all__ = [
    "DEFAULT_COLD_LOAD_ALLOWANCE",
    "DEFAULT_ENABLED",
    "DEFAULT_TIMEOUT",
    "ISSUE_BODY_BUDGET",
    "MAX_ANSWER_CHARS",
    "MAX_LINES",
    "MAX_TOKENS",
    "PLAN_PROMPT_NAME",
    "PLAN_TIER",
    "PROXY_LABEL",
    "SPAN_NAME",
    "Outcome",
    "Plan",
    "PlanError",
    "Skipped",
    "TITLE_BUDGET",
    "build_messages",
    "eligible",
    "load_plan_template",
    "parse_answer",
    "planner_for",
    "skip_reason",
    "write",
]
