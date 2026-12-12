"""One plan before a small or normal ticket's first attempt (GH #164).

A ticket the router itself sends to tier 1 or 2 gets, before its first attempt, one call
to the tier 3 model through the model proxy (``proxy.context(label="plan")``, so a cloud
call is a traced ``llm.call`` inside the spend caps): the issue goes in and a short plan
comes out. The worker stores the plan with the ticket (the ``plan:<ticket>`` cursor,
``lifecycle.plan_cursor``) and the writer's prompt shows it on every attempt. Nothing
here writes to GitHub or the store; ``worker_route`` wires the pieces:

* ``eligible(route)``: the router's own pick is tier 1 or 2. Never a ``tier:N`` label (an
  explicit route), never a router fallback, never tier 3 (the router's ``large``: that
  ticket gets the split proposal instead, ``decompose``).
* ``skip_reason(...)``: the cheap, offline reasons not to plan (turned off, a paired
  ticket, no tier 3 model, a cloud tier 3 model on a repo that may not use cloud models).
* ``file_list(paths, about=...)``: the repository's tracked paths for the planner, the
  files that share the issue's words first. Names only: no file is ever read.
* ``build_messages(...)``: the planner's messages from the ``plan-v1`` template.
* ``write(ticket, ...) -> Plan | Skipped``: one call inside a ``plan`` span, with the
  prompt version (``plan-v1@<hash[:8]>``) on it. The per-attempt budget (#58) is checked
  before anything is sent, on the proxy's own estimate. Never raises; any failure is
  ``Skipped`` with a ``plan fallback:`` reason, and the ticket starts as it would have
  without a plan.

What the planner reads is the issue (title and body), the comments allowed users left on
it and the answers to the clarify questions (#44), and the file list. The last three are
optional: the caller passes what it could read, each is left out or says so when missing,
and each is bounded.

The plan is a model's text about an untrusted issue. ``parse_answer`` keeps readable
text only (no control characters, no BEGIN/END look-alikes, bounded), and the writer
prompt shows it inside its own BEGIN/END section, which the writer's rules call
untrusted. It is never part of that prompt's trusted head or tail (``prompt.trusted_parts``).
"""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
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
from foreman_inator.tickets.prompt import PLAN_BUDGET, clip_head, clip_tail, defuse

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
COMMENTS_BUDGET = 4_000  # the comments; the newest are kept
CLARIFICATION_BUDGET = 6_000  # the clarify answers (#44); the first questions are kept
FILES_BUDGET = 6_000  # the whole file list
LAYOUT_BUDGET = 600  # its first line: the top-level folders
FILE_PATH_BUDGET = 200  # one path
MAX_ANSWER_CHARS = 4 * PLAN_BUDGET  # a longer answer is a runaway, whatever it says
MAX_FILES = 20_000  # paths ranked at most; a longer list is sampled evenly first
MAX_KEYWORDS = 40  # words of the issue that a file name is matched against

#: The template sections that may follow the issue, in order (each left out when the
#: template has no such section; comments and clarification also when there is no text).
EXTRA_SECTIONS = ("comments", "clarification", "files")
#: What the ``files`` section says when the repository's file list could not be read.
NO_FILES_TEXT = "(no file list is available for this repository)"
_NOT_SHOWN = "[... {n} more file(s) not shown ...]"
MARKER_ROOM = 60  # characters of FILES_BUDGET kept free for that marker

