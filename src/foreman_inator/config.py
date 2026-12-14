"""Typed ``config.toml`` with API keys held in the macOS Keychain.

The file lives at ``paths.config_path()``. It never holds a secret: a cloud
model names its key with a reference ``keychain:foreman-inator/<name>``, and
the key itself is stored with ``set_key(name, value)`` (CLI:
``fman config set-key <name>``) and read through ``keyring`` only when that
model is actually called (``ModelEndpoint.api_key()``).

Layout (every key optional; missing keys take the defaults below)::

    app_id = 123456
    app_slug = "foreman-inator-you"
    # opencode_bin = "/opt/homebrew/bin/opencode"  # OpenCode 2.5.x; default: opencode on PATH
    installation_ids = [7890]
    allowed_users = ["you"]
    repos = ["you/project"]
    poll_interval_seconds = 45
    reviewer_models = ["claude-opus", "glm"]
    max_parallel_per_repo = 1   # tickets worked at once per repo (file locks permit)
    max_open_prs_per_repo = 5   # open fman/ PRs per repo before a new PR waits; 0 = no cap (#77)
    router_timeout_seconds = 30
    writer_timeout_seconds = 1200  # one writer session; raise it for large repos
    sandbox = "on"       # on | off: model-written code runs under sandbox-exec (#40)
    clarify = true       # ask on a vague issue before working on it (#44)
    keep_awake = true    # macOS: no idle sleep while an attempt runs (caffeinate)
    recheck_on_base_move = true  # re-run a PR's checks when its base moves (#194)
    file_locks = "strict"  # strict | optimistic: overlapping tickets wait, or run and settle (#196)
    embedding_model = "embeddinggemma"   # kNN router (#23); local, never a writer rung
    # classifier_model = "inkling-2-mini"  # local model that only sorts issues (never a rung)
    # router_model = "glm"  # #179: the rules router asks it first (local model as fallback)
    knn_threshold = 50   # accepted tickets before the kNN start rule replaces the rules
    explore_rate = 0.10  # share of tickets started one tier lower (#23)
    failure_labels = true  # label every kickback's failure step (#27), local model
    attempt_budget_usd = 1.50   # one attempt's cloud spend; over it the ticket is handed over (#58)
    retention_days = 90  # `fman prune` and the worker's daily prune keep this long (#56)
    install_refill_cache = true  # refill an empty install cache from the base commit (#57)
    cold_load_timeout_seconds = 120  # extra wait when the clarity/router model is not loaded (#52)
    max_local_inference = 1  # local-model calls at once, process-wide (#34)
    classifier_router = true # #19: a trained router replaces kNN once it beats kNN held out
    classifier_min_tickets = 300 # accepted tickets before the classifier is trained at all
    status_comment = true    # #77: one status comment on the issue, edited while work runs
    status_label = false     # #77: also label the issue `fman:working` while it runs
    status_show_cost = false # #77: put the spend so far in the status comment
    # relay_url = "https://smee.io/<channel>"  # #15: webhook relay (nudges a poll)
    # relay_secret_ref = "keychain:foreman-inator/relay-webhook-secret"
    # relay_min_poll_gap_seconds = 15  # #15: floor between nudged polls (nudges coalesce)
    chat_local_wait_seconds = 5.0  # #71: a chat turn waits this long for the local slot
    chat_start_tier = 1      # #71: the tier a new chat session starts on
    # chat_turn_budget_usd = 1.50  # #71: one chat turn's cloud spend (default attempt_budget_usd)
    chat_idle_minutes = 30   # #71: an idle chat session ends after this (worktree kept)
    chat_max_sessions = 1    # #71: open chat sessions at once

    [experiments]        # replays (#25) and the shadow reviewer (#26), wave 9 (#29)
    run_budget_usd = 2.0
    min_cases = 10       # replay cases scored on both sides before a verdict
    live_min_sample = 30 # paired, user-decided PRs before "holds live" is judged
    nightly_hour = 2     # the launchd agent runs `fman experiment run --all` then
    proposer_holdout_days = 30   # #49: the proposer reads kickbacks older than this
    proposer_lookback_days = 90  # ... and no older than cutoff minus this
    proposer_model = ""          # #49: a tier 3 model name; "" = the first independent one
    fork_budget_usd = 1.0        # #18: cloud spend one `fman replay --fork` may use
    fork_writer_timeout_s = 1200 # #18: one fork's writer session

    [sandbox_network]    # per repo: "allow" opens outbound network for its verify + checks;
                         # "loopback" allows localhost only (tests with fake servers)
    "you/project" = "none"

    [sandbox_install]    # per repo (#45): "off" skips the dependency-install step
    "you/project" = "on" # (default on: sandboxed, network to ports 443/80 for base files)

    [rules_file]         # per repo (#38): one more rules file for the writer prompt
    "you/project" = "~/notes/project-rules.md"

    [spend_caps]
    daily_usd = 5.0
    monthly_usd = 50.0
    experiments_monthly_usd = 10.0
    chat_monthly_usd = 20.0  # #71: chat sessions' share of monthly_usd (option C)

    [[models]]           # one table per model; order inside a tier = try order
    name = "glm"
    tier = 2             # #70: tier 2 is open-weights cloud by default
    kind = "cloud"       # local | cloud
    model = "glm-5.4"
    base_url = "https://api.z.ai/api/coding/paas/v4"
    family = "glm"       # reviewer must be a different family from the writer
    api_key_ref = "keychain:foreman-inator/glm"
    # vision = true      # #71: may describe issue images for the writer
    # plan_usd_month = 18.0  # a flat-fee plan (GLM Coding Plan): calls skip the spend
    #                    # caps and are logged at list price to show what the plan saved
    # plan_tier = "lite" # #85: lite | pro | max: the plan's credit limits per 5 hours and
    #                    # per week; `fman status` shows estimated credits against them
    # plan_week_reset = "Saturday 00:19 +08:00"  # #175: when z.ai resets the plan's week
    #                    # (its dashboard shows the time in UTC+8): the weekly credits are
    #                    # counted from one reset to the next, not over 7 rolling days
    # wire = "openai"    # openai | anthropic: how OpenCode talks to it through the proxy
    #                    # (#52). "anthropic": the native Messages route, with prompt caching.
    # attempt_budget_usd = 3.0  # one attempt's cloud spend on this model (default: the
    #                    # global attempt_budget_usd); for a pricier model that needs room
    # max_output_tokens = 64000  # the most one writer reply may be, reasoning included
    # reasoning_effort = "high"  # writer and chat calls; unset = the provider's default
    #                    # (default: OpenCode's own 32,000)

Unknown keys are an error, and so is anything that looks like a plain-text key.
"""

import ipaddress
import math
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import keyring
import tomli_w

from foreman_inator import paths

KEYCHAIN_SERVICE = "foreman-inator"
KEY_REF_PREFIX = f"keychain:{KEYCHAIN_SERVICE}/"
KEY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TIERS = (1, 2, 3)
MIN_POLL_SECONDS = 5
#: #15: default floor between relay-nudged polls (``relay_min_poll_gap_seconds``).
RELAY_MIN_POLL_GAP = 15.0
MAX_PARALLEL_PER_REPO = 16
#: #77: open ``fman/`` PRs per repo before publishing waits (0 = no cap), and its bound.
DEFAULT_MAX_OPEN_PRS_PER_REPO = 5
MAX_OPEN_PRS_PER_REPO = 100
SANDBOX_MODES = ("on", "off")
#: #196: ``file_locks``: wait on another ticket's files, or run anyway and settle after merge.
FILE_LOCK_MODES = ("strict", "optimistic")
SANDBOX_NETWORKS = ("none", "loopback", "allow")
SANDBOX_INSTALLS = ("on", "off")
#: #58 per-attempt limits (``spend.Spend`` re-exports them as ``DEFAULT_ATTEMPT_*``).
DEFAULT_ATTEMPT_BUDGET_USD = 1.50
DEFAULT_ATTEMPT_MAX_INPUT_TOKENS_CLOUD = 3_000_000
DEFAULT_ATTEMPT_MAX_INPUT_TOKENS_LOCAL = 4_000_000
#: #71: chat sessions' monthly sub-cap (``spend_caps.chat_monthly_usd``), option C.
DEFAULT_CHAT_MONTHLY_USD = 20.0
#: #56: days an unmerged ticket's recordings, traces and stale scratch are kept.
DEFAULT_RETENTION_DAYS = 90.0
#: The range of a model's ``max_output_tokens``. Below the low end a writer cannot finish
#: one file; above the high end is a typo (no model here replies with a million tokens).
MAX_OUTPUT_TOKENS_MIN = 1_000
MAX_OUTPUT_TOKENS_MAX = 1_000_000

