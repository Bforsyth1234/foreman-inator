"""#195: what merged into the base branch after the attempt started, for the reviewer.

The reviewer judges ``base_sha..head`` and would otherwise never see another ticket's
change that merged in between (a renamed function, a changed default, a second edit to
the same behaviour). ``collect`` reads it from the local mirror (no GitHub API, no
network): the first-parent commits of the base branch's tip (``refs/remotes/origin/<base>``
as of the mirror's last fetch, ``base_tip``) that neither the attempt's base commit nor
its head already has, limited to the "neighbouring" set: files in the directories of the
files the ticket's diff touches (which includes those files themselves).

Nothing is collected (``None``) when the base has not moved, when the head already has
the tip (a rebased attempt), or when nothing neighbouring changed, so the review prompt is
then byte-identical to one without this feature.

The section is size-capped at ``MERGED_BUDGET`` characters (commit list plus diff): hunks
are kept newest first until the budget is used, and the older ones are dropped with a
note saying how many hunks and characters were left out. ``render`` fills
``prompts/merged-in-v1.md``; the commit subjects and the diff are untrusted text, defused
and fenced as data like the ticket's own diff.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources
from string import Template

from fde_kit.prompts import PromptRef, load_prompt

from foreman_inator.runner.worktree import RepoMirror, _git
from foreman_inator.tickets.prompt import clip_head, defuse

MERGED_PROMPT_NAME = "merged-in-v1"
#: The whole section's data (commit list plus diff), in characters: about a third of the
#: ticket's own ``DIFF_BUDGET``, so a review stays inside the model's input limit.
MERGED_BUDGET = 20_000
#: The newest first-parent commits looked at (older ones are counted, not read).
MAX_COMMITS = 50
SUBJECT_BUDGET = 120
_SEP = "\x00\x00"
_GLOB_SPECIAL = re.compile(r"([*?\[\]\\])")
_HUNK = re.compile(r"^@@ ", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class MergedCommit:
    sha: str
    subject: str


@dataclass(frozen=True, slots=True)
class MergedIn:
    """What merged into the base since the attempt's base commit, neighbouring files only."""

    base_sha: str
    tip_sha: str
    commits: tuple[MergedCommit, ...]  # oldest first; only those touching the set
    other_commits: int  # merged since, but touching no neighbouring file
    older_commits: int  # touching the set, but older than the newest MAX_COMMITS
    diff: str  # already bounded, with the drop note at the top when cut
    dropped_hunks: int = 0
    dropped_chars: int = 0


def base_tip(mirror: RepoMirror, branch: str | None) -> str | None:
    """SHA of ``refs/remotes/origin/<branch>`` in the mirror (the base as of the last
    fetch), or None when there is no such ref. Never raises: no tip means no section."""
    if not branch:
        return None
    try:
        proc = _git(
            ["rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}^{{commit}}"],
            cwd=mirror.mirror_path,
            check=False,
        )
    except Exception:
        return None
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and sha else None


def neighbour_dirs(changed: Sequence[str]) -> list[str]:
    """The directories of the ticket's changed files (``""`` for the repo root)."""
    return sorted({posixpath.dirname(p) for p in changed if p})


def _pathspecs(dirs: Sequence[str]) -> list[str]:
    """Glob pathspecs matching exactly the files directly in ``dirs`` (``*`` does not
    cross ``/`` in glob magic)."""
    out = []
    for d in dirs:
        esc = _GLOB_SPECIAL.sub(r"\\\1", d)
        out.append(f":(glob){esc}/*" if esc else ":(glob)*")
    return out


def collect(
    mirror: RepoMirror,
    base_sha: str,
    head_sha: str,
    tip_sha: str | None,
    changed: Sequence[str],
    *,
    budget: int = MERGED_BUDGET,
) -> MergedIn | None:
    """What merged since ``base_sha`` on the base branch at ``tip_sha`` that ``head_sha``
    does not already have, limited to the neighbouring set of ``changed``; None when
    there is nothing (see the module docstring). Raises git's error (the caller drops the
    section)."""
    if not tip_sha or not base_sha or tip_sha == base_sha or not changed:
        return None
    cwd = mirror.mirror_path
    rng = ["--first-parent", tip_sha, f"^{base_sha}", f"^{head_sha}"]
    total = int(_git(["rev-list", "--count", *rng], cwd=cwd).stdout.strip() or "0")
    if total == 0:
        return None
    specs = _pathspecs(neighbour_dirs(changed))
    near = int(_git(["rev-list", "--count", *rng, "--", *specs], cwd=cwd).stdout.strip() or "0")
    if near == 0:
        return None
    out = _git(
        [
            "log", "--diff-merges=first-parent", "--reverse", f"--max-count={MAX_COMMITS}",
            "--no-color", "--no-ext-diff", "--no-textconv", "--format=%x00%x00%H%x00%s%x00",
            "-p", *rng, "--", *specs,
        ],
        cwd=cwd,
    ).stdout  # fmt: skip
    commits: list[tuple[MergedCommit, str]] = []
    for chunk in out.split(_SEP)[1:]:
        sha, _, rest = chunk.partition("\x00")
        subject, _, patch = rest.partition("\x00")
        commits.append((MergedCommit(sha.strip(), subject.strip()), patch.strip("\n")))
    if not commits:
        return None
    listing = commit_list(tuple(c for c, _ in commits))
    diff, dropped, dropped_chars = _bounded(commits, max(0, budget - len(listing)))
    return MergedIn(
        base_sha=base_sha,
        tip_sha=tip_sha,
        commits=tuple(c for c, _ in commits),
        other_commits=max(0, total - near),
        older_commits=max(0, near - len(commits)),
        diff=diff,
        dropped_hunks=dropped,
        dropped_chars=dropped_chars,
    )


