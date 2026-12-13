# How foreman-inator works

This describes what the code does today. Where it differs from the design in
[SPEC.md](../SPEC.md), the difference is said here and recorded in
[DONE.md](../DONE.md). The ticket lifecycle runs daily on this repo against real
GitHub and real models; the features that have not had a live check yet are
listed in [todo.md](../todo.md#live-checks).

Terms:

- **Ticket:** the worker's record of one labeled issue, kept in SQLite.
- **Attempt:** one run of one model on a ticket: write the change, then run the checks.
- **Tier:** a cost level. By default tier 1 is a local model, tier 2 is an
  open-weights cloud model (GLM) and tier 3 is Claude; see
  [setup.md](setup.md#keeping-tier-2-local) for a local tier 2.
- **Rung:** one configured writer model. The escalation ladder is every model
  in `config.toml`, ordered by tier and then by the order in the file.
- **Kickback:** a change sent back with a note and optionally a tag (`wrong`,
  `incomplete`, `broke`, `style`), by you or by the AI reviewer.
- **Hand-over:** the worker stops and gives the ticket to you, with the reason
  on the issue and, when there is a PR whose checks passed, in the PR.
- **Variant:** a model plus a prompt version, written `model/prompt@hash8`, for
  example `inkling-2-mini/writer-v1@0265fdf3`.
- **Champion:** the variant in use for a role (writer or reviewer). Other
  variants are challengers.

## The lifecycle

```mermaid
flowchart TD
    L["agent label<br/>by an allowed user"] --> Q{"Clear enough to work on?<br/>small local model"}
    Q -- "no: asks questions,<br/>needs-info label" --> N["Waits for your answer<br/>or for needs-info removed"]
    N --> R
    Q -- "yes" --> R["Route<br/>tier:N label, rules,<br/>or nearest neighbors"]
    R --> A["Write<br/>OpenCode in a sandboxed worktree"]
    A --> V["Verify<br/>the repo's checks, sandboxed"]
    V -- "fail: retry once, then up a rung" --> A
    V -- "pass" --> P["Draft PR<br/>branch fman/issue-n/a1"]
    P --> CI["GitHub CI<br/>on the PR head"]
    CI -- "red: counts as failed checks" --> A
    CI -- "green, none, or timed out" --> AR["AI review<br/>five checks, other model family"]
    AR -- "request changes:<br/>same rung once, twice up" --> A
    AR -- "approve" --> RD["Marked ready for review"]
    AR -- "no verdict, no reviewer,<br/>or review:skip" --> HO["Hand-over<br/>to you, with the reason"]
    A -- "top rung fails" --> HO
    RD --> U["Your review"]
    HO --> U
    U -- "request changes<br/>(optional kickback:tag)" --> A
    U -- "merge" --> D["Done<br/>issue closed, summary comment"]
    P -. "base branch conflict:<br/>rebase attempt, at most 2" .-> A
```

Step by step:

1. **Poll.** The worker polls each repo in `config.toml` every 45 seconds
   (`poll_interval_seconds`). It needs no public URL and no inbound port. A
   label, review or answer counts only if a user in `allowed_users` gave it;
   the bot's own actions never count.
2. **Clarify.** Before routing, a small local model (the first local model of
   the lowest tier) reads the issue. If it cannot be worked on as written, the
   bot posts its questions (the fewest that let a developer start), adds `needs-info`,
   and parks the ticket
   until an allowed user answers in a comment or removes the label. It asks at
   most once per ticket. Any failure of this check means "go ahead as
   written". Turn it off with `clarify = false`.
3. **Route.** A `tier:N` label decides the start tier with no model call.
   Otherwise, once there are `knn_threshold` (50) accepted tickets, the
   nearest-neighbor router embeds the issue with `embeddinggemma`, finds the 10
   most similar accepted tickets, and starts on the tier most of them were
   accepted on (a tie goes to the cheaper tier). Below the threshold, or if
   embedding fails, the rules router asks a model to call the issue small,
   normal or large (tier 1, 2 or 3): the `router_model` entry of `[[models]]`
   when one is set, else the same small local model. The call goes through
   the proxy like every other model call, so the spend checks apply to it. If
   that model is skipped or fails in any way (an error, a timeout, a
   spend-cap refusal, another answer), the local classifier sizes the issue
   instead; when there is none, or it fails too, the start is tier 2. Nothing
   is paused or flagged either way, and a local-only repo never sends its
   issue to a cloud `router_model`: it goes to its local classifier. On about
   10% of tickets (`explore_rate`) the start is one tier lower, so the data
   covers cheaper models too; a failed exploration attempt goes straight to
   the routed tier and is not counted against the model.
4. **Write.** The worker makes a git worktree on `fman/issue-<n>/a<attempt>`,
   builds the writer prompt (the issue, the repo's `AGENTS.md` or `CLAUDE.md`,
   earlier notes and check output), and starts one `opencode serve` for the
   attempt. The prompt tells the writer to run only the tests (and any linter
   or type checker) for the code it changed. Running the full check command is
   optional, at most once at the end, since the worker runs it in Verify.
   It also tells the writer to find code by search, read only the lines it
   needs, skip project logs and to-do lists unless the issue, the repo's
   instructions or a conflict points to them, and make related edits together, since everything it reads is re-sent on
   each model call.
   OpenCode runs under the sandbox and reaches models only through the
   worker's proxy. Once the attempt has used 70% of its per-attempt budget,
   the proxy adds a short note after the conversation on each of its model
   calls, telling it to finish the change, remove temporary code, run
   only the tests for the files it changed and stop; OpenCode's own
   conversation never holds the note. When one of its model calls is refused
   at the per-attempt budget, the worker ends the writer then, as it does at
   the writer timeout, instead of letting OpenCode retry the refused call.
   Once the conversation reaches 80K tokens, OpenCode compacts it: one extra
   model call (counted and recorded with the attempt's others, and never given
   the wrap-up note) writes a summary, and the writer goes on from that summary
   and its last few steps instead of re-sending every file it has read on each
   call. The prompt's rules and steps are also in OpenCode's system prompt (from
   a read-only file the writer's sandbox cannot change), so they stay word for
   word after a summary. An attempt whose rules cannot be kept that way runs
   without compaction, and so does every attempt in a repo with the sandbox
   off, where the writer could change that file, and every attempt on a local
   model (a summary that misses OpenCode's template ends the session, and small
   models miss it most). OpenCode 2.5's summary call reads the provider's prompt
   cache like any other call. For a runaway attempt this halves the cost; a
   writer that stays under 80K, as most clean tickets do, is unchanged (across
   78 recorded GLM attempts, 84 to 92% of the cost before). A failed summary is
   not the model failing the task: the attempt is set aside and re-run, as a
   stalled reply is.
   The writer gets only OpenCode's read, edit, write, glob, grep, shell and
   subagent tools; code mode, skills, automations and OpenCode's own session and
   worktree tools are denied, and a run whose OpenCode offers any other tool is
   stopped. One tool cannot be hidden: `opencode_worktree_remove` stays in the
   list (OpenCode shows it unless editing itself is denied). The worker's
   permission rules refuse it for paths as written, but OpenCode's own check
   does not stop a removal through a symlink inside the worktree. So any call
   to it (or to any tool outside the list) ends the attempt at once; the
   attempt is set aside, not counted against the model. The stop is a request
   sent once the call has started, so it races the tool and can lose: on the
   real OpenCode it won with no delay and lost when the request was 200 ms
   late, and a removal that already ran cannot be undone. With the sandbox on,
   the call can delete only what the sandbox lets it write, the attempt's own
   worktree files (git could not update the shared mirror, so other attempts
   and the mirror were untouched). For an attempt that is its own work, which
   the next attempt redoes. For a chat it is the user's work, so the worker
   records the chat's worktree (new and uncommitted files too) on
   `refs/fman/chat-snapshots/<id>` in the repository's mirror before every
   turn: a lost race costs at most that turn's edits. With the sandbox off,
   the tool can remove the attempt's own worktree, which the writer's shell
   could already delete.
   Under the sandbox the writer cannot read or edit `AGENTS.md` / `CLAUDE.md`
   files in subfolders: OpenCode 2.5 would otherwise add each one to the
   conversation as soon as the writer reads a file next to it, and the repo's
   rules reach the writer once, through our prompt. An issue whose owned files
   include one is flagged for you instead. No file with those names is
   readable anywhere but at the repository root and in the writer's own
   scratch folder (where its tests put their temporary files), and a symlink
   with one of those names cannot be followed (its target stays readable by
   its own name),
   so neither a committed link nor one brought in inside a folder reaches the
   model; the writer cannot create a new one in the worktree (as a file, a
   link or by renaming). `git status` and `git diff` still work in the sandbox:
   the worker brings git's index up to date before the run, leaving no marks,
   and every commit clears any "assume unchanged" or "skip worktree" bit (the
   writer's own included) before staging, so no change is left out. Any change
   the writer makes to those files anyway (writing one blind, deleting one, or
   bringing one in inside a moved folder) is undone before the commit, and the
   attempt's output (or, for a chat, the chat and the PR) says so; the rest of
   the work is kept. `git stash` does not work in the sandbox (it writes the
   shared mirror's refs).
   With the sandbox off there is
   no such protection, and OpenCode's write tool follows a symlink out of the
   worktree (as OpenCode 1.18's did). The worker commits what it wrote.
5. **Verify.** The worker runs the repo's check command (detected, or saved
   with `fman repo set-verify`) under the sandbox. A ticket with no command is
   flagged once on the issue. A writer that did not finish fails without it,
   unless it was stopped by the writer timeout or the per-attempt budget and
   left a change: that change is checked the same way, and if it passes it goes
   on, its PR saying the change may be incomplete.
   A failure is left uncharged only when a full run proves it. When the
   command is plain pytest (no `-x`, `--maxfail`, `--ff`, `--lf`, `--nf` or
   `--sw`, there or in the pytest config), exited with code 1, and named every
   failing test (at most 50), those tests' files run at the base commit in a
   scratch worktree; a test that fails there with the same message is already
   broken. Then the full checks run once more, leaving out only those tests.
   Only if that run passes and its test counts add up is the failure set
   aside: the left-out tests as failing at the base, the others as failing
   once (never when the change touched `conftest.py`, the pytest config or
   that test's own file). Both runs use the same
   sandbox and timeout, happen at most once per Verify, and a retry at the
   same base reuses the base result. The saved output and the PR description
   name the tests set aside and why. Otherwise the failure stands, and the
   next attempt's output lists the change's failures first, then the ones that
   also fail at the base. Any other command, or an extra run that errors or
   times out, sets nothing aside. The AI reviewer's test check does the same.
6. **Draft PR.** The change is force-pushed to the ticket's PR branch
   (`fman/issue-<n>/a1`; one PR per ticket) and a draft PR is opened or
   updated. Its description says "Closes #n" and gives the model, tier, cost,
   check counts, sandbox state, CI state and attempt history. It carries no
   model reasoning or file contents.
7. **GitHub CI.** The worker reads the check runs on the PR head. None after 2
   minutes: it continues. Still pending after 30 minutes: it continues with a
   note. A red job counts as failed checks, and the next attempt gets the job's
   log tail. A job that is also red on the base branch is not charged to the
   change. Without the Checks and Actions permissions it skips this step with
   one warning.
8. **AI review.** See [AI review](#ai-review). An approve marks the PR ready
   for review, which is what notifies you. A request for changes is an AI
   kickback. No verdict is a hand-over.
9. **Your review.** Merging is the accept: the attempt is recorded as
   accepted, the issue closed, and a one-line summary posted. Request changes
   is a kickback: your review comment and its line comments become the note,
   and a `kickback:<tag>` label on the PR gives the tag. Closing the issue
   unmerged drops the ticket and leaves it out of the metrics. Removing the
   `agent` label also drops it.
10. **Rebase.** If GitHub reports the PR no longer merges with its base, the
    worker replays the change onto the new base in a fresh worktree, leaves
    git's conflict markers for the model to resolve, and runs a `rebase`
    attempt on the same model. It does this at most twice per ticket, then
    hands over.

## Escalation

The rules, counted per rung:

- Checks fail (locally or in CI): one retry on the same rung with the error
  output, then up one rung. Local failures set aside by the Verify step (the
  full checks passed without them) and CI jobs also red on the base branch do
  not count.
- You kick it back once: one retry on the same rung with your note.
- You kick it back twice, or tag it `wrong`: up one rung.
- The AI reviewer kicks it back once: same rung; twice: up one rung.
- Up from the last rung: hand-over. The PR is marked ready if its last change
  passed its checks and CI; otherwise it stays a draft.
- An attempt cut short by a crash or restart is rerun, at most 3 times per ticket.
  So is one whose session ended on a model reply that stalled with no output at all
  (the response stream was cut off before a single token): it is set aside on the same
  model, does not count against that model, and does not move the ticket up a tier.

Every configured writer model is a rung. With the default config the ladder is
Inkling 2 Mini, GLM, Claude Opus, Claude Fable (tier 2 is GLM, an open-weights
cloud model; add Qwen3.8 27B as a local tier 2 to keep tier 2 on this Mac), so
"tier 3 fails" means Opus, then Fable, then you. The attempt bound is the number
of rungs times 6, plus 3 interrupted reruns, plus 2 rebase attempts: 29 attempts
on the default four-rung ladder. A local-only repo (`fman repo set-cloud off`)
stops at its last local rung. Nothing loops past it.

## AI review

After the checks pass, a reviewer model from a different family than the
writer (`family` in config) reviews the change. It is the reviewer champion's
model when its family differs, otherwise the first model in `reviewer_models`
(`claude-opus`, then `glm`) whose family differs. If none differs, the PR is
handed to you unreviewed. The five checks, cheapest first:

1. Run the tests and build in the worktree. A failure sends the change back
   tagged `broke`; the rest are skipped.
2. Measure test coverage of the changed lines (with `coverage` in the target
   repo's environment) and flag new functions no test runs. The test suite
   runs once more under coverage with the reviewer's own coverage config, which
   also measures Python processes the tests start (pytest-xdist workers and
   `multiprocessing` pools included; this needs coverage 7.10 or later) and keeps
   every data file out of the worktree. The target's own exclusions, `omit`,
   `include` and `concurrency` settings still apply (when the change edits a
   coverage config file, `omit` and `include` are read from the base commit);
   a new function in a file `omit`/`include` leave out is reported as advisory.
   pytest-cov is turned off for this run unless the target already disables it.
   Tests that check 1 set aside because they also fail at the base are left out
   of it; if fewer tests then run than check 1 ran less those, untested-function
   findings become advisory. The run gets what is left of the review minus a
   reserve for checks 3 to 5 (twice the time of check 1's first test run plus 2
   minutes); if it runs out, only check 2 is `timed_out`. When coverage cannot
   be measured it is recorded as unknown, not guessed: coverage not installed,
   the tests failing under coverage, or no test seen running under coverage
   (every test file the change touched, or at least one test when it touched
   none). A changed file no test imported from the worktree (`docs/conf.py`, a
   script, or a package the tests import from an installed copy) is left out of
   the figure and named; if that leaves nothing, the figure is unknown. New
   functions with nothing to test (`@abstractmethod`, `@overload`, a body of only
   `pass`, `...`, a docstring or `raise NotImplementedError`) are not flagged. A
   new function that an executed test line calls or passes (by a name imported
   from its module, or as an attribute of that module or of one of its classes)
   but that coverage did not see run is only advisory: a child process killed
   before it saved its data.
3. Revert the source change in a scratch worktree, keep the new tests, and run
   them. Tests that still pass prove nothing (they are vacuous).
4. Run the change when it can run on its own (a console script or `__main__`
   with `--help`, or `npm run start`); otherwise record `not_runnable`.
5. Give the model the issue, the changed files, the results of checks 1–4 and
   the diff, and ask whether the change does what was asked. The call asks
   for high effort (`reviewer_effort`) and allows up to 16,000 output tokens:
   on a Claude model the effort is thinking, which counts toward that limit,
   while the verdict itself is a short JSON object. The effort is sent only to
   a model on Anthropic's wire; a provider that refuses the field gets the
   call once more without it.

Checks 1–4 are plain code. A hard finding from checks 2–4 (vacuous tests, an
untested new function, a regression against the base) sends the change back
without asking the model, so the model cannot overrule it. The model must
answer with one JSON object; a malformed answer is retried once, then the
change is handed to you, never approved. Timeouts, model errors and spend
refusals also end in a hand-over.

The reviewer never sees the writer's reasoning or transcript. Its checks run
under the sandbox. The verdict is posted as a comment review from the bot,
because GitHub does not let a PR's author approve or request changes on it;
the verdict itself is in the review text and the database. `review:skip` on
the issue (applied by an allowed user) skips the review and hands the PR to
you once the checks and CI pass.

## Spend caps and approvals

Only calls to `cloud` models count; local calls cost $0 and are never limited.
The live caps are $5 a day and $50 a month by default, in the Mac's local
calendar; replays and shadow reviews draw on a separate $10 monthly
experiments budget and never on the live caps. The live caps apply to every
cloud call, the AI reviewer's included.

Before each cloud call the proxy reserves an estimate. If spent plus reserved
plus the estimate would pass a cap, the call is refused before anything is
sent, and the ticket pauses (`WAITING: spend approval` in `fman status`). The
pause is not counted as a failure. `fman approve-spend <ticket>` allows one
more attempt of that ticket, with its review, up to one daily cap's worth past
the caps; the next attempt asks again. A paused ticket also resumes by itself
when the cap resets. A cap of 0 turns cloud calls off.

Each writer attempt also has its own budget (`attempt_budget_usd`, $1.50 by
default, or the model's own). The estimate the caps reserve is deliberately high
(the prompt at the full input price plus the request's whole `max_tokens` of
output: $0.83 for a Claude Opus call that really cost about $0.06), so the
attempt budget is checked against an expected cost instead: the prompt at the
model's prompt-cache read price once the attempt has made a call on that model
(at its plain input price before that), or the dearest call the attempt has made
on it if that is more, plus at most 4,096 output tokens. When the next call would
take the attempt past its budget, or the attempt has already spent it all, the
writer is stopped and the ticket handed to you. The attempt's other calls still
in flight (subagents, title calls) count at the high estimate, so only the last
call let through can cost more than expected: an attempt can end above its
budget by at most one call; the
daily and monthly caps still reserve the high estimate, so they bound total
spend.

The AI reviewer's call is the one exception: it asks for 16,000 output
tokens but answers in a few hundred, so the caps reserve 4,096 for it (or
its `max_tokens`, if less) and a review near a cap is not refused over
headroom it will not use. One that did use all 16,000 would cost about
$0.24 more on Claude Opus than was reserved.

GLM is priced at its pay-as-you-go list price even on the flat-fee Coding Plan,
so it over-counts toward the caps on purpose.

## File locks

Each ticket wants a set of files: the paths named in the issue, widened by
every attempt's diff. A ticket starts or publishes only when it holds locks on
all of them; otherwise it waits (`WAITING: on files held by ticket(s) #N`). The
earlier ticket wins, a deadlock is broken by the youngest ticket giving up its
locks, and locks are released when a ticket is merged or dropped. With the
default `max_parallel_per_repo = 1`, one ticket per repo runs at a time, so
locks matter only when you raise it. An issue that names no files holds
nothing until its first diff.

## Dependencies between issues

An issue can say that it needs another issue of the same repo merged first:
`Depends on #124` or `Blocked by #124`, any case, anywhere in the body, with or
without markdown emphasis (`**Depends on #124**`) or a colon, and with several
numbers (`Depends on #124, #125` or `#124 and #125`). A reference to another
repo (`owner/repo#5`) is ignored and never waited on; one naming the issue's own
repo counts. Plain mentions (`Part 2 of 4 of #122`, `see #50`, `Refs #12`),
`not blocked by #N`, and text inside code (backticks or fenced blocks) are not
dependencies. The list is read when the ticket is created and again whenever
the issue is edited, and stored on the ticket (`tickets.depends_on`), so it
survives a restart.

While any dependency is not satisfied, the ticket stays in `todo`: it is not
routed, no attempt runs, it takes no file locks, and the wait counts against
nothing. `fman status` shows `WAITING: on issue #124 (not merged yet)`. A
dependency is satisfied when its ticket is done (its PR merged), or, with no
such ticket, when the issue was closed as completed. An open dependency with no
ticket is not an error: the ticket waits, and the status line adds that #N has
no `agent` label, so it may be done by hand. Once every dependency is satisfied
the ticket starts as usual; its first attempt's worktree is cut from the base
branch's current tip, so it sees the merged code.

The poller reads a dependency issue's state at most once (`get_issue`, only when
it has no done or open ticket), caches it in the store, and refreshes it from
the issue listing it already makes every poll, so a waiting ticket costs no
GitHub request per poll.

A dependency that can never be met is flagged on the waiting issue, with one
comment saying why, instead of waiting forever: `dependency: #124 was closed as
not planned` (or as duplicate), `#124's ticket was dropped without a merge`,
`#124 does not exist`, `#124 is a pull request` (name the issue instead), or a
cycle (`dependency cycle #2 → #1 → #2`, flagged on the cycle's highest-numbered
issue; the others wait on it). Fix the `Depends on` line, reopen the
dependency, or label it again: the flag clears on its own on the next poll.

## Chat sessions

`fman chat <owner/name>` (a terminal REPL) and the `/chat` page of `fman
metrics` are two front ends on one engine, `chat.ChatManager`, which lives in
the process that shows the chat, not in the worker: a crash in one never takes
the other down. A session is a worktree on `fman/chat/<id>` cut from the repo's
base branch, an `opencode serve` running under the writer's sandbox policy, and
its own model proxy and spend checker. One message is one turn.

* **Tiers.** A session starts on tier 1 (local) by default; `/tier up` moves
  the next message to the next rung. For the local GPU a chat turn goes ahead of
  queued ticket calls; if the slot stays busy past `chat_local_wait_seconds`,
  that one turn uses the first cloud model at or above the session's tier and
  says so (never for a local-only repo, never past a cap).
* **Spend.** Chat counts toward the live caps (`daily_usd`, `monthly_usd`) and
  at most `chat_monthly_usd` of the month may be chat; one message may spend at
  most `chat_turn_budget_usd`. At a cap the turn is refused and nothing is sent;
  `/approve` (or the page's button) allows that one message. `fman status` and
  the metrics page show chat spend next to ticket spend.
* **Locks.** A session locks the files it edits, so tickets wait instead of
  producing conflicting PRs; the page warns when a ticket holds a file the chat
  edits. `/pr`, `/discard` and the end of the session release them.
* **Ending.** `/pr` verifies, pushes the branch (only the manager can: the model
  has no token) and opens a **draft** PR with no AI review; nothing merges.
  `/discard` deletes the worktree and branch and pushes nothing. An idle session
  ends after `chat_idle_minutes` with its worktree kept (`fman chat resume`).
* **Network.** None but the proxy, as for tickets, unless the repo opts in with
  `fman repo set-chat-network <repo> on`.
* **Learning.** Chats never feed the router, replays or experiments: a chat has
  no acceptance label. Each session is recorded under `recordings/chat/` and
  traced (`chat` and `chat.turn` spans).

The full design and the decisions behind it are in
[chat-design.md](chat-design.md).

## Architecture

```mermaid
flowchart LR
    GH["GitHub<br/>issues, labels, draft PRs,<br/>reviews, CI check runs"]
    CL["Cloud APIs<br/>Z.ai GLM, Anthropic"]
    subgraph Mac["Your Mac"]
        W["Worker: fman run<br/>poller, queue, router,<br/>escalation, review, locks, spend"]
        DB[("SQLite<br/>foreman-inator.db")]
        P["Model proxy<br/>127.0.0.1, OpenAI-compatible"]
        OC["opencode serve<br/>one per attempt, sandboxed"]
        WT["Git worktrees<br/>one per attempt"]
        TR["Traces and recordings"]
        OL["Ollama<br/>tier 1 (optional local tier 2),<br/>router, clarify, embeddings"]
        M["Metrics page<br/>127.0.0.1:8642"]
        X["Nightly experiments<br/>fman experiment run --all"]
    end
    W <-- "polls every 45 s;<br/>pushes fman/ branches, PRs, comments" --> GH
    W --> DB
    W -- "HTTP, one session per attempt" --> OC
    OC --> WT
    OC -- "model calls" --> P
    W -- "router, clarify, review,<br/>failure labels" --> P
    P --> OL
    P -- "cloud tiers only,<br/>inside the spend caps" --> CL
    P --> TR
    W --> TR
    M --> DB
    M --> TR
    X --> DB
```

- **Worker** (`fman run`, kept alive by the `com.foreman-inator.worker` launchd
  agent): authenticates as your GitHub App, polls, and drives every ticket
  through the lifecycle. All state changes go through one lifecycle function,
  and the work queue is rebuilt from the database each pass, so a crash at any
  point resumes without a second PR, comment or counted attempt.
- **Poller:** reads issues, label events, reviews, line comments, check runs
  and mergeability. It never writes to GitHub itself.
- **Model proxy:** an OpenAI-compatible server on 127.0.0.1 in front of Ollama
  and the cloud APIs. Every model call goes through it and becomes one
  `llm.call` span with the prompt version, tokens, latency and cost. It applies
  the spend caps, puts the API key on the upstream request only, and refuses a
  cloud model with no key or no https before sending anything.
- **OpenCode driver:** starts one `opencode serve` per attempt on 127.0.0.1
  with a random password, with its own config pointing at the proxy. Your own
  OpenCode config, credentials and SSH agent are not passed to it. Web fetch
  and web search are denied.
- **Sandbox:** `sandbox-exec` with a deny-by-default profile for OpenCode, the
  verify command and the reviewer's checks: writes only to the attempt's
  worktree and scratch folder, no reads of your home folder or
  `~/.foreman-inator`, network only to the proxy port (or open for a repo's
  checks with `sandbox_network = "allow"`). It does not limit CPU, memory or
  disk, and world-readable system paths stay readable. `man sandbox-exec`
  marks the tool deprecated; it still ships with macOS.
- **Store:** SQLite at `~/.foreman-inator/foreman-inator.db`: tickets,
  attempts, kickbacks, reviews, variants, experiments, replay results, spend
  and file locks.
- **Traces:** every ticket is one OpenTelemetry trace (route, attempts with
  their `llm.call`, `tool.call` and `verify` spans, reviews with one span per
  check, GitHub events, kickbacks). Spans are written to
  `~/.foreman-inator/traces/<ticket>/` and also exported over OTLP to
  `http://localhost:6006`, where a local trace viewer such as Phoenix can
  receive them; with nothing listening, nothing is lost locally.
- **Recordings:** every attempt and review is recorded in
  `~/.foreman-inator/recordings/<ticket>/`: the prompt, every model response
  and every tool result.
- **Retention:** once a day the worker deletes recordings and traces of
  tickets that are not merged once they are older than `retention_days` (90
  by default). A merged ticket's recordings are kept for good, and an open
  ticket's or a running attempt's are never touched. The same pass sweeps
  scratch space a crashed launch left in `sandbox/` and `opencode/attempts/`,
  old experiment logs in `replays/work/`, and package caches of repos removed
  from the config. `fman prune --dry-run` lists what would go; see
  [setup.md](setup.md#what-gets-deleted-and-when) for the exact rules.

## Experiments

Every model or prompt change can be tested on past tickets before it becomes
the default. A prompt is a file in the package (`prompts/writer-v1.md` and so
on), and its hash is part of the variant id, so editing a prompt makes a new
variant. `fman status` warns `PROMPT CHANGED ... (not promoted)` when the file
on disk differs from the promoted champion's. Put a changed prompt in a new
file (for example `writer-v2.md`), because a prompt edited in place cannot be
replayed against its old text.

What is built:

| Mode | Role | How it works |
| --- | --- | --- |
| Writer replay | Writer | Rerun merged tickets from their base commit with the challenger, copy in the merged PR's tests, and score pass, cost and time against the champion. |
| Reviewer replay | Reviewer | Rerun the reviewer on past PRs: your merges should be approved, your kickbacks caught. Scored as catches, misses and false kickbacks. |
| Shadow reviewer | Reviewer | The challenger also reviews live PRs after the champion, when the worker has no other job for that repo. Only the champion's verdict counts or is posted; both are scored against what you did. |

A replay set is built from up to the 100 latest merges (`[experiments]
set_size`) and rebuilt each calendar month. Replays never push, open PRs or
change live tickets; they run in their own process with their own proxy and
repo mirrors, spend only the experiments budget, and stop when it runs out.
`fman experiment run --role writer|reviewer --challenger <variant>` starts one;
the nightly agent resumes unfinished ones at 02:00; `fman experiment status`
and the `/experiments` page show the results.

**Promotion rule:** `fman experiment promote` is the only way a champion
changes, and only when you run it. The challenger must have won a finished
replay against the current champion (at least `min_cases` cases scored on both
sides; "wins" needs at least as many passes, no higher cost per pass, and
strictly better on one). A reviewer must also hold up live: over at least
`live_min_sample` (30) shadowed PRs that you decided, its agreement with you is
not lower and its cost per review not higher than the champion's. A writer
must hold up in a traffic split (`fman experiment split start`): over at least
`live_min_sample` decided first attempts on each side, its accept rate is not
lower and its cost per accepted ticket not higher than the champion's. With no
split, or too few decided attempts, a writer is promoted only with
`--replay-only`, and the history notes that.

Also built (SPEC milestone 5): seeded-bug reviewer tests (`fman experiment run
--mode seeded`), a traffic split between two writers (`fman experiment split`),
head-to-head pairs (next section), and a fork that restarts a recorded
attempt at its failure step with a new prompt or model (`fman replay --fork`).

Interactive chat sessions are described under [Chat sessions](#chat-sessions).

## Head-to-head (ab:pair)

Label an issue `agent` and `ab:pair` (an allowed user's labels only) and it
becomes two tickets on one issue. Side A is routed, escalated and reviewed as
usual. Side B copies A's route (no second router call) and its first attempt
runs an opponent chosen once A is routed: the running writer experiment's
challenger when it fits A's tier (a local ticket's code never goes to the cloud
through it), else the next rung up the ladder, else the rung below; a
local-only repo pairs only local models, and with no second model there is one
comment and a single ticket. From then on each side retries, escalates, is
reviewed, rebases and spends on its own, on its own branch
(`fman/issue-<n>-b/a<k>` for side B). Each PR names the other.

You pick by merging: the worker never merges. When you merge one PR it closes
the other, deletes that side's `fman/` branch and records the win; closing one
PR alone records that side as lost and the other continues; closing the issue
or removing `agent` drops both; removing `ab:pair` drops side B. If side A
proposes a split, side B is dropped with a note. Pair wins show in `fman
status`, `/activity`, `/metrics` and the experiment results (W-L and cost per
win, both sides' spend charged to the win) but never gate promotion.

## Metrics and the trace viewer

`fman metrics` serves a local page on 127.0.0.1:8642, with no JavaScript
and no external URLs. Every number can be filtered by model, repo and date
range; a metric with no data shows as empty, not zero.

- `/`: first-try accept rate, kickbacks per ticket by tag, escalation rate,
  cost per accepted ticket (including failed attempts and reviews), median time
  to accept, router hit rate, reviewer miss rate (your kickbacks on PRs the AI
  approved), AI kickbacks per ticket, writer plus reviewer against a strong
  writer alone, and trend lines (by the date a ticket was accepted) for cost
  per accepted ticket and the share solved locally: tickets whose accepted
  change a local model wrote, whatever its tier. `/api/metrics` gives the same
  numbers as JSON.
- `/traces`: step through a recorded ticket: every model turn, tool call,
  check and verdict, with the labeled failure step marked.
- `/failures`: failure steps per writer variant and `reviewer_miss` per
  reviewer variant.
- `/experiments`: champions, running and ended experiments, replay comparisons
  and live judgments.
- `/activity`, `/settings`, `/tiers`: live work with a Retry button on flagged
  tickets, config editing, and models per tier. These and
  `/experiments/manage` are the pages that write, each POST behind a form
  token and a loopback Origin/Host check.

Failed exploration attempts and shadow reviews never count against a model.
After each kickback, a local model reads the attempt's recording in the
background and labels where it went wrong (`misread_issue`, `missed_file`,
`wrong_edit`, `ignored_failure`, `weak_tests`); `reviewer_miss` is set by rule
when you kick back a change the AI reviewer approved.

`fman replay <ticket>` replays a recorded ticket with no model calls and checks
that today's router, escalation, review policy and lifecycle still decide what
they decided then (exit 1 on any difference).

## What leaves your Mac, and when

| What | Where to | When |
| --- | --- | --- |
| API calls as your App: reading issues, reviews and CI; posting comments, PRs and labels | GitHub | Every poll and every action |
| The change itself, on `fman/...` branches | GitHub | Each attempt that passes its checks |
| Prompts: the issue, files the writer reads, check output, earlier notes; for the reviewer, the issue and the diff | The cloud API of that model | Only for a model with `kind = "cloud"` (tiers 2 and 3 by default, or a cloud reviewer), only inside the spend caps; each call is an `llm.call` span |
| Anything the repo's checks send | Anywhere | Only for a repo with `sandbox_network = "allow"` |
| A chat session's messages and the files its model reads | The cloud API of that model | Only on a cloud tier (or the local-slot fallback), inside the caps and the chat sub-cap; never for a local-only repo |
| A chat session's branch, as a draft PR | GitHub | Only when you run `/pr` |
| Issue text, for embeddings | A cloud embedding service | Only if you point `embedding_base_url` at one and set `allow_cloud_embedder = true` |

Not sent anywhere: traces, recordings, the database, the App key and the
metrics page (127.0.0.1 only; it refuses other `Host` headers). OTLP export
goes to `localhost`. The OpenCode warm-up at worker start runs outside the
sandbox; whether OpenCode itself contacts the internet at that point has not
been checked.

## Compared with assigning an issue to a hosted agent

foreman-inator does the same basic job as tools where you assign an issue and
a coding agent opens a PR. What it adds:

- **Local models first.** Tier 1 runs on your Mac through Ollama at no cost
  per call, and tier 2 can too. By default tier 2 is a cheap open-weights
  cloud model; a stronger cloud model is used only when the lower tiers fail,
  or when the router predicts a large change, and always inside spend caps
  you set.
- **A router that learns.** The first model for a ticket is picked by rules at
  first, and after 50 accepted tickets by the tiers that similar past tickets
  were accepted on.
- **Per-model metrics from your own reviews.** Accept rate, kickbacks,
  escalation and cost per accepted ticket for each model, so you can see which
  model is worth using for which work.
- **Experiments.** Model and prompt changes are compared on your past tickets
  overnight, and a reviewer challenger is shadowed on live PRs before you
  promote it.
- **An independent reviewer before you.** A model from a different family runs
  the tests, coverage, a vacuous-test check and a run check before it reads the
  diff.

What it costs you: it runs only on macOS, you run and maintain the worker
yourself, local models need a machine that can hold them, and so far it has
been proven only on its own repo, by one user.