#: A flat-fee plan's highest believable ``plan_usd_month``; above it is a typo.
PLAN_USD_MONTH_MAX = 1000.0

#: A per-attempt USD budget as display code takes it: one amount for every attempt, or a
#: lookup by the attempt's model name (``Config.attempt_budget_for``); None: not shown.
AttemptBudget = float | Callable[[str], float] | None


def attempt_budget_of(budget: AttemptBudget, model: str) -> float | None:
    """The amount ``budget`` gives an attempt on ``model`` (see ``AttemptBudget``)."""
    return budget(model) if callable(budget) else budget


Kind = Literal["local", "cloud"]
#: #52: the API shape a writer's OpenCode provider speaks to the proxy for this model.
#: "openai": ``chat/completions`` (every model). "anthropic": the native Messages route
#: (``/v1/messages``, passthrough), which carries prompt caching for Claude models.
Wire = Literal["openai", "anthropic"]
WIRES = ("openai", "anthropic")

# Keys whose presence means someone pasted a secret into the file.
_SECRET_KEYS = {"api_key", "apikey", "key", "token", "secret", "password"}
# Value shapes of common API keys, caught wherever they appear.
_SECRET_VALUE_RE = re.compile(r"^(sk-|sk_|ghp_|gho_|ghs_|github_pat_|xox[bp]-|AKIA)")


class ConfigError(ValueError):
    """config.toml is invalid, or a key it references cannot be resolved."""


def _set_key_hint(name: str) -> str:
    return (
        f"Store the key in the Keychain with `fman config set-key {name}` and set "
        f'api_key_ref = "{KEY_REF_PREFIX}{name}" instead.'
    )


# --------------------------------------------------------------------------- Keychain


def key_ref(name: str) -> str:
    """The config reference for Keychain item ``name``."""
    _check_key_name(name)
    return KEY_REF_PREFIX + name


def parse_key_ref(ref: str) -> str:
    """Return the Keychain item name inside ``ref``, or raise ConfigError."""
    if not ref.startswith(KEY_REF_PREFIX):
        raise ConfigError(
            f"api_key_ref must look like '{KEY_REF_PREFIX}<name>'; a plain-text API key is "
            f"not allowed in config.toml. {_set_key_hint('<name>')}"
        )
    name = ref[len(KEY_REF_PREFIX) :]
    _check_key_name(name)
    return name


def _check_key_name(name: str) -> None:
    if not KEY_NAME_RE.match(name):
        raise ConfigError(
            f"invalid key name {name!r}: use letters, digits, '.', '_' or '-' (max 64)"
        )


def set_key(name: str, value: str) -> str:
    """Store API key ``value`` in the Keychain as ``name``; return its config reference."""
    ref = key_ref(name)
    if not value.strip():
        raise ConfigError("refusing to store an empty API key")
    keyring.set_password(KEYCHAIN_SERVICE, name, value.strip())
    return ref


def resolve_key(ref: str) -> str:
    """Look up the key behind ``ref`` in the Keychain. Raises ConfigError if missing."""
    name = parse_key_ref(ref)
    value = keyring.get_password(KEYCHAIN_SERVICE, name)
    if not value:
        raise ConfigError(
            f"no Keychain item '{name}' in service '{KEYCHAIN_SERVICE}'. "
            f"Add it with `fman config set-key {name}`."
        )
    return value


# --------------------------------------------------------------------------- model


@dataclass(frozen=True)
class ModelEndpoint:
    """One model the worker can call, through an OpenAI-compatible endpoint."""

    name: str  # unique handle used in config and attempts, e.g. "inkling-2-mini"
    tier: int  # 1, 2 or 3
    kind: Kind  # local (this Mac) or cloud (pay per use, counts toward spend caps)
    model: str  # model id sent to the endpoint
    base_url: str  # OpenAI-compatible base URL
    family: str  # e.g. "inkling", "qwen", "glm", "claude"; reviewer independence compares this
    api_key_ref: str | None = None  # keychain:foreman-inator/<name>
    #: #52: "anthropic" gives OpenCode an ``@ai-sdk/anthropic`` provider and the proxy's
    #: Messages route (prompt caching); "openai" (default) the OpenAI-compatible one. The
    #: reviewer and router use ``chat/completions`` whatever this says.
    wire: Wire = "openai"
    #: #71: this model takes images; issue images from allowed users are described by it
    #: (``tickets.images``) and the writer gets the description as text.
    vision: bool = False
    #: A flat-fee subscription (e.g. the GLM Coding Plan) at this many USD a month. Its
    #: calls cost nothing extra, so they skip the spend caps and the per-attempt USD
    #: budget; the ledger still records them at list price (``fman status`` shows what
    #: the plan saved). None: pay per token, counted toward the caps.
    plan_usd_month: float | None = None
    #: #85: the Coding Plan tier ("lite", "pro", "max"), which sets the credit limits per
    #: 5 hours and per week (``proxy.pricing.PLAN_LIMITS``). Needs ``plan_usd_month``.
    plan_tier: str | None = None
    #: One writer attempt's cloud spend on this model, in USD; None: the global
    #: ``attempt_budget_usd``. A pricier model can be given more room (or a cheap one less)
    #: without moving the budget of every other model. Ignored for local and plan models,
    #: whose calls have no per-attempt USD budget.
    attempt_budget_usd: float | None = None
    #: The output-token limit of one writer model call on this model (reasoning counts);
    #: None: OpenCode's default, 32,000. A model that reasons at length can spend all of
    #: that before it writes a file, and the reply then comes back empty (four attempts
    #: of issue #159, 2026-12-10). See ``runner.opencode.server_env``.
    max_output_tokens: int | None = None
    #: How hard the model reasons before it answers, sent as ``reasoning_effort`` on this
    #: model's writer and chat calls (``proxy.server``); None: nothing is sent and the
    #: provider's default applies. Reasoning is billed as output: on glm-5.4 the default
    #: is ``max``, and reasoning was about 40% of an attempt's plan credits (#187).
    #: Recorded as configured (#206): the attempt's recording header and span say this
    #: value; the call spans say when the proxy had to drop it.
    reasoning_effort: str | None = None
    #: #175: when z.ai resets the plan's week, ``"<weekday> <HH:MM> <UTC offset>"`` as its
    #: dashboard shows it (``"Saturday 00:19 +08:00"``). The weekly credits are then
    #: counted from one reset to the next instead of over 7 rolling days, and every
    #: model on the plan shares the one value (``plan_quota.week_anchor``). None: the
    #: last 7 days.
    plan_week_reset: str | None = None

    @property
    def is_cloud(self) -> bool:
        return self.kind == "cloud"

    @property
    def metered(self) -> bool:
        """A cloud model billed per token: its calls count toward the spend caps."""
        return self.kind == "cloud" and self.plan_usd_month is None

    def api_key(self) -> str | None:
        """Resolve the key lazily from the Keychain; None for a model without one."""
        return resolve_key(self.api_key_ref) if self.api_key_ref else None


@dataclass(frozen=True)
class SpendCaps:
    """Cloud spend caps in USD. When one is hit, cloud attempts wait for the user."""

    daily_usd: float = 5.0
    monthly_usd: float = 50.0
    experiments_monthly_usd: float = 10.0
    #: #71 (option C): chat spend counts toward ``monthly_usd`` and is capped by this.
    #: The default (20) is lowered to ``monthly_usd`` when that is smaller; any other
    #: value above ``monthly_usd`` is a ConfigError.
    chat_monthly_usd: float = DEFAULT_CHAT_MONTHLY_USD

    def __post_init__(self) -> None:
        if self.chat_monthly_usd == DEFAULT_CHAT_MONTHLY_USD and self.monthly_usd >= 0:
            object.__setattr__(
                self, "chat_monthly_usd", min(self.chat_monthly_usd, self.monthly_usd)
            )


@dataclass(frozen=True)
class ExperimentSettings:
    """``[experiments]`` in config.toml (#29): replays (#25) and the shadow reviewer (#26).

    The monthly experiments budget stays ``spend_caps.experiments_monthly_usd``."""

    set_size: int = 100  # latest merges a replay set is built from
    run_budget_usd: float = 2.0  # cloud spend one replay run may use (inside the budget)
    writer_timeout_s: float = 20 * 60.0  # one writer replay side (OpenCode)
    verify_timeout_s: float = 10 * 60.0  # scoring one writer side (the merged tests)
    review_timeout_s: float = 30 * 60.0  # one replayed review
    min_cases: int = 10  # cases scored on both sides before a replay verdict
    live_min_sample: int = 30  # paired, user-decided PRs before the shadow is judged
    shadow: bool = True  # run a running shadow experiment's challenger on live PRs
    shadow_timeout_s: float = 15 * 60.0  # one shadow review, checks and model call
    nightly_hour: int = 2  # local time of the nightly `fman experiment run --all`
    nightly_minute: int = 0
    #: #49 (``fman experiment propose``): the proposer reads kickbacks created before
    #: ``now - proposer_holdout_days`` and after that cutoff minus ``proposer_lookback_days``.
    proposer_holdout_days: int = 30
    proposer_lookback_days: int = 90
    proposer_model: str = ""  # "" = the first tier 3 model independent of the reviewer
    #: #18 (``fman replay --fork``): one fork's cloud spend cap and writer bound.
    fork_budget_usd: float = 1.0
    fork_writer_timeout_s: float = 1200.0