def commit_list(commits: Sequence[MergedCommit]) -> str:
    return "\n".join(
        f"- {c.sha[:12]} {clip_head(c.subject, SUBJECT_BUDGET) or '(no subject)'}" for c in commits
    )


def _units(commits: Sequence[tuple[MergedCommit, str]]) -> list[tuple[int, int, str, str]]:
    """``(commit index, file index, file header, hunk)`` in history order. A file diff
    with no hunk (a binary file, a mode change) is one unit with an empty hunk."""
    units = []
    for ci, (_, patch) in enumerate(commits):
        files = re.split(r"(?m)^(?=diff --git )", patch)
        for fi, fdiff in enumerate(f for f in files if f.strip()):
            starts = [m.start() for m in _HUNK.finditer(fdiff)]
            if not starts:
                units.append((ci, fi, fdiff.rstrip("\n"), ""))
                continue
            header = fdiff[: starts[0]].rstrip("\n")
            ends = [*starts[1:], len(fdiff)]
            for s, e in zip(starts, ends, strict=True):
                units.append((ci, fi, header, fdiff[s:e].rstrip("\n")))
    return units


def _bounded(commits: Sequence[tuple[MergedCommit, str]], budget: int) -> tuple[str, int, int]:
    """The diff, newest hunks kept first until ``budget`` characters; older hunks are
    dropped (with a note at the top). The newest hunk alone over budget is clipped."""
    units = _units(commits)
    kept: list[int] = []
    seen: set[tuple[int, int]] = set()
    seen_commits: set[int] = set()
    used = 0
    for i in range(len(units) - 1, -1, -1):
        ci, fi, header, hunk = units[i]
        cost = len(hunk) + 1
        if (ci, fi) not in seen:
            cost += len(header) + 1
        if ci not in seen_commits:
            cost += 60  # the commit's own header line
        if used + cost > budget and kept:
            break
        kept.append(i)
        seen.add((ci, fi))
        seen_commits.add(ci)
        used += cost
    kept.reverse()
    dropped = len(units) - len(kept)
    dropped_chars = sum(len(u[3]) or len(u[2]) for u in units[: len(units) - len(kept)])
    lines: list[str] = []
    if dropped:
        lines.append(
            f"[... {dropped} older hunks ({dropped_chars} characters) not shown: the "
            "size cap keeps the newest ...]"
        )
    last_c = last_f = None
    for i in kept:
        ci, fi, header, hunk = units[i]
        if ci != last_c:
            c = commits[ci][0]
            lines.append(f"### commit {c.sha[:12]} {clip_head(c.subject, SUBJECT_BUDGET)}")
            last_c, last_f = ci, None
        if fi != last_f:
            lines.append(header)
            last_f = fi
        if hunk:
            lines.append(hunk)
    text = "\n".join(lines)
    if len(text) > budget + 200:  # one hunk alone over the budget: clip it
        text = clip_head(text, budget)
    return text, dropped, dropped_chars


# --------------------------------------------------------------------------- prompt


def load_template(name: str = MERGED_PROMPT_NAME) -> PromptRef:
    folder = resources.files("foreman_inator") / "prompts"
    with resources.as_file(folder / f"{name}.md") as path:
        return load_prompt(str(path))


_COMMENT = re.compile(r"\A<!--.*?-->\n*", re.DOTALL)


def render(merged: MergedIn, template: PromptRef | None = None) -> str:
    """The section appended to the reviewer's user message. Untrusted text is defused."""
    template = template or load_template()
    body = _COMMENT.sub("", template.text).strip("\n")
    other = ""
    if merged.older_commits:
        other += (
            f"\n({merged.older_commits} older commits that changed nearby files are not "
            "shown: only the newest are.)"
        )
    if merged.other_commits:
        other += (
            f"\n({merged.other_commits} more commits merged since then changed no file near "
            "this change and are not shown.)"
        )
    return Template(body).substitute(
        base_short=merged.base_sha[:12],
        tip_short=merged.tip_sha[:12],
        commit_count=len(merged.commits),
        other_commits=other,
        commits=defuse(commit_list(merged.commits)),
        diff=defuse(merged.diff) or "(no diff text)",
    )