_SECTION = re.compile(r"^<!-- section: ([a-z_]+) -->$", re.MULTILINE)
_THINK = re.compile(r"^\s*<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"^`{3,}[a-zA-Z]*\s*\n(.*)\n`{3,}$", re.DOTALL)
_WORD = re.compile(r"[a-z][a-z0-9]{2,}")  # a word of the issue
_PART = re.compile(r"[a-z0-9]+")  # a run of one file or folder name ("worker_route.py")

#: Words that say nothing about which file an issue is about: grammar, and the words
#: every issue has (``file``, ``test``, ``step``, ...). Stems, like ``_keywords``' output.
_STOP_WORDS = frozenset(
    """
    about above after again against all almost along already also although always among
    and any anyone anything are around back be because been before being below between
    both but by can cannot could did do does doing done down during each either else
    enough even ever every everyone everything few first for former from get gets got had
    has have having he her here hers herself him himself his how however if in into is it
    its itself just last least less let like made make many may me might more most much
    must my near need neither never next none nor not now of off often on once one only
    onto or other others our ours out over own per perhaps please rather same seem seemed
    seems seen several shall she should since so some someone something still such than
    that the their theirs them themselves then there therefore these they this those
    though through thus to together too under until up upon us used uses using very was
    way we well went were what whatever when where whether which while who whom whose why
    will with within without would yes yet you your yours
    add added adds bug bugs change changed changes code codes create created creates
    current currently example examples expect expected feature file files fix fixed fixes
    implement implemented implements issue issues new remove removed removes repo repos
    repository request requested step steps test tested testing tests update updated updates
    """.split()  # noqa: SIM905 - a word block is easier to read and check
)

#: Folder names whose contents no issue is about (dependencies, build output, tool caches).
_NOISE_DIRS = frozenset(
    (
        "node_modules",
        "vendor",
        "venv",
        ".venv",
        "__pycache__",
        "site-packages",
        ".git",
        ".hg",
        ".svn",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".gradle",
        "dist",
        "build",
        "target",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".cache",
        "coverage",
        ".idea",
        ".vscode",
    )
)
#: Lock files and OS litter by name (those not ending in ``.lock``).
_NOISE_NAMES = frozenset(
    (
        "package-lock.json",
        "packages.lock.json",
        "pnpm-lock.yaml",
        "bun.lockb",
        "gradle.lockfile",
        ".DS_Store",
        "Thumbs.db",
    )
)
#: Suffixes of files no issue edits: lock files, compiled code, images, fonts, media,
#: archives, source maps, editor backups and patch leftovers.
_NOISE_SUFFIXES = tuple(
    """
    .lock .pyc .pyo .pyd .so .dylib .dll .exe .o .a .lib .class .jar .wasm .node .beam
    .png .jpg .jpeg .gif .webp .ico .bmp .tif .tiff .psd .ttf .otf .woff .woff2 .eot
    .mp3 .mp4 .wav .ogg .webm .mov .avi .mkv .flac .zip .tar .gz .tgz .bz2 .xz .7z .rar
    .whl .map .orig .rej .bak .swp .swo
    """.split()  # noqa: SIM905 - a word block is easier to read and check
)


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


def _bounded(text: str | None, budget: int, *, newest: bool = False) -> str:
    """Optional input text fitted to ``budget`` characters (``newest``: keep the end,
    like the writer prompt's comments; else the start, like its clarification); "" when
    there is none."""
    if not text or not text.strip():
        return ""
    return (clip_tail if newest else clip_head)(text.strip(), budget)


def build_messages(
    *,
    repo: str,
    title: str,
    body: str,
    template: PromptRef,
    comments: str | None = None,
    clarification: str | None = None,
    files: Sequence[str] | None = None,
) -> list[dict[str, str]]:
    """The chat messages: the system rules, then one user message with the fenced,
    defused, bounded issue and, when the template has the section, what else there is to
    read, each in its own BEGIN/END fence, then the closing ``ask`` section.

    ``comments`` is ``prompt.issue_comments_text``'s result (left out when blank) and
    ``clarification`` the stored answers to the clarify questions (likewise). ``files`` is
    the repository's tracked paths, ordered for the issue by ``file_list``, or None when
    the list could not be read (the section then says so). Nothing substituted into the
    template is scanned again, so a ``$`` in the issue, a comment or a path stays a ``$``.
    """
    s = _sections(template.text)
    parts = [
        s["user"].substitute(
            repo=defuse(clip_head(repo, TITLE_BUDGET)),
            issue_title=defuse(clip_head(title, TITLE_BUDGET).replace("\n", " ")),
            issue_body=defuse(clip_head(body, ISSUE_BODY_BUDGET)).strip() or "(no description)",
        )
    ]
    extras = {
        "comments": _bounded(comments, COMMENTS_BUDGET, newest=True),
        "clarification": _bounded(clarification, CLARIFICATION_BUDGET),
        "files": file_list(files, about=f"{title}\n{body}"),
    }
    for name in EXTRA_SECTIONS:
        if name in s and extras[name]:
            parts.append(s[name].substitute(**{name: defuse(extras[name])}))
    if "ask" in s:
        parts.append(s["ask"].substitute())
    return [
        {"role": "system", "content": s["system"].substitute(max_lines=MAX_LINES)},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


# --------------------------------------------------------------------------- file list


def file_list(paths: Sequence[str] | None, *, about: str, budget: int = FILES_BUDGET) -> str:
    """The repository's tracked paths for the planner, or ``NO_FILES_TEXT`` when the list
    could not be read (``paths`` is None).

    One ``- path`` line per file (clean: no control characters, forged BEGIN/END markers
    defused, at most ``FILE_PATH_BUDGET`` characters), after a first line with the total
    and the top-level folders. The files that share the issue's words (``_keywords`` of
    ``about``) come first (``_rank``); files no issue is about are left out while others
    remain (``_listable``). The text fits ``budget``, ending with a count of the files
    that did not fit."""
    if paths is None:
        return NO_FILES_TEXT
    clean = sorted({defuse(_clean_path(p)) for p in paths} - {""})
    if not clean:
        return "No files found."
    listed = [p for p in clean if _listable(p)] or clean
    if len(listed) > MAX_FILES:
        listed = listed[:: math.ceil(len(listed) / MAX_FILES)]
    lines = [clip_head(_layout(clean), LAYOUT_BUDGET), ""]
    used = len(lines[0]) + 2
    ranked = _rank(listed, about=about)
    for i, path in enumerate(ranked):
        line = f"- {clip_head(path, FILE_PATH_BUDGET)}"
        if i and used + len(line) + 1 > budget - MARKER_ROOM:
            lines.append(_NOT_SHOWN.format(n=len(ranked) - i))
            break
        lines.append(line)
        used += len(line) + 1
    return clip_head("\n".join(lines), budget)


def _clean_path(path: str) -> str:
    """A path as one plain line: control, format and line-separator characters dropped
    (a line break in a file name would add a line to the list)."""
    return "".join(
        ch for ch in str(path) if unicodedata.category(ch)[0] != "C" and ch not in "\u2028\u2029"
    ).strip()


def _listable(path: str) -> bool:
    """False for files no issue is about: dependencies and build output, lock files,
    compiled code, images, fonts, media, archives, editor backups."""
    parts = path.split("/")
    name = parts[-1].lower()
    if any(part.lower() in _NOISE_DIRS for part in parts[:-1]):
        return False
    if name in _NOISE_NAMES or name.endswith("~") or ".min." in name:
        return False
    return not name.endswith(_NOISE_SUFFIXES)


def _layout(paths: Sequence[str]) -> str:
    """``"312 tracked file(s). Top level: docs (5), src (120), tests (185), README.md"``:
    the top-level folders by name with their file counts, then the top-level files."""
    counts: dict[str, int] = {}
    loose: list[str] = []
    for p in paths:
        top, sep, _ = p.partition("/")
        if sep:
            counts[top] = counts.get(top, 0) + 1
        else:
            loose.append(top)
    entries = [f"{name} ({n})" for name, n in sorted(counts.items())]
    return f"{len(paths)} tracked file(s). Top level: " + ", ".join([*entries, *loose])


def _stem(word: str) -> str:
    """One noun stem for an issue's word and a path part alike: ``entries`` → ``entry``,
    ``tests`` → ``test``; ``class``, ``status`` and ``analysis`` stay as they are."""
    if len(word) > 4 and word.endswith("ies"):
        return f"{word[:-3]}y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _keywords(about: str) -> list[str]:
    """Up to ``MAX_KEYWORDS`` stemmed words of the issue, without stop words, in order of
    appearance: the words a file name is matched against."""
    out: list[str] = []
    for word in _WORD.findall(about.lower().replace("'", "")):
        keyword = _stem(word)
        if len(keyword) >= 3 and keyword not in _STOP_WORDS and keyword not in out:
            out.append(keyword)
            if len(out) == MAX_KEYWORDS:
                break
    return out


def _hits(keyword: str, parts: Sequence[str]) -> bool:
    """A keyword is found in a name's parts when one equals it, or, for words of four
    letters or more, when one contains the other (``route`` in ``worker_route.py``,
    ``writer`` for ``write``)."""
    if keyword in parts:
        return True
    return len(keyword) >= 4 and any(
        len(part) >= 4 and (keyword in part or part in keyword) for part in parts
    )


def _found(keywords: Sequence[str], name: str) -> set[str]:
    """The keywords found in one file or folder name."""
    parts = [_stem(part) for part in _PART.findall(name.lower())]
    return {k for k in keywords if _hits(k, parts)}


def _score(path: str, keywords: Sequence[str], folders: dict[str, set[str]]) -> int:
    """How much a file is about the issue: 2 per keyword found in the file's own name,
    1 per keyword found only in the folders above it. ``folders`` caches those sets."""
    folder, _, name = path.rpartition("/")
    if folder not in folders:
        folders[folder] = _found(keywords, folder)
    own = _found(keywords, name)
    return 2 * len(own) + len(folders[folder] - own)


def _rank(paths: Sequence[str], *, about: str) -> list[str]:
    """``paths`` (sorted) with the files most about the issue first. Files with the same
    score (``_score``) keep a shallow-before-deep order and are spread round-robin over
    their folders (``_spread``), so one big folder cannot fill the list first."""
    keywords = _keywords(about)
    bands: dict[int, list[str]] = {}
    folders: dict[str, set[str]] = {}
    for p in paths:
        bands.setdefault(_score(p, keywords, folders), []).append(p)
    out: list[str] = []
    for score in sorted(bands, reverse=True):
        out.extend(_spread(sorted(bands[score], key=lambda p: (p.count("/"), p))))
    return out


def _spread(items: Sequence[str]) -> list[str]:
    """Round-robin over the files' immediate folders (each folder's files in the order
    given), so no folder's files all come before another's."""
    groups: dict[str, list[str]] = {}
    for p in items:
        groups.setdefault(p.rpartition("/")[0], []).append(p)
    out: list[str] = []
    nth = 0
    while len(out) < len(items):
        for group in groups.values():
            if nth < len(group):
                out.append(group[nth])
        nth += 1
    return out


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
    comments: str | None = None,
    clarification: str | None = None,
    files: Sequence[str] | None = None,
) -> Outcome:
    """Write the plan for ``ticket`` (anything with ``title``, ``request``, ``repo``).
    One model call, inside a ``plan`` span; never raises. ``proxy`` / ``base_url`` /
    ``watch`` / ``cold_load_allowance`` work as in ``routing.route``.

    ``comments``, ``clarification`` and ``files`` are what else the planner reads
    (``build_messages``); none, some or all may be given."""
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
            comments=comments,
            clarification=clarification,
            files=files,
        )
        attrs = {
            "plan.result": "written" if isinstance(result, Plan) else "skipped",
            "plan.reason": result.reason if isinstance(result, Skipped) else None,
            "plan.chars": len(result.text) if isinstance(result, Plan) else 0,
            "plan.files": len(files) if files is not None else None,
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
    comments: str | None,
    clarification: str | None,
    files: Sequence[str] | None,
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
            comments=comments,
            clarification=clarification,
            files=files,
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
    "CLARIFICATION_BUDGET",
    "COMMENTS_BUDGET",
    "DEFAULT_COLD_LOAD_ALLOWANCE",
    "DEFAULT_ENABLED",
    "DEFAULT_TIMEOUT",
    "EXTRA_SECTIONS",
    "FILES_BUDGET",
    "ISSUE_BODY_BUDGET",
    "MAX_ANSWER_CHARS",
    "MAX_FILES",
    "MAX_KEYWORDS",
    "MAX_LINES",
    "MAX_TOKENS",
    "NO_FILES_TEXT",
    "PLAN_PROMPT_NAME",
    "PLAN_TIER",
    "PROXY_LABEL",
    "SPAN_NAME",
    "TITLE_BUDGET",
    "Outcome",
    "Plan",
    "PlanError",
    "Skipped",
    "build_messages",
    "eligible",
    "file_list",
    "load_plan_template",
    "parse_answer",
    "planner_for",
    "skip_reason",
    "write",
]