OLLAMA_URL = "http://127.0.0.1:11434/v1"
DEFAULT_EMBEDDING_MODEL = "embeddinggemma"


GLM_URL = "https://api.z.ai/api/coding/paas/v4"
ANTHROPIC_URL = "https://api.anthropic.com/v1"


def qwen_27b_local(tier: int = 2) -> ModelEndpoint:
    """#70: the opt-in local tier 2 (Qwen3.8 27B on Ollama). Not in the default ladder
    since tier 2 became open-weights cloud; add it as a ``[[models]]`` table (or list it
    before ``glm`` in tier 2) to keep tier 2 on this Mac. docs/setup.md shows the table."""
    return ModelEndpoint("qwen3.8-27b", tier, "local", "qwen3.8:27b", OLLAMA_URL, "qwen")


def default_models() -> tuple[ModelEndpoint, ...]:
    """The default ladder (#70): tier 1 Inkling 2 Mini (local), tier 2 GLM (open-weights
    cloud, pay per use), tier 3 Claude Opus then Claude Fable. ``qwen_27b_local()`` is the
    opt-in local tier 2."""
    return (
        ModelEndpoint("inkling-2-mini", 1, "local", "inkling-2-mini", OLLAMA_URL, "inkling"),
        ModelEndpoint("glm", 2, "cloud", "glm-5.4", GLM_URL, "glm", key_ref("glm")),
        ModelEndpoint(
            "claude-opus",
            3,
            "cloud",
            "claude-opus-5-5",
            ANTHROPIC_URL,
            "claude",
            key_ref("anthropic"),
            wire="anthropic",
        ),
        ModelEndpoint(
            "claude-fable",
            3,
            "cloud",
            "claude-fable-5-2",
            ANTHROPIC_URL,
            "claude",
            key_ref("anthropic"),
            wire="anthropic",
        ),
    )


def local_tier2_models() -> tuple[ModelEndpoint, ...]:
    """#70's opt-in ladder (and the default before it): tier 2 stays on this Mac with
    Qwen3.8 27B, and GLM moves back to tier 3 ahead of Claude Opus and Fable. A config
    that lists these models as ``[[models]]`` tables keeps working unchanged."""
    inkling, glm, opus, fable = default_models()
    return (inkling, qwen_27b_local(2), replace(glm, tier=3), opus, fable)


