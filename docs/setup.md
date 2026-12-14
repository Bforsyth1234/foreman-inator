# Setting up foreman-inator

This guide takes you from nothing to a first pull request. It describes what
the code does. The owner has run these steps on their own Mac, but not yet
from scratch on a second account (todo #32's live check); the live checks
still open are listed in [todo.md](../todo.md#live-checks), and the steps most
likely to differ on a real Mac are marked **Not yet checked live**.

Terms used below:

- **Ticket:** the worker's record of one labeled issue.
- **Attempt:** one run of one model on a ticket: write the change, then run the checks.
- **Tier:** one of three cost levels: by default 1 is a local model, 2 is an
  open-weights cloud model (GLM), 3 is Claude.
- **Kickback:** a change sent back, by you (request changes) or by the AI
  reviewer, with a note and optionally a tag.
- **Hand-over:** the worker stops working on a ticket and gives it to you,
  with a comment on the issue that says why.

## Prerequisites

| What | Why | How to get it |
| --- | --- | --- |
| macOS | The sandbox uses `sandbox-exec`; the service uses launchd; keys use the Keychain | |
| git 2.31 or newer | One git worktree per attempt | `xcode-select --install` or `brew install git` |
| [uv](https://docs.astral.sh/uv/) | Installs the `fman` command (and Python 3.12+ if needed) | see the uv docs |
| [OpenCode](https://opencode.ai/docs/) | The coding agent each attempt runs | `curl -fsSL https://opencode.ai/v2/install \| bash` or `brew install anomalyco/tap/opencode-v2` |
| [Ollama](https://ollama.com/download) | Serves the local models | `brew install ollama` or the app |
| The local model | Tier 1, the router and the clarify check | `ollama pull inkling-2-mini` (and `ollama pull qwen3.8:27b` only for a [local tier 2](#keeping-tier-2-local)) |
| `embeddinggemma` (optional at first) | The nearest-neighbor router, which starts after 50 accepted tickets | `ollama pull embeddinggemma` |
| Cloud API keys | Tier 2 and 3 writers and the AI reviewer | a Z.ai GLM key and an Anthropic API key |

The install commands for git, OpenCode and Ollama are the ones `fman setup`
prints when a tool is missing. The worker needs **OpenCode 2.5.x** (built and
checked against 2.5.0): `fman setup` reports any other version as missing, and
the worker waits, with one log line saying why, until it is 2.5.x. To run a
different OpenCode binary than the `opencode` on your PATH (a side-by-side
install), set `opencode_bin = "/path/to/opencode"` in `config.toml`: the
worker (launchd's included), chats, `fman setup` and `fman status` all use
that one setting, and `fman status` shows the binary and its version. OpenCode
2.5 keeps its own state under `~/.foreman-inator/opencode-v2`; the 1.18 state
under `~/.foreman-inator/opencode` is left as it was, and chats started before
the switch cannot be resumed (a chat says so and starts a new session).

SPEC.md notes that Inkling 2 Mini needs Ollama 0.40.17 or newer and is about
20 GB. Start Ollama before running setup, so setup can see which models are
pulled.

Without cloud keys the worker still runs tier 1 on the local model. A ticket
that reaches tier 2 or 3 fails there and ends with a hand-over, and the AI
review cannot make its model call, so PRs reach you without an AI verdict (the
reviewer's code checks still run).

### Keeping tier 2 local

Tier 2 defaults to GLM in the cloud (todo #70): a cloud attempt costs a few
cents and is much faster than a 27B model on a Mac. To keep tier 2 on your Mac
instead, `ollama pull qwen3.8:27b` and list the models in
`~/.foreman-inator/config.toml` with Qwen at tier 2 (the table is in
[configuration.md](configuration.md#models)). A config file written before
#70 that already lists Qwen at tier 2 keeps working unchanged.

## 1. Install the `fman` command

The package is not on PyPI. Install it straight from GitHub, from the repo's
`main` branch:

```bash
uv tool install git+https://github.com/Bforsyth1234/foreman-inator
```

If that fails, or you want a branch that is not merged yet, install from a
checkout:

```bash
git clone https://github.com/Bforsyth1234/foreman-inator.git
cd foreman-inator
git checkout <branch>
uv tool install .
```

Both forms take the fde-kit dependency from its git repo
(`https://github.com/Bforsyth1234/fde-kit`), as `pyproject.toml` says.

Check it worked:

```bash
fman --version
```

`foreman-inator` is the same command under its long name. If your shell cannot
find `fman`, run `uv tool update-shell` and open a new terminal.

Run the installed command, not `uv run fman` from a checkout: the worker's own
virtual environment then leaks into the sandboxed attempts (todo #54).

## 2. Run `fman setup`

```bash
fman setup
```

Options (see [commands.md](commands.md#fman-setup)):

- `--allowed-user <login>`: a GitHub login allowed to start work. Repeatable.
  When the App is created on your personal account, your login is added
  automatically.
- `--org <org>`: create the App under an organization instead. Setup then asks
  for an allowed login, because the organization itself cannot apply labels.
- `--app-name <name>`: the App's name (at most 34 characters; App names are
  unique across GitHub). The default is `foreman-inator-` plus six random hex
  characters, so the bot account is `<that name>[bot]`.
- `--no-service`: skip the launchd agents.
- `--repo <owner/name>`: work on exactly these repos, without a question.
  Repeatable. It replaces the `repos` list in `config.toml`; a repo the App's
  installation cannot see is not added and setup says so.
- `--public`: create the App as public, so other GitHub accounts can install
  it and your worker works on their repos. The key stays on your Mac. Off by
  default; read [publishing.md](publishing.md) first (for most people, each
  person creating their own App is the better choice).

What happens, in order:

1. **Create the App.** The terminal prints
   `Opening your browser to create the App: http://127.0.0.1:<port>/start`.
   That local page forwards to GitHub's "Create GitHub App" page with the
   settings filled in. Click **Create GitHub App**. GitHub sends the browser
   back to the local page, which says "App created. You can close this tab and
   return to the terminal." You have 30 minutes. The App is private, has no
   webhook (the worker polls), and asks for these permissions:

   | Permission | Access | Used for |
   | --- | --- | --- |
   | Issues | Read and write | Read labeled issues, post questions, hand-overs and summaries |
   | Pull requests | Read and write | Open draft PRs, mark them ready, post the AI review, read your reviews |
   | Contents | Read and write | Push the `fman/...` branches |
   | Metadata | Read | Required by GitHub for every App |
   | Checks | Read | Read GitHub CI results for the PR head |
   | Actions | Read | Read the log of a failing Actions job |

   **Not yet checked live:** whether GitHub accepts a manifest with no
   `hook_attributes` (todo #8).

2. **Install it.** If the App has no installation yet, setup opens
   `https://github.com/apps/<app-name>/installations/new` and waits up to 15
   minutes. GitHub's page starts on "All repositories". Choose **Only select
   repositories** and pick the repos the worker may work on: the App can then
   read and write only those.

3. **Choose the repos to work on.** Setup never adds repos on its own. The
   worker polls every repo in the `repos` list of `config.toml`, at least one
   GitHub request per repo every 45 seconds, so the list is yours to choose:

   | The installation covers | What setup does |
   | --- | --- |
   | Up to 5 repos you picked with "Only select repositories" | Adds them, and says so. |
   | More than 5 repos, or "All repositories" | Lists them, numbered, and asks which ones to work on. Type names or numbers separated by commas or spaces, `all` for every one, or press Enter for none yet. Then it prints how to narrow the installation itself (below). |
   | Any number, and you passed `--repo` | Uses exactly the `--repo` repos. No question. |
   | Any number, and there is no terminal (setup run from a script) | Adds nothing and says how to add repos. |

   To narrow what the App can see on GitHub, open the installation's settings
   page, `https://github.com/settings/installations/<installation id>` (for an
   organization,
   `https://github.com/organizations/<org>/settings/installations/<installation id>`),
   and under **Repository access** choose **Only select repositories**. Setup
   prints the exact URL.

   If the App was created before the Checks and Actions permissions were added,
   setup prints how to add them.

4. **Check dependencies.** Setup prints one line per check, `[ok ]` or
   `[MISSING]`, for git, `opencode`, `ollama` and each tier 1 and 2 model, with
   the command to run for anything missing. It never installs anything itself.
   It does not check `embeddinggemma`.

5. **Install the launchd agents.** Unless you passed `--no-service`, two agents
   go into `~/Library/LaunchAgents/` and are loaded at once:

   | Agent | Runs | When |
   | --- | --- | --- |
   | `com.foreman-inator.worker` | `<path to fman> run` | At login, and restarted whenever it stops. It starts now. |
   | `com.foreman-inator.experiments` | `<path to fman> experiment run --all` | Nightly at 02:00 local time, at low priority. With no experiment started it has nothing to do. |

Setup ends with `Config written to ~/.foreman-inator/config.toml.`

Running `fman setup` again is safe: it reuses the App in `config.toml` (when
`app.pem` is still there), adds new installations, and reinstalls the agents.
It leaves the `repos` list exactly as it is: a repo you removed stays removed,
and repos the installation can see but the list does not have are counted as
available, not added. If nothing else changed, `config.toml` is not rewritten.
Re-run it after changing `[experiments] nightly_hour`, which is read only when
the agent is installed.

Optional: to have the worker react to a label in seconds instead of at the
next poll, give setup a webhook relay with `--relay-url`. Polling keeps
working without it. See [relay.md](relay.md).

### Changing the repos later

```bash
fman repo list                  # the repos the worker polls
fman repo list --available      # also the ones the installation can see but are not listed
fman repo add <owner/name> ...
fman repo remove <owner/name> ...
```

`fman repo add` checks that the App's installation can see each repo, because
the worker would only get errors polling one it cannot see. If one is not
visible, nothing is added and the command prints the installation's settings
URL, where **Repository access** adds the repo (`--no-check` skips the check).
`fman repo remove` deletes nothing: the repo's tickets stay in the database
and nothing on GitHub changes. From its next poll the worker stops polling
that repo and starts no work on its tickets. Add the repo back to pick them up
again.

The running worker re-reads `config.toml` when it changes, so either command
applies from its next poll without a restart. Only the fields listed in
[configuration.md](configuration.md) (the App identity, the model ladder, the
sandbox, the embedder, the relay) need one.

When the list has more than 20 repos, the worker's log starts with a warning
that gives the count and about how many GitHub requests an hour the issue
listings alone take (143 repos is about 11,440 an hour; an installation's limit
starts at 5,000 an hour).

### What lands in `~/.foreman-inator/`

Every folder is mode 700, and `app.pem` and `config.toml` are mode 600.
Set `FOREMAN_INATOR_HOME` to use another folder.

| Path | Contents |
| --- | --- |
| `app.pem` | Your App's private key |
| `config.toml` | App id, installation ids, allowed users, repos, models; see [configuration.md](configuration.md) |
| `foreman-inator.db` | Tickets, attempts, reviews, spend, experiments (SQLite; created by the worker) |
| `traces/` | One trace per ticket, plus full check output and CI logs |
| `recordings/` | Every attempt's and review's model responses and tool results (they contain your code) |
| `worktrees/` | A bare mirror per repo and one worktree per attempt |
| `logs/` | `worker.out.log`, `worker.err.log`, `experiments.out.log`, `experiments.err.log` |
| `sandbox/`, `opencode/`, `replays/` | Per-attempt scratch space, per-attempt OpenCode config, experiment mirrors |
| `cache/` | Package caches per repo (`cache/<owner>/<name>/`), shared by that repo's installs |

#### What gets deleted, and when

Once a day (when the worker starts, then every 24
hours) the worker prunes this folder. Run the same thing by hand with
`fman prune`; `fman prune --dry-run` lists what would go and deletes nothing,
and `--days N` changes the retention for that run.

- `recordings/<ticket>/` and `traces/<ticket>/` (spans and saved check, install
  and CI logs): deleted once older than the retention period, `retention_days`
  in the config, 90 by default. A merged ticket's files are never deleted, nor
  those of a ticket that is still open or has an attempt running.
- `sandbox/` and `opencode/attempts/`: leftovers of a launch that did not clean
  up after itself (a crash or a kill). One goes 24 hours after its last change
  once its attempt has ended or its experiment has finished; never while the
  attempt or experiment is running, and never for an attempt of a merged
  ticket. An entry not named after an attempt waits the full retention period.
- `replays/work/`: an experiment's verify logs, once the experiment is no
  longer running and the folder is older than the retention period.
- `cache/<owner>/<name>/`: only for a repo no longer in `repos`, and not while
  one of its attempts runs. Re-adding the repo fills the cache again on the
  next install.

Nothing else is pruned: the database, `worktrees/` (removed when a ticket ends)
and `logs/` are kept.

## 3. Store the cloud keys

```bash
fman config set-key glm
fman config set-key anthropic
```

Each command prompts for the key without echoing it and stores it in the macOS
Keychain under the service `foreman-inator`. The default config already refers
to these two names (`api_key_ref = "keychain:foreman-inator/glm"` and
`"keychain:foreman-inator/anthropic"`); the `anthropic` key serves both Claude
models. The worker reads a key at the moment it calls the model, so a running
worker picks up a new key without a restart. `config.toml` refuses anything
that looks like a key typed into it.

The default GLM endpoint is the Z.ai Coding Plan URL
(`https://api.z.ai/api/coding/paas/v4`). To use other cloud models, edit the
`[[models]]` list: see [configuration.md](configuration.md#models).

**Not yet checked live:** whether the Keychain asks for permission when the
launchd worker first reads a key.

## 4. Your first issue

### Create the labels

The worker reads these labels. Create them on the repo's Labels page
(`https://github.com/<owner>/<repo>/labels`), or with the GitHub CLI, for example
`gh label create agent`. The worker adds and removes `needs-info` itself.

| Label | Put it on | Effect |
| --- | --- | --- |
| `agent` | Issue | Start work. Removing it drops the ticket. |
| `tier:1`, `tier:2`, `tier:3` | Issue | Start on that tier instead of the router's pick. |
| `review:skip` | Issue | Skip the AI review; the PR is handed to you once the checks pass. |
| `kickback:wrong`, `kickback:incomplete`, `kickback:broke`, `kickback:style` | PR | Tag your request for changes. `wrong` moves the writer up a tier at once. |
| `needs-info` | Issue | Added by the worker when it asked questions. Remove it to have the worker go ahead as written. |

Only labels applied by a user in `allowed_users` count, and the same goes for
reviews and answers to questions.

### Label an issue

Pick a small issue (a typo, a one-function fix) in a repo the App is installed
on, and add `agent`. The worker polls every 45 seconds. Then:

1. A small local model checks whether the issue can be worked on as written.
   If not, the bot posts numbered questions and adds `needs-info`.
   Answer in a comment, or remove `needs-info`. It asks only once per ticket.
2. The router picks the start tier and the first attempt starts.
3. When the change passes the repo's checks, the bot opens a draft PR from
   `fman/issue-<n>/a1` that says "Closes #<n>" and lists the model, tier and cost.
4. The worker waits for GitHub CI on the PR head, then runs the AI review and
   posts it as a comment review on the PR.
5. The PR is marked ready for review (GitHub notifies you) after an approve
   from the AI reviewer, or after a hand-over.

Watch it with:

```bash
fman status
```

and in the worker log, `~/.foreman-inator/logs/worker.err.log`.

The worker finds the repo's check command itself: a Makefile `test` or `check`
target, a `test` script in `package.json` (npm, pnpm or yarn by lockfile),
pytest for a Python project (`uv run pytest`, `poetry run pytest` or
`python3 -m pytest`), or `swift test` for a Swift package. If it finds none, it
flags the ticket on the issue once. Save a command for the repo and the ticket
continues on the next pass:

```bash
fman repo set-verify <owner/name> 'make test'
```

Before the writer starts, the worker installs the repo's dependencies in the
new worktree: a command you saved with `fman repo set-install`, else one it
detects from the lockfile (`uv sync --locked`, `poetry install`, `npm ci`,
pnpm or yarn, `swift package resolve`). That one step may reach the network on
ports 80 and 443; from then on everything runs inside the sandbox with no
network. A repo with no detectable command needs `fman repo set-install` when
its checks depend on installed packages. If the install fails or times out,
the ticket is flagged once (`setup_failed: dependency_install`) with the log
tail, and no model is tried. To skip the step for a repo, set
`[sandbox_install] "owner/name" = "off"` in `config.toml`.

If a repo's checks themselves need the network (they download data, or call a
service), allow it for that repo in `config.toml`, which also lets the check
code send anything it can read:

```toml
[sandbox_network]
"owner/name" = "allow"
```

### Start every open issue at once: `fman sweep`

```bash
fman sweep <owner/name> --dry-run        # preview only: nothing is labeled
fman sweep <owner/name> --limit 3        # preview, one confirmation, then label
```

`fman sweep` labels the repo's open issues `agent` for you. It picks open
issues with no `agent` label, no open ticket and no `fman/` PR yet; narrow it
with `--label`, `--exclude-label`, `--author` and `--limit N`. Issues whose
author is not on `allowed_users` are skipped unless you pass
`--include-any-author` (the preview says when you did).

The preview lists each issue's predicted files, the tier it would start on and
its wave. A wave is a group of issues that name no file in common, so they can
run side by side; issues that name no files are listed apart, since they may
still collide once they have a diff. Waves are not barriers: the worker starts a
ticket as soon as its files are free (file locks and `max_parallel_per_repo`).
The preview ends with the issue count, the waves, and an estimate of the cloud
spend (issues starting on a cloud tier times your average cost per accepted
ticket, or "unknown" before you have one) next to what is left of the spend
caps. Answer the one question (or pass `--yes`) and the labels go on, a second
or so apart, with progress printed. Running it again is safe: issues already
labeled are skipped.

The labels are applied with your own GitHub CLI login, never the App's token,
because the worker only counts an `agent` label put on by an allowed user.
Install [`gh`](https://cli.github.com/) and log in first; if it is missing or
logged out, `fman sweep` prints the step and stops:

```bash
gh auth login --hostname github.com --git-protocol https --web
```

So that a sweep of 40 issues does not put 40 PRs on you at once, the worker
opens at most `max_open_prs_per_repo` (default 5; 0 = no cap) open `fman/` PRs
per repo. Attempts still run; a passed attempt waits to open its PR until one
of the open ones is merged or closed. That wait is not a failure (nothing is
counted or flagged), and `fman status` shows it as `waiting: open-PR cap (5/5)`.

## 5. Review the PR

Your review decides the outcome:

| You do | What happens |
| --- | --- |
| Approve and merge | Accept. The merge is what counts. The issue is closed and the bot posts a one-line summary: model, attempts, kickbacks, cost. |
| Request changes | Kickback. Your review comment, plus any line comments on that review, goes to the next attempt as the note. Add a `kickback:<tag>` label to the PR before you submit the review to tag it. |
| Close the issue without merging | Dropped. The ticket is left out of the metrics. The draft PR stays open; close it yourself. |

How a kickback is handled:

- The first request for changes on a model: one more attempt on the same model
  with your note.
- The second, or one tagged `kickback:wrong`: the next attempt moves up one
  rung (the next model in the escalation ladder; see
  [how-it-works.md](how-it-works.md#escalation)).
- Requesting changes on a handed-over PR starts new work on it.

Reviews on an older commit of the PR are ignored, as are reviews and labels
from users not in `allowed_users`. If the PR's base branch moves and the PR no
longer merges cleanly, the worker makes a rebase attempt (at most two per
ticket) and reviews the result again.

To start a ticket over, remove the `agent` label (the ticket is dropped), close
its draft PR, and add `agent` again (a new ticket).

## 6. Reading `fman status`

`fman status` reads the database only, so it works whether or not the worker
is running. It lists tickets under TODO, IN PROGRESS, TESTING (waiting for
your review), DONE and DROPPED (`--closed N` sets how many closed ones to
show), then a summary line, the champion lines, the repo count line, the
cloud spend line and the sandbox line.

| Line | Meaning | What to do |
| --- | --- | --- |
| `WAITING: spend approval (spend_cap: ... cap $5.00 reached); run fman approve-spend <id>` | A cloud call would pass the daily or monthly cap, so it was refused before it was sent. | Run `fman approve-spend <id>` to allow one more attempt (and its review), or wait for the cap to reset; the ticket then resumes on its own. |
| `WAITING: on files held by ticket(s) #N` | Another open ticket holds a file this one needs. | Nothing; it starts when the other ticket is merged or dropped. |
| `WAITING: GitHub CI on the PR head` | Local checks passed; the worker waits for the PR's CI. | Nothing. With no CI after 2 minutes it continues; still pending after 30 minutes, it continues with a note. A red job sends the change back with the job's log. |
| `WAITING: needs-info: answer the question on the issue, or remove the label` | The bot asked questions on a vague issue. | Answer in a comment, or remove `needs-info`. |
| `WAITING: on issue #N (not merged yet)` | The issue says `Depends on #N` (or `Blocked by #N`) and #N is not merged. With `no agent label: it may be done by hand`, #N has no ticket. | Nothing; it starts once #N's PR is merged or #N is closed as completed. |
| `FLAGGED: dependency: <why>` | A declared dependency can never be met as written: closed as not planned, its ticket dropped without a merge, no such issue, or a cycle. | Fix the `Depends on` line (or the issue it names); the flag clears on its own on the next poll. |
| `FLAGGED: <reason>` | The ticket was handed to you. The reason starts with a code, for example `checks_failed`, `kickback_cap`, `ai_kickback_cap`, `kickback_wrong`, `reviewer_handover`, `no_reviewer`, `review_skipped`, `rebase_cap`, `no_verify_command`, `sandbox_unavailable`, `setup_failed`, `interrupted`, `publish_failed`. The same explanation is on the issue. | Review the PR if there is one. For `no_verify_command`, run `fman repo set-verify`. For `setup_failed: dependency_install`, run `fman repo set-install` with the repo's install command. Otherwise fix the cause and start the ticket over. |
| `attempt 1 (first, glm, tier 2, 165 credits (plan, estimated) · $0.14 amortised so far · $0.85 at list price): running` | The attempt runs on a flat-fee plan (GLM Coding Plan): it has used an estimated 165 of the plan's credits and has cost nothing extra; $0.14 is its share of the plan's monthly fee over the credits used so far this month, and $0.85 is what the same calls would cost pay-per-token. A pay-per-token attempt shows dollars, e.g. `$0.63 of $1.50`. | Nothing. The spend line's `GLM credits` part shows the plan's use against its 5-hour and weekly limits. |
| `Repos: N in config.toml (fman repo list).` | How many repos the worker polls. Above 20 it adds the hourly GitHub request estimate. | `fman repo remove <owner/name>` for any you do not want worked on (applies on the next poll). |
| `Sandbox: on (sandbox-exec).` | Model-written code runs sandboxed. | Nothing. |
| `!!! Sandbox: OFF (sandbox = "off" in config): model-written code runs unsandboxed. !!!` | `sandbox = "off"` is set. | Set it back to `"on"` unless you accept the risk. |
| `cloud spend: $X of $5.00 today, $Y of $50.00 this month; experiments ...` | Spend against the caps. | Change the caps in `[spend_caps]`. |

`FLAGGED: sandbox_unavailable` means the sandbox could not start, so nothing
ran for that ticket: the sandbox fails closed. `sandbox = "off"` in
`config.toml` is the only way past it, and every PR description and
`fman status` then say so.

## 7. Metrics

```bash
fman metrics
```

serves a local page at `http://127.0.0.1:8642` (`--port` to change it):
accept rates, kickbacks, escalation, cost per accepted ticket and trend lines,
per model, filterable by model, repo and dates. It also has `/traces` (step
through a recorded ticket), `/failures`, `/experiments`, `/resources` (what
Ollama holds, memory and local slots), `/experiments/manage` (start,
propose and promote experiments), `/activity` (live work, with a Retry button
on flagged tickets), `/settings` (edit config; saved changes apply on the
worker's next poll) and `/tiers` (models and providers per tier, with each
model's reasoning effort). See
[how-it-works.md](how-it-works.md#metrics-and-the-trace-viewer).

## 8. Stopping, restarting and uninstalling

The launchd agent restarts the worker whenever it stops, so stop it through
launchctl:

```bash
launchctl bootout gui/$(id -u)/com.foreman-inator.worker
```

This lasts until your next login. To restart it (needed only after changing
one of the fields [configuration.md](configuration.md) lists as read at
start):

```bash
launchctl kickstart -k gui/$(id -u)/com.foreman-inator.worker
```

Do not run `fman run` by hand while the agent is loaded. Without the agent,
`fman run` runs the worker in the foreground (Ctrl-C stops it cleanly) and
`fman run --once` does one pass and exits.

To remove foreman-inator:

1. Remove both launchd agents:

   ```bash
   fman setup --uninstall-service
   ```

2. Remove the command:

   ```bash
   uv tool uninstall foreman-inator
   ```

3. Delete the App on GitHub: your account's Settings, Developer settings,
   GitHub Apps, the App, then Advanced and Delete. This also removes its
   installations.
4. Delete the API keys from the Keychain (Keychain Access, or
   `security delete-generic-password -s foreman-inator -a glm` and the same
   with `-a anthropic`).
5. Delete the data folder, which holds the App key and recordings of your code:

   ```bash
   rm -rf ~/.foreman-inator
   ```

Draft PRs and `fman/...` branches the bot created stay on GitHub until you
close or delete them.