@dataclass(frozen=True)
class Config:
    """The whole of config.toml. Every later module reads this."""

    app_id: int | None = None
    app_slug: str | None = None
    #: The OpenCode binary the worker, chats, ``fman setup`` and ``fman status`` all use
    #: (OpenCode 2.5.x); None: ``opencode`` on PATH. One setting, read by every process,
    #: launchd's included, so they cannot disagree about which OpenCode runs.
    opencode_bin: str | None = None
    installation_ids: tuple[int, ...] = ()
    allowed_users: tuple[str, ...] = ()
    repos: tuple[str, ...] = ()  # "owner/name"
    poll_interval_seconds: int = 45
    spend_caps: SpendCaps = field(default_factory=SpendCaps)
    models: tuple[ModelEndpoint, ...] = field(default_factory=default_models)
    reviewer_models: tuple[str, ...] = ("claude-opus", "glm")  # preference order
    #: Tickets of one repo worked at the same time, as far as file locks permit (#21).
    #: 1 (the default) suits one local GPU.
    max_parallel_per_repo: int = 1
    #: #77: open ``fman/`` PRs one repo may have before the worker waits to open another
    #: (attempts still run; only the draft PR waits). 0 = no cap.
    max_open_prs_per_repo: int = DEFAULT_MAX_OPEN_PRS_PER_REPO
    #: Whole-call bound for the router's classification (#15); a cold local model load
    #: can take longer than the router's own 10 s default.
    router_timeout_seconds: float = 30.0
    #: "on" (default): OpenCode, verify and the reviewer's checks run under the sandbox
    #: (#40), and an attempt that cannot be sandboxed is not run. "off" runs them
    #: unsandboxed; `fman status` and the PR description say so.
    sandbox: str = "on"
    #: Per repo ("owner/name" -> "none" | "allow"): "allow" opens outbound network for
    #: that repo's verify command and reviewer checks (never for the writer, which only
    #: reaches the proxy). Repos not listed get "none".
    #: Stored as sorted ``(repo, network)`` pairs so Config stays hashable; a dict is
    #: accepted and converted.
    sandbox_network: tuple[tuple[str, str], ...] = ()
    #: #45, per repo ("owner/name" -> "on" | "off"): "on" (the default for every repo)
    #: installs a fresh worktree's dependencies before the writer starts, sandboxed, with
    #: outbound network to ports 443/80 only while the worktree holds the base branch's
    #: own files (offline after any model edit); "off" skips the step (no network at all
    #: for that repo; verify then needs the dependencies some other way). Sorted pairs,
    #: like ``sandbox_network``.
    sandbox_install: tuple[tuple[str, str], ...] = ()
    #: #38, per repo ("owner/name" -> path): one more rules file read into the writer
    #: prompt's conventions after the global ``~/.foreman-inator/AGENTS.md`` and before
    #: the repo's own files. ``~`` is expanded. Sorted pairs, like ``sandbox_network``.
    rules_file: tuple[tuple[str, str], ...] = ()
    #: #52: when Ollama says the clarity/router model is not loaded, its call gets this
    #: many more seconds on top of ``router_timeout_seconds`` (a cold load), and a
    #: timeout while it loads is retried once.
    cold_load_timeout_seconds: float = 120.0
    #: #34: local-model completion calls in flight at once, across the worker and its
    #: experiment runs (one local GPU: 1). Queued time never counts against an attempt.
    max_local_inference: int = 1
    #: #50: propose sub-issues (one tier 3 call, posted as a comment) for an issue the
    #: router calls large, instead of working it as one ticket.
    split_large: bool = True
    #: #16: honour the ``ab:pair`` label (two models, two PRs, you merge one). False:
    #: the label is ignored with one comment on the issue.
    pair_enabled: bool = True
    #: #50: whole-call bound for that one proposal call.
    split_timeout_seconds: float = 180.0
    #: #72: how the AI reviewer is picked: "configured" (``reviewer_models`` order, as
    #: before) or "cheapest" (the cheapest model of another family, one Opus review more
    #: when its verdict is low-confidence).
    reviewer_order: str = "configured"
    #: #165: how hard the AI reviewer's model is asked to think on check 5: "low",
    #: "medium" or "high". It is sent only to a model that takes an effort setting (one
    #: on the Anthropic wire); lower it when a review is too slow or too dear.
    reviewer_effort: str = "high"
    #: #45: bound on one dependency install (the step fails, and the ticket is flagged).
    install_timeout_seconds: float = 900.0
    #: #57: when an offline install (after a model edit) misses the package cache and the
    #: lockfiles are unchanged from the base commit, fill the cache once from a scratch
    #: checkout of the base commit (with network) and retry offline. False flags instead.
    install_refill_cache: bool = True
    #: #58: one attempt may spend at most this on cloud models, and send at most the
    #: token limits below (by the endpoint's kind). Over either, the attempt ends with
    #: ``end_reason = 'budget'`` and the ticket is handed to the user (no retry). A
    #: ``[[models]]`` entry's own ``attempt_budget_usd`` replaces the USD one for it.
    attempt_budget_usd: float = DEFAULT_ATTEMPT_BUDGET_USD
    attempt_max_input_tokens_cloud: int = DEFAULT_ATTEMPT_MAX_INPUT_TOKENS_CLOUD
    attempt_max_input_tokens_local: int = DEFAULT_ATTEMPT_MAX_INPUT_TOKENS_LOCAL
    #: #56: `fman prune` and the worker's daily prune remove an unmerged ticket's
    #: recordings and traces, and ended attempts' scratch, older than this many days.
    retention_days: float = DEFAULT_RETENTION_DAYS
    #: Bound on one writer session (OpenCode). A large repo on local models can need more
    #: than the old fixed 20 minutes just to read its way in (live run 2026-11-24).
    writer_timeout_seconds: float = 1200.0
    #: #44: before a ticket is routed, a small local model checks the issue can be worked
    #: on as written; if not, the worker asks on the issue (``needs-info``) and waits for
    #: an allowed user. False turns the check off.
    clarify: bool = True
    #: macOS: hold ``caffeinate`` while an attempt runs, so the Mac does not idle-sleep in
    #: the middle of one (``keep_awake``). No effect elsewhere.
    keep_awake: bool = True
    #: #194: when a PR's base branch moves and the PR still merges cleanly, re-run its
    #: checks on the change replayed onto the new base (no model call); a pass updates the
    #: ``fman/`` branch, a failure starts a rebase attempt. False turns the re-check off.
    recheck_on_base_move: bool = True
    #: #196: "strict" (default): a ticket waits while another open ticket holds a file it
    #: wants. "optimistic": it runs and publishes anyway; the overlap is shown in
    #: `fman status` and both PR bodies, and a rebase attempt it needs once the other
    #: merges runs on the strongest writer (``strongest_writer``).
    file_locks: str = "strict"
    #: #23 nearest-neighbour router. The embedding model is served by the proxy next to
    #: the writer models but is never a writer rung (``embedder()``). Local by default
    #: (7c): a non-loopback ``embedding_base_url`` needs ``allow_cloud_embedder = true``,
    #: https and ``embedding_api_key_ref``.
    embedding_model: str = DEFAULT_EMBEDDING_MODEL
    embedding_base_url: str = OLLAMA_URL
    allow_cloud_embedder: bool = False
    embedding_api_key_ref: str | None = None
    #: The local model for the small jobs (the router's fallback, clarity check, failure
    #: labels). A ``[[models]]`` name, or an Ollama model that is then served by the proxy
    #: but is never a writer rung. None: the first local model of the lowest tier that has
    #: one.
    classifier_model: str | None = None
    classifier_base_url: str = OLLAMA_URL  # loopback only (7c)
    #: #179: the ``[[models]]`` entry the rules router asks first to size an issue (small /
    #: normal / large), before the local ``classifier_model``. None: the local classifier
    #: alone, as before. A cloud entry is called only through the proxy, inside the spend
    #: caps, and only for a repo that may use cloud models; any failure goes to the local
    #: classifier, then tier 2. Routing only: the clarify check and failure labels keep
    #: ``classifier_model``.
    router_model: str | None = None
    knn_threshold: int = 50  # accepted tickets before kNN replaces the rules router
    knn_k: int = 10  # neighbours that vote
    knn_timeout_seconds: float = 5.0  # one route-time embedding call, wall clock
    #: #23: share of tickets that start one tier below the router's pick (0 turns it off).
    explore_rate: float = 0.10
    #: #27: label each kickback's failure step with a small local model, in the background.
    failure_labels: bool = True
    failure_label_timeout_seconds: float = 30.0
    allow_cloud_labeler: bool = False
    experiments: ExperimentSettings = field(default_factory=ExperimentSettings)
    #: #19: route with the trained classifier once it beats kNN on the held-out 20%
    #: (chronological; ties keep kNN; rechecked daily). Trained only past
    #: ``classifier_min_tickets`` accepted tickets.
    classifier_router: bool = True
    classifier_min_tickets: int = 300
    #: #15: a webhook relay (smee.io or self-hosted) whose verified deliveries nudge an
    #: immediate poll. None = polling only. ``relay_secret_ref`` None reads the secret
    #: ``fman setup`` stored (``keychain:foreman-inator/relay-webhook-secret``).
    relay_url: str | None = None
    relay_secret_ref: str | None = None
    #: #15: the least time between a poll and a nudged one; nudges inside it are coalesced
    #: into one poll when it passes, so a flood of (replayed) deliveries cannot poll in a loop.
    relay_min_poll_gap_seconds: float = RELAY_MIN_POLL_GAP
    #: #77: one status comment per issue, edited at each state change while work runs.
    status_comment: bool = True
    status_label: bool = False  # also add `fman:working` while active
    status_show_cost: bool = False  # issue comments on a public repo are public
    #: #71 chat sessions (docs/chat-design.md; inert until the chat engine lands). A chat
    #: turn that would wait longer than this for the local slot goes to a cloud model.
    chat_local_wait_seconds: float = 5.0
    chat_start_tier: int = 1  # the tier a new session starts on
    #: One chat turn's cloud spend; None = ``attempt_budget_usd`` (``chat_turn_budget``).
    chat_turn_budget_usd: float | None = None
    chat_idle_minutes: float = 30.0  # an idle session ends (worktree kept) after this
    chat_max_sessions: int = 1  # open chat sessions at once

    def attempt_budget_for(self, model: str | None) -> float:
        """The per-attempt USD budget of an attempt on ``model`` (a ``[[models]]`` entry
        name, as on the attempt row): that entry's own ``attempt_budget_usd``, else the
        global one (also for a name not configured). ``Spend`` applies the same rule."""
        for m in self.models:
            if m.name == model and m.attempt_budget_usd is not None:
                return m.attempt_budget_usd
        return self.attempt_budget_usd

    @property
    def chat_turn_budget(self) -> float:
        """One chat turn's cloud budget: ``chat_turn_budget_usd``, else the attempt's."""
        if self.chat_turn_budget_usd is None:
            return self.attempt_budget_usd
        return self.chat_turn_budget_usd

    def __post_init__(self) -> None:
        for name in ("sandbox_network", "sandbox_install", "rules_file"):
            value = getattr(self, name)
            if isinstance(value, Mapping):
                object.__setattr__(self, name, tuple(sorted(value.items())))
        _validate(self)

    def model(self, name: str) -> ModelEndpoint:
        for m in self.models:
            if m.name == name:
                return m
        raise ConfigError(f"no model named {name!r} in config")

    def models_for_tier(self, tier: int) -> tuple[ModelEndpoint, ...]:
        """Models of ``tier`` in try order (default tier 3: Claude Opus, then Fable)."""
        return tuple(m for m in self.models if m.tier == tier)

    def strongest_writer(self, *, local_only: bool = False) -> ModelEndpoint | None:
        """#196: the first model (try order) of the highest configured tier; with
        ``local_only`` (a repo that may not use cloud models), of the local models only.
        None when there is no such model."""
        pool = [m for m in self.models if not (local_only and m.is_cloud)]
        if not pool:
            return None
        top = max(m.tier for m in pool)
        return next(m for m in pool if m.tier == top)

    def reviewer_for(self, writer: ModelEndpoint) -> ModelEndpoint | None:
        """First reviewer whose family differs from the writer's, or None (hand to user)."""
        for name in self.reviewer_models:
            candidate = self.model(name)
            if candidate.family != writer.family:
                return candidate
        return None

    def is_allowed_user(self, login: str) -> bool:
        return login.lower() in {u.lower() for u in self.allowed_users}

    def embedder(self) -> ModelEndpoint:
        """The embedding model as a proxy endpoint (#23). Add it to the proxy's model list
        (``proxy_models``); never to ``models`` or the escalation ladder."""
        host = urlparse(self.embedding_base_url).hostname or ""
        local = _is_loopback(host)
        return ModelEndpoint(
            name=self.embedding_model,
            tier=1,  # a placeholder: the proxy ignores it, and it is never a rung
            kind="local" if local else "cloud",
            model=self.embedding_model,
            base_url=self.embedding_base_url,
            family="embedding",
            api_key_ref=None if local else self.embedding_api_key_ref,
        )

    def classifier(self) -> ModelEndpoint | None:
        """The endpoint ``classifier_model`` names, or None when it is not set."""
        if self.classifier_model is None:
            return None
        for m in self.models:
            if m.name == self.classifier_model:
                return m
        return ModelEndpoint(
            name=self.classifier_model,
            tier=1,  # a placeholder, as in ``embedder``: it is never a rung
            kind="local",
            model=self.classifier_model,
            base_url=self.classifier_base_url,
            family="classifier",
        )

    def proxy_models(self) -> tuple[ModelEndpoint, ...]:
        """Every model the worker's proxy serves: the writers and reviewers, plus the
        embedding model and a classifier that is not one of the writers."""
        clf = self.classifier()
        extra = () if clf is None or clf in self.models else (clf,)
        return (*self.models, self.embedder(), *extra)

    def sandbox_network_for(self, repo: str) -> str:
        """``"allow"``, ``"loopback"`` or ``"none"``: the verify/check network for
        ``repo`` (#40)."""
        lowered = {k.lower(): v for k, v in self.sandbox_network}
        return lowered.get(repo.lower(), "none")

    def sandbox_install_for(self, repo: str) -> str:
        """``"on"`` (default) or ``"off"``: whether ``repo``'s worktrees get the
        dependency-install step (#45)."""
        lowered = {k.lower(): v for k, v in self.sandbox_install}
        return lowered.get(repo.lower(), "on")

    def rules_file_for(self, repo: str) -> Path | None:
        """#38: ``repo``'s configured rules file (``~`` expanded), or None."""
        lowered = {k.lower(): v for k, v in self.rules_file}
        value = lowered.get(repo.lower())
        return Path(value).expanduser() if value else None


# --------------------------------------------------------------------------- validation


def _validate(cfg: Config) -> None:
    if cfg.poll_interval_seconds < MIN_POLL_SECONDS:
        raise ConfigError(f"poll_interval_seconds must be >= {MIN_POLL_SECONDS}")
    if not 1 <= cfg.max_parallel_per_repo <= MAX_PARALLEL_PER_REPO:
        raise ConfigError(f"max_parallel_per_repo must be between 1 and {MAX_PARALLEL_PER_REPO}")
    if not 0 <= cfg.max_open_prs_per_repo <= MAX_OPEN_PRS_PER_REPO:
        raise ConfigError(
            f"max_open_prs_per_repo must be between 0 (no cap) and {MAX_OPEN_PRS_PER_REPO}"
        )
    if not 0 < cfg.router_timeout_seconds <= 600:
        raise ConfigError("router_timeout_seconds must be > 0 and <= 600")
    if not 0 < cfg.split_timeout_seconds <= 1800:
        raise ConfigError("split_timeout_seconds must be > 0 and <= 1800")
    if not isinstance(cfg.split_large, bool):
        raise ConfigError("split_large must be true or false")
    if not isinstance(cfg.pair_enabled, bool):
        raise ConfigError("pair_enabled must be true or false")
    from foreman_inator.review.reviewer import REVIEWER_EFFORTS, REVIEWER_ORDERS

    if cfg.reviewer_order not in REVIEWER_ORDERS:
        raise ConfigError(f"reviewer_order must be one of {', '.join(REVIEWER_ORDERS)}")
    if cfg.reviewer_effort not in REVIEWER_EFFORTS:
        raise ConfigError(f"reviewer_effort must be one of {', '.join(REVIEWER_EFFORTS)}")
    for cap in fields(SpendCaps):
        if getattr(cfg.spend_caps, cap.name) < 0:
            raise ConfigError(f"spend_caps.{cap.name} must be >= 0")
    for repo in cfg.repos:
        if not re.match(r"^[\w.-]+/[\w.-]+$", repo):
            raise ConfigError(f"repo {repo!r} must look like 'owner/name'")
    if not isinstance(cfg.clarify, bool):
        raise ConfigError("clarify must be true or false")
    if not isinstance(cfg.keep_awake, bool):
        raise ConfigError("keep_awake must be true or false")
    if not isinstance(cfg.recheck_on_base_move, bool):
        raise ConfigError("recheck_on_base_move must be true or false")
    if cfg.sandbox not in SANDBOX_MODES:
        raise ConfigError(f"sandbox must be one of {', '.join(SANDBOX_MODES)}")
    if cfg.file_locks not in FILE_LOCK_MODES:
        raise ConfigError(f"file_locks must be one of {', '.join(FILE_LOCK_MODES)}")
    for repo, net in cfg.sandbox_network:
        if not re.match(r"^[\w.-]+/[\w.-]+$", repo):
            raise ConfigError(f"sandbox_network: repo {repo!r} must look like 'owner/name'")
        if net not in SANDBOX_NETWORKS:
            raise ConfigError(
                f"sandbox_network.{repo} must be one of {', '.join(SANDBOX_NETWORKS)}"
            )
    for repo, inst in cfg.sandbox_install:
        if not re.match(r"^[\w.-]+/[\w.-]+$", repo):
            raise ConfigError(f"sandbox_install: repo {repo!r} must look like 'owner/name'")
        if inst not in SANDBOX_INSTALLS:
            raise ConfigError(
                f"sandbox_install.{repo} must be one of {', '.join(SANDBOX_INSTALLS)}"
            )
    for repo, path in cfg.rules_file:
        if not re.match(r"^[\w.-]+/[\w.-]+$", repo):
            raise ConfigError(f"rules_file: repo {repo!r} must look like 'owner/name'")
        if not path.strip():
            raise ConfigError(f"rules_file.{repo} must be a file path")
    if not 0 <= cfg.cold_load_timeout_seconds <= 3600:
        raise ConfigError("cold_load_timeout_seconds must be >= 0 and <= 3600")
    if not 1 <= cfg.max_local_inference <= MAX_PARALLEL_PER_REPO:
        raise ConfigError(f"max_local_inference must be between 1 and {MAX_PARALLEL_PER_REPO}")
    if not 0 < cfg.install_timeout_seconds <= 24 * 3600:
        raise ConfigError("install_timeout_seconds must be > 0 and <= 86400")
    if not cfg.attempt_budget_usd > 0:
        raise ConfigError("attempt_budget_usd must be > 0")
    for key in ("attempt_max_input_tokens_cloud", "attempt_max_input_tokens_local"):
        if getattr(cfg, key) < 1:
            raise ConfigError(f"{key} must be at least 1")
    if not cfg.retention_days >= 1:
        raise ConfigError("retention_days must be at least 1")
    if not 0 < cfg.writer_timeout_seconds <= 24 * 3600:
        raise ConfigError("writer_timeout_seconds must be > 0 and <= 86400")
    _validate_learning(cfg)
    _validate_wave17(cfg)
    _validate_chat(cfg)
    names = [m.name for m in cfg.models]
    if len(set(names)) != len(names):
        raise ConfigError("model names must be unique")
    for m in cfg.models:
        _validate_model(m)
    _validate_week_resets(cfg.models)
    for tier in TIERS:
        if not cfg.models_for_tier(tier):
            raise ConfigError(f"tier {tier} has no model")
    for name in cfg.reviewer_models:
        if name not in names:
            raise ConfigError(f"reviewer_models names unknown model {name!r}")


def _validate_learning(cfg: Config) -> None:
    """#23, #27 and ``[experiments]`` (#29)."""
    if not cfg.embedding_model.strip() or cfg.embedding_model in {m.name for m in cfg.models}:
        raise ConfigError("embedding_model must be set and differ from every writer model name")
    url = urlparse(cfg.embedding_base_url)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ConfigError("embedding_base_url must be an http(s) URL")
    if not _is_loopback(url.hostname):
        if not cfg.allow_cloud_embedder:
            raise ConfigError(
                "embedding_base_url is not on localhost: the embedding model stays local "
                "(set allow_cloud_embedder = true to send issue text to it)"
            )
        if url.scheme != "https" or not cfg.embedding_api_key_ref:
            raise ConfigError("a cloud embedding model needs https and embedding_api_key_ref")
    if cfg.embedding_api_key_ref is not None:
        parse_key_ref(cfg.embedding_api_key_ref)
    _validate_classifier(cfg)
    _validate_router_model(cfg)
    for name in ("knn_threshold", "knn_k"):
        if getattr(cfg, name) < 1:
            raise ConfigError(f"{name} must be >= 1")
    for name in ("knn_timeout_seconds", "failure_label_timeout_seconds"):
        if not 0 < getattr(cfg, name) <= 600:
            raise ConfigError(f"{name} must be > 0 and <= 600")
    if not 0.0 <= cfg.explore_rate <= 1.0:
        raise ConfigError("explore_rate must be between 0 and 1")
    for name in ("allow_cloud_embedder", "failure_labels", "allow_cloud_labeler"):
        if not isinstance(getattr(cfg, name), bool):
            raise ConfigError(f"{name} must be true or false")
    ex = cfg.experiments
    for name in ("set_size", "min_cases", "live_min_sample"):
        if getattr(ex, name) < 1:
            raise ConfigError(f"experiments.{name} must be >= 1")
    for name in ("writer_timeout_s", "verify_timeout_s", "review_timeout_s", "shadow_timeout_s"):
        if getattr(ex, name) <= 0:
            raise ConfigError(f"experiments.{name} must be > 0")
    if ex.run_budget_usd < 0:
        raise ConfigError("experiments.run_budget_usd must be >= 0")
    if not 0 <= ex.nightly_hour <= 23 or not 0 <= ex.nightly_minute <= 59:
        raise ConfigError("experiments.nightly_hour must be 0-23 and nightly_minute 0-59")
    if not isinstance(ex.shadow, bool):
        raise ConfigError("experiments.shadow must be true or false")


def _validate_classifier(cfg: Config) -> None:
    url = urlparse(cfg.classifier_base_url)
    if url.scheme not in ("http", "https") or not _is_loopback(url.hostname or ""):
        raise ConfigError("classifier_base_url must be an http(s) URL on localhost")
    clf = cfg.classifier()
    if clf is None:
        return
    if not clf.name.strip() or clf.name == cfg.embedding_model:
        raise ConfigError("classifier_model must not be empty or the embedding model")
    if clf.kind != "local":
        raise ConfigError(f"classifier_model {clf.name!r} is a cloud model; it must be local")


def _validate_router_model(cfg: Config) -> None:
    """#179: ``router_model`` is unset or names a ``[[models]]`` entry (local or cloud)."""
    name = cfg.router_model
    if name is None:
        return
    if not isinstance(name, str) or not name.strip():
        raise ConfigError("router_model must be a model name or left unset")
    if name not in {m.name for m in cfg.models}:
        raise ConfigError(f"router_model names unknown model {name!r}")


def _validate_wave17(cfg: Config) -> None:
    """#19, #15, #77 top-level keys and the #49/#18 ``[experiments]`` keys."""
    for name in ("classifier_router", "status_comment", "status_label", "status_show_cost"):
        if not isinstance(getattr(cfg, name), bool):
            raise ConfigError(f"{name} must be true or false")
    if cfg.classifier_min_tickets < 1:
        raise ConfigError("classifier_min_tickets must be >= 1")
    if cfg.relay_url is not None:
        from foreman_inator.github.relay import RelayConfigError, check_relay_url

        try:
            check_relay_url(cfg.relay_url)
        except RelayConfigError as exc:
            raise ConfigError(f"relay_url: {exc}") from None
    if cfg.relay_secret_ref is not None:
        parse_key_ref(cfg.relay_secret_ref)
    if not 0 <= cfg.relay_min_poll_gap_seconds <= 3600:
        raise ConfigError("relay_min_poll_gap_seconds must be between 0 and 3600")
    ex = cfg.experiments
    for name in ("proposer_holdout_days", "proposer_lookback_days"):
        if getattr(ex, name) < 1:
            raise ConfigError(f"experiments.{name} must be >= 1")
    if ex.fork_budget_usd < 0:
        raise ConfigError("experiments.fork_budget_usd must be >= 0")
    if ex.fork_writer_timeout_s <= 0:
        raise ConfigError("experiments.fork_writer_timeout_s must be > 0")
    if ex.proposer_model and ex.proposer_model not in {m.name for m in cfg.models}:
        raise ConfigError(f"experiments.proposer_model names unknown model {ex.proposer_model!r}")


def _validate_chat(cfg: Config) -> None:
    """#71 chat keys and ``spend_caps.chat_monthly_usd``."""
    if cfg.spend_caps.chat_monthly_usd > cfg.spend_caps.monthly_usd:
        raise ConfigError("spend_caps.chat_monthly_usd must be <= spend_caps.monthly_usd")
    if not 0 <= cfg.chat_local_wait_seconds <= 600:
        raise ConfigError("chat_local_wait_seconds must be between 0 and 600")
    if cfg.chat_start_tier not in TIERS:
        raise ConfigError(f"chat_start_tier must be one of {TIERS}")
    if cfg.chat_turn_budget_usd is not None and not cfg.chat_turn_budget_usd > 0:
        raise ConfigError("chat_turn_budget_usd must be > 0")
    if not 1 <= cfg.chat_idle_minutes <= 24 * 60:
        raise ConfigError("chat_idle_minutes must be between 1 and 1440")
    if not 1 <= cfg.chat_max_sessions <= MAX_PARALLEL_PER_REPO:
        raise ConfigError(f"chat_max_sessions must be between 1 and {MAX_PARALLEL_PER_REPO}")


def _validate_model(m: ModelEndpoint) -> None:
    where = f"model {m.name!r}"
    if m.tier not in TIERS:
        raise ConfigError(f"{where}: tier must be one of {TIERS}")
    if m.kind not in ("local", "cloud"):
        raise ConfigError(f"{where}: kind must be 'local' or 'cloud'")
    if m.wire not in WIRES:
        raise ConfigError(f"{where}: wire must be 'openai' or 'anthropic'")
    if not m.family:
        raise ConfigError(f"{where}: family is required")
    if not isinstance(m.vision, bool):
        raise ConfigError(f"{where}: vision must be true or false")
    if m.plan_usd_month is not None:
        if m.kind != "cloud":
            raise ConfigError(f"{where}: plan_usd_month is only for a cloud model")
        if not (math.isfinite(m.plan_usd_month) and 0 < m.plan_usd_month <= PLAN_USD_MONTH_MAX):
            raise ConfigError(
                f"{where}: plan_usd_month must be above 0 and at most {PLAN_USD_MONTH_MAX:g}"
            )
    if m.plan_tier is not None:
        if m.plan_usd_month is None:
            raise ConfigError(f"{where}: plan_tier needs plan_usd_month")
        if m.plan_tier not in plan_tiers():
            raise ConfigError(f"{where}: plan_tier must be one of {', '.join(plan_tiers())}")
    url = urlparse(m.base_url)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ConfigError(f"{where}: base_url must be an http(s) URL")
    if m.kind == "local" and not _is_loopback(url.hostname):
        raise ConfigError(f"{where}: a local model must be on localhost; use kind = 'cloud'")
    if m.kind == "cloud":
        if url.scheme != "https":
            raise ConfigError(f"{where}: a cloud base_url must use https")
        if not m.api_key_ref:
            raise ConfigError(f"{where}: a cloud model needs api_key_ref. {_set_key_hint(m.name)}")
    if m.api_key_ref is not None:
        parse_key_ref(m.api_key_ref)
    if m.attempt_budget_usd is not None and not (
        math.isfinite(m.attempt_budget_usd) and m.attempt_budget_usd > 0
    ):
        raise ConfigError(f"{where}: attempt_budget_usd must be > 0")
    if m.max_output_tokens is not None and not (
        MAX_OUTPUT_TOKENS_MIN <= m.max_output_tokens <= MAX_OUTPUT_TOKENS_MAX
    ):
        raise ConfigError(
            f"{where}: max_output_tokens must be from {MAX_OUTPUT_TOKENS_MIN:,} to "
            f"{MAX_OUTPUT_TOKENS_MAX:,}"
        )
    if m.reasoning_effort is not None and m.reasoning_effort not in REASONING_EFFORTS:
        raise ConfigError(
            f"{where}: reasoning_effort must be one of {', '.join(REASONING_EFFORTS)}"
        )
    if m.plan_week_reset is not None:
        from foreman_inator.plan_quota import week_anchor  # plan_quota imports config

        if m.plan_usd_month is None:
            raise ConfigError(f"{where}: plan_week_reset needs plan_usd_month")
        if week_anchor(m.plan_week_reset) is None:
            raise ConfigError(
                f"{where}: plan_week_reset must be a weekday, a time and a UTC offset,"
                ' such as "Saturday 00:19 +08:00"'
            )


def _validate_week_resets(models: tuple[ModelEndpoint, ...]) -> None:
    """#175: a plan (``plan_account``) has one weekly reset: every model on it that sets
    ``plan_week_reset`` must name the same moment, however it is written."""
    from foreman_inator.plan_quota import week_anchor  # plan_quota imports config

    first: dict[str, tuple[Any, ModelEndpoint]] = {}
    for m in models:
        anchor = week_anchor(m.plan_week_reset)
        if anchor is None:
            continue
        seen = first.setdefault(plan_account(m), (anchor, m))
        if seen[0] != anchor:
            raise ConfigError(
                f"model {m.name!r}: plan_week_reset {m.plan_week_reset!r} is not the weekly"
                f" reset of model {seen[1].name!r} ({seen[1].plan_week_reset!r}) on the same"
                " plan; set the same reset on every model of the plan"
            )


#: Names a ``reasoning_effort`` may have. Which of them a provider accepts is the
#: provider's business (z.ai's Coding Plan maps them onto low / high / max); the proxy
#: stops sending the field to a model that refuses it.
REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")


def plan_tiers() -> tuple[str, ...]:
    """The Coding Plan tiers ``plan_tier`` may name: ``proxy.pricing.PLAN_LIMITS``'s keys."""
    from foreman_inator.proxy.pricing import PLAN_LIMITS  # pricing imports config

    return tuple(PLAN_LIMITS)


def plan_account(m: ModelEndpoint) -> str:
    """The subscription (account) a model's plan belongs to: its ``api_key_ref``, or its
    ``base_url`` when it has no key reference. z.ai bills and meters a plan by account,
    and one plan covers more than one endpoint URL, so the URL alone does not split it.
    The one rule for "same subscription": ``same_plan``, ``plan_quota`` (credits and
    pauses) and ``Spend.summary().plans`` all use it."""
    return m.api_key_ref or m.base_url


def same_plan(a: ModelEndpoint, b: ModelEndpoint) -> bool:
    """One subscription: two cloud models with the same ``plan_account``."""
    return a.kind == b.kind == "cloud" and plan_account(a) == plan_account(b)


def plan_group(cfg: Config, name: str) -> tuple[ModelEndpoint, ...]:
    """Model ``name`` and every model on the same subscription (``same_plan``), in file
    order. ``ConfigError`` listing the model names when there is no such model."""
    named = next((m for m in cfg.models if m.name == name), None)
    if named is None:
        known = ", ".join(m.name for m in cfg.models)
        raise ConfigError(f"no model named {name!r}; the models are: {known}")
    return tuple(m for m in cfg.models if m is named or same_plan(m, named))


def set_plan(
    cfg: Config, name: str, usd_month: Any, tier: Any
) -> tuple[Config, tuple[ModelEndpoint, ...]]:
    """``cfg`` with ``plan_usd_month``/``plan_tier`` of model ``name`` and of every model
    on its subscription (``plan_group``) set to ``usd_month``/``tier`` (None: pay per
    token), validated as ``config.load`` validates them; and that group as it was.
    Raises ``ConfigError``."""
    group = plan_group(cfg, name)
    where = f"model {name!r}"
    fee = _plan_fee(usd_month, f"{where}: plan_usd_month")
    tier = _typed(tier, (str, type(None)), f"{where}: plan_tier")

    def on_plan(m: ModelEndpoint) -> ModelEndpoint:
        # #175: a model that leaves the plan (fee None) loses its weekly reset with it
        return replace(
            m,
            plan_usd_month=fee,
            plan_tier=tier,
            plan_week_reset=None if fee is None else m.plan_week_reset,
        )

    named = next(m for m in group if m.name == name)
    _validate_model(on_plan(named))  # errors name it
    names = {m.name for m in group}
    models = tuple(on_plan(m) if m.name in names else m for m in cfg.models)
    return replace(cfg, models=models), group


def _is_loopback(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _reject_plaintext_secrets(data: Any, where: str = "config") -> None:
    """Fail on any key named like a secret or any value shaped like an API key."""
    if isinstance(data, Mapping):
        for k, v in data.items():
            if str(k).lower() in _SECRET_KEYS:
                raise ConfigError(
                    f"{where}.{k}: plain-text API keys are not allowed in config.toml. "
                    f"{_set_key_hint('<name>')}"
                )
            _reject_plaintext_secrets(v, f"{where}.{k}")
    elif isinstance(data, list):
        for i, v in enumerate(data):
            _reject_plaintext_secrets(v, f"{where}[{i}]")
    elif isinstance(data, str) and _SECRET_VALUE_RE.match(data):
        raise ConfigError(
            f"{where}: looks like a plain-text API key, which is not allowed in config.toml. "
            f"{_set_key_hint('<name>')}"
        )


# --------------------------------------------------------------------------- (de)serialize


def _check_keys(data: Mapping[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")


def _typed(value: Any, typ: type | tuple[type, ...], where: str) -> Any:
    if isinstance(value, bool) and bool not in (typ if isinstance(typ, tuple) else (typ,)):
        raise ConfigError(f"{where}: wrong type {type(value).__name__}")
    if not isinstance(value, typ):
        raise ConfigError(f"{where}: wrong type {type(value).__name__}")
    return value


def _str_list(value: Any, where: str) -> tuple[str, ...]:
    _typed(value, list, where)
    return tuple(_typed(v, str, f"{where}[]") for v in value)


def _model_from_dict(raw: Any, where: str) -> ModelEndpoint:
    _typed(raw, dict, where)
    allowed = {f.name for f in fields(ModelEndpoint)}
    _check_keys(raw, allowed, where)
    optional = {
        "api_key_ref",
        "wire",
        "vision",
        "plan_usd_month",
        "plan_tier",
        "attempt_budget_usd",
        "max_output_tokens",
        "reasoning_effort",
        "plan_week_reset",
    }
    missing = sorted(allowed - optional - set(raw))
    if missing:
        raise ConfigError(f"{where}: missing key(s) {', '.join(missing)}")
    return ModelEndpoint(
        name=_typed(raw["name"], str, f"{where}.name"),
        tier=_typed(raw["tier"], int, f"{where}.tier"),
        kind=_typed(raw["kind"], str, f"{where}.kind"),  # type: ignore[arg-type]
        model=_typed(raw["model"], str, f"{where}.model"),
        base_url=_typed(raw["base_url"], str, f"{where}.base_url"),
        family=_typed(raw["family"], str, f"{where}.family"),
        api_key_ref=_typed(raw.get("api_key_ref"), (str, type(None)), f"{where}.api_key_ref"),
        wire=_typed(raw.get("wire", "openai"), str, f"{where}.wire"),  # type: ignore[arg-type]
        vision=_typed(raw.get("vision", False), bool, f"{where}.vision"),
        plan_usd_month=_plan_fee(raw.get("plan_usd_month"), f"{where}.plan_usd_month"),
        plan_tier=_typed(raw.get("plan_tier"), (str, type(None)), f"{where}.plan_tier"),
        attempt_budget_usd=_usd_or_none(
            raw.get("attempt_budget_usd"), f"{where}.attempt_budget_usd"
        ),
        max_output_tokens=_int_or_none(raw.get("max_output_tokens"), f"{where}.max_output_tokens"),
        reasoning_effort=_typed(
            raw.get("reasoning_effort"), (str, type(None)), f"{where}.reasoning_effort"
        ),
        plan_week_reset=_typed(
            raw.get("plan_week_reset"), (str, type(None)), f"{where}.plan_week_reset"
        ),
    )


def _int_or_none(value: Any, where: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}: must be a whole number")
    return value


def _plan_fee(value: Any, where: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where}: must be a number of USD")
    return float(value)


_usd_or_none = _plan_fee  # an optional USD amount: None, or an int/float (not a bool)


def from_dict(data: Mapping[str, Any]) -> Config:
    """Build a Config from parsed TOML, applying defaults and strict validation."""
    _reject_plaintext_secrets(data)
    _check_keys(data, {f.name for f in fields(Config)}, "config")
    kw: dict[str, Any] = {}
    if "app_id" in data:
        kw["app_id"] = _typed(data["app_id"], int, "app_id")
    if "app_slug" in data:
        kw["app_slug"] = _typed(data["app_slug"], str, "app_slug")
    if "opencode_bin" in data:
        kw["opencode_bin"] = _typed(data["opencode_bin"], str, "opencode_bin") or None
        if kw["opencode_bin"] and not kw["opencode_bin"].startswith("/"):
            raise ConfigError("opencode_bin must be an absolute path")
    if "installation_ids" in data:
        ids = _typed(data["installation_ids"], list, "installation_ids")
        kw["installation_ids"] = tuple(_typed(i, int, "installation_ids[]") for i in ids)
    for key in ("allowed_users", "repos", "reviewer_models"):
        if key in data:
            kw[key] = _str_list(data[key], key)
    if "poll_interval_seconds" in data:
        kw["poll_interval_seconds"] = _typed(
            data["poll_interval_seconds"], int, "poll_interval_seconds"
        )
    if "max_parallel_per_repo" in data:
        kw["max_parallel_per_repo"] = _typed(
            data["max_parallel_per_repo"], int, "max_parallel_per_repo"
        )
    if "router_timeout_seconds" in data:
        kw["router_timeout_seconds"] = float(
            _typed(data["router_timeout_seconds"], (int, float), "router_timeout_seconds")
        )
    if "sandbox" in data:
        kw["sandbox"] = _typed(data["sandbox"], str, "sandbox")
    if "clarify" in data:
        kw["clarify"] = _typed(data["clarify"], bool, "clarify")
    if "keep_awake" in data:
        kw["keep_awake"] = _typed(data["keep_awake"], bool, "keep_awake")
    if "recheck_on_base_move" in data:
        kw["recheck_on_base_move"] = _typed(
            data["recheck_on_base_move"], bool, "recheck_on_base_move"
        )
    if "file_locks" in data:
        kw["file_locks"] = _typed(data["file_locks"], str, "file_locks")
    if "split_large" in data:
        kw["split_large"] = _typed(data["split_large"], bool, "split_large")
    if "pair_enabled" in data:
        kw["pair_enabled"] = _typed(data["pair_enabled"], bool, "pair_enabled")
    if "reviewer_order" in data:
        kw["reviewer_order"] = _typed(data["reviewer_order"], str, "reviewer_order")
    if "reviewer_effort" in data:
        kw["reviewer_effort"] = _typed(data["reviewer_effort"], str, "reviewer_effort")
    if "install_refill_cache" in data:
        kw["install_refill_cache"] = _typed(
            data["install_refill_cache"], bool, "install_refill_cache"
        )
    for key in (
        "attempt_budget_usd",
        "retention_days",
        "cold_load_timeout_seconds",
        "split_timeout_seconds",
        "chat_local_wait_seconds",
        "chat_turn_budget_usd",
        "chat_idle_minutes",
    ):
        if key in data:
            kw[key] = float(_typed(data[key], (int, float), key))
    for key in (
        "attempt_max_input_tokens_cloud",
        "attempt_max_input_tokens_local",
        "max_local_inference",
        "max_open_prs_per_repo",
        "chat_start_tier",
        "chat_max_sessions",
    ):
        if key in data:
            kw[key] = _typed(data[key], int, key)
    for table in ("sandbox_network", "sandbox_install", "rules_file"):
        if table in data:
            raw = _typed(data[table], dict, table)
            kw[table] = {
                _typed(k, str, table): _typed(v, str, f"{table}.{k}") for k, v in raw.items()
            }
    if "install_timeout_seconds" in data:
        kw["install_timeout_seconds"] = float(
            _typed(data["install_timeout_seconds"], (int, float), "install_timeout_seconds")
        )
    if "writer_timeout_seconds" in data:
        kw["writer_timeout_seconds"] = float(
            _typed(data["writer_timeout_seconds"], (int, float), "writer_timeout_seconds")
        )
    _learning_from_dict(data, kw)
    if "spend_caps" in data:
        caps = _typed(data["spend_caps"], dict, "spend_caps")
        _check_keys(caps, {f.name for f in fields(SpendCaps)}, "spend_caps")
        kw["spend_caps"] = SpendCaps(
            **{k: float(_typed(v, (int, float), f"spend_caps.{k}")) for k, v in caps.items()}
        )
    if "models" in data:
        raw_models = _typed(data["models"], list, "models")
        kw["models"] = tuple(_model_from_dict(m, f"models[{i}]") for i, m in enumerate(raw_models))
    return Config(**kw)


_LEARNING_TYPES: dict[str, Any] = {
    "embedding_model": str,
    "embedding_base_url": str,
    "allow_cloud_embedder": bool,
    "embedding_api_key_ref": str,
    "classifier_model": str,
    "classifier_base_url": str,
    "router_model": str,  # #179
    "knn_threshold": int,
    "knn_k": int,
    "knn_timeout_seconds": float,
    "explore_rate": float,
    "failure_labels": bool,
    "failure_label_timeout_seconds": float,
    "allow_cloud_labeler": bool,
    # wave 17 (#19, #15, #77)
    "classifier_router": bool,
    "classifier_min_tickets": int,
    "relay_url": str,
    "relay_secret_ref": str,
    "relay_min_poll_gap_seconds": float,
    "status_comment": bool,
    "status_label": bool,
    "status_show_cost": bool,
}


def _field_value(value: Any, typ: Any, where: str) -> Any:
    if typ is float:
        return float(_typed(value, (int, float), where))
    return _typed(value, typ, where)


def _learning_from_dict(data: Mapping[str, Any], kw: dict[str, Any]) -> None:
    for key, typ in _LEARNING_TYPES.items():
        if key in data:
            kw[key] = _field_value(data[key], typ, key)
    if "experiments" in data:
        raw = _typed(data["experiments"], dict, "experiments")
        types = {f.name: f.type for f in fields(ExperimentSettings)}
        _check_keys(raw, set(types), "experiments")
        kw["experiments"] = ExperimentSettings(
            **{k: _field_value(v, types[k], f"experiments.{k}") for k, v in raw.items()}
        )


def to_dict(cfg: Config) -> dict[str, Any]:
    """The TOML-ready form of ``cfg`` (None values omitted)."""
    out: dict[str, Any] = {}
    if cfg.app_id is not None:
        out["app_id"] = cfg.app_id
    if cfg.app_slug is not None:
        out["app_slug"] = cfg.app_slug
    if cfg.opencode_bin is not None:
        out["opencode_bin"] = cfg.opencode_bin
    out["installation_ids"] = list(cfg.installation_ids)
    out["allowed_users"] = list(cfg.allowed_users)
    out["repos"] = list(cfg.repos)
    out["poll_interval_seconds"] = cfg.poll_interval_seconds
    out["reviewer_models"] = list(cfg.reviewer_models)
    out["max_parallel_per_repo"] = cfg.max_parallel_per_repo
    out["max_open_prs_per_repo"] = cfg.max_open_prs_per_repo
    out["router_timeout_seconds"] = cfg.router_timeout_seconds
    out["sandbox"] = cfg.sandbox
    out["clarify"] = cfg.clarify
    out["keep_awake"] = cfg.keep_awake
    out["recheck_on_base_move"] = cfg.recheck_on_base_move
    out["file_locks"] = cfg.file_locks
    if cfg.sandbox_network:
        out["sandbox_network"] = dict(cfg.sandbox_network)
    if cfg.sandbox_install:
        out["sandbox_install"] = dict(cfg.sandbox_install)
    if cfg.rules_file:
        out["rules_file"] = dict(cfg.rules_file)
    out["cold_load_timeout_seconds"] = cfg.cold_load_timeout_seconds
    out["max_local_inference"] = cfg.max_local_inference
    out["split_large"] = cfg.split_large
    out["pair_enabled"] = cfg.pair_enabled
    out["split_timeout_seconds"] = cfg.split_timeout_seconds
    out["reviewer_order"] = cfg.reviewer_order
    out["reviewer_effort"] = cfg.reviewer_effort
    out["install_timeout_seconds"] = cfg.install_timeout_seconds
    out["install_refill_cache"] = cfg.install_refill_cache
    out["attempt_budget_usd"] = cfg.attempt_budget_usd
    out["attempt_max_input_tokens_cloud"] = cfg.attempt_max_input_tokens_cloud
    out["attempt_max_input_tokens_local"] = cfg.attempt_max_input_tokens_local
    out["retention_days"] = cfg.retention_days
    out["writer_timeout_seconds"] = cfg.writer_timeout_seconds
    out["chat_local_wait_seconds"] = cfg.chat_local_wait_seconds
    out["chat_start_tier"] = cfg.chat_start_tier
    if cfg.chat_turn_budget_usd is not None:
        out["chat_turn_budget_usd"] = cfg.chat_turn_budget_usd
    out["chat_idle_minutes"] = cfg.chat_idle_minutes
    out["chat_max_sessions"] = cfg.chat_max_sessions
    for key in _LEARNING_TYPES:
        if getattr(cfg, key) is not None:
            out[key] = getattr(cfg, key)
    out["experiments"] = {
        f.name: getattr(cfg.experiments, f.name) for f in fields(ExperimentSettings)
    }
    out["spend_caps"] = {f.name: getattr(cfg.spend_caps, f.name) for f in fields(SpendCaps)}
    out["models"] = [
        {
            f.name: getattr(m, f.name)
            for f in fields(ModelEndpoint)
            if getattr(m, f.name) is not None
            and not (f.name == "wire" and m.wire == "openai")  # the default stays implicit
            and not (f.name == "vision" and not m.vision)
        }
        for m in cfg.models
    ]
    return out


#: #56: above this many repos, the worker's startup log warns and setup says so. Each
#: configured repo costs at least one issue listing per poll (80 an hour at the default
#: 45 s), so 20 repos are about 1,600 requests an hour while idle: a third of an
#: installation's 5,000-an-hour floor, and more repos than one person reviews PRs for.
REPOS_WARN_THRESHOLD = 20


def listing_requests_per_hour(repos: int, poll_interval_seconds: float) -> int:
    """GitHub requests an hour spent on the per-repo issue listing alone (one per repo
    per poll; ``github/poller.py`` adds more per open ticket)."""
    return round(repos * 3600 / max(1.0, float(poll_interval_seconds)))


def load(path: Path | None = None) -> Config:
    """Read config.toml; a missing file gives the defaults."""
    path = path or paths.config_path()
    if not path.exists():
        return Config()
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    try:
        return from_dict(data)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def save(cfg: Config, path: Path | None = None) -> Path:
    """Write ``cfg`` to config.toml with mode 600."""
    path = path or paths.config_path()
    return paths.write_secret_file(path, tomli_w.dumps(to_dict(cfg)))


__all__ = [
    "KEYCHAIN_SERVICE",
    "AttemptBudget",
    "attempt_budget_of",
    "KEY_REF_PREFIX",
    "REPOS_WARN_THRESHOLD",
    "Config",
    "ConfigError",
    "ExperimentSettings",
    "ModelEndpoint",
    "PLAN_USD_MONTH_MAX",
    "SpendCaps",
    "default_models",
    "qwen_27b_local",
    "from_dict",
    "key_ref",
    "listing_requests_per_hour",
    "local_tier2_models",
    "load",
    "parse_key_ref",
    "plan_account",
    "plan_group",
    "plan_tiers",
    "resolve_key",
    "same_plan",
    "save",
    "set_key",
    "set_plan",
    "to_dict",
]
