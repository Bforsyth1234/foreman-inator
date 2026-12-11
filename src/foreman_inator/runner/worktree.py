"""Worktree manager: one clean git worktree per attempt, on an `fman/` branch.

On-disk layout, under the worktrees root (normally ``~/.foreman-inator/worktrees``)::

    <root>/<owner>/<repo>/.mirror                 bare clone; remote refs in refs/remotes/origin/*
    <root>/<owner>/<repo>/issue-<n>-a<attempt>    worktree on branch fman/issue-<n>/a<attempt>
    <root>/<owner>/<repo>/issue-<n>-b-a<attempt>  ab:pair side B (#16): fman/issue-<n>-b/a<attempt>
    <root>/<owner>/<repo>/scratch-<name>          scratch worktree at any commit, never pushes
    <root>/<owner>/<repo>/chat-<id>               chat session worktree on fman/chat/<id> (#71)
    <root>/<owner>/<repo>/.mirror.lock            cross-process lock around mirror changes

Invariant 7a lives here: the manager refuses to create, commit to or push any branch whose
name does not start with ``fman/``, and force-push is only ever sent to an ``fman/`` branch.

Every git call runs with global and system git config ignored, so a user's or CI runner's
settings (signing, hooks path, credential helpers, default branch) never change behaviour.
Commits use the identity passed in, never a global one.

Mirror lock (#71): every change to the mirror or its worktree list (fetch, ``worktree
add/remove/prune``, local branch deletes) holds ``flock`` on ``.mirror.lock`` beside the
mirror, so the worker and a chat host (``fman chat``, ``fman metrics``) in another process
never run git on one mirror at the same time. The lock is re-entrant within a process
(``create`` -> ``ensure`` -> ``prune``) and serialises threads too; the kernel drops it if
a process dies. It sits beside the mirror (not under ``<home>/run`` as the chat design
first said) so every process that opens the same mirror finds the same lock with no
configuration, and its name cannot collide between repos.

The push/fetch token is handed to git through ``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_0``/
``GIT_CONFIG_VALUE_0`` environment variables as an ``http.extraHeader``: it is never part of
the argv, never written to ``.git/config`` or the remote URL, and it is scrubbed from any
error message.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import functools
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

BRANCH_PREFIX = "fman/"
CHAT_PREFIX = "fman/chat/"  # #71: chat session branches (chat.CHAT_BRANCH_PREFIX)
MIRROR_DIRNAME = ".mirror"
LOCK_NAME = ".mirror.lock"
#: How long a mirror change waits for another process's (a fetch can take NETWORK_TIMEOUT).
LOCK_TIMEOUT = 1800.0
BASE_FILE = "fman-base"  # stored in the worktree's private git dir, never in the tree
NETWORK_TIMEOUT = 600.0
LOCAL_TIMEOUT = 120.0

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
#: ab:pair (#16): side A keeps the unpaired names; side B adds ``-b`` after the issue number.
PAIR_SIDES = ("a", "b")
_FMAN_BRANCH_RE = re.compile(r"^fman/issue-([0-9]{1,18})(-b)?/(?:a([0-9]{1,18})$)?")
_ATTEMPT_DIR_RE = re.compile(r"^issue-([0-9]{1,18})(-b)?-a([0-9]{1,18})$")
# Inherited variables that would point git at another repo or inject config.
_SCRUBBED_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
)


class WorktreeError(RuntimeError):
    """A git operation failed. The message never contains a token."""


class BranchRefused(WorktreeError):
    """The branch is not one foreman-inator may touch (invariant 7a)."""


class PushRefused(WorktreeError):
    """This worktree may not push (scratch worktrees, or a non-`fman/` target)."""


@dataclass(frozen=True)
class GitIdentity:
    """Author and committer for commits the manager makes (the App's bot in production)."""

    name: str = "foreman-inator[bot]"
    email: str = "foreman-inator[bot]@users.noreply.github.com"


DEFAULT_IDENTITY = GitIdentity()


@dataclass(frozen=True)
class DiffStats:
    """Size of a worktree's change against its base commit."""

    files: tuple[str, ...]
    insertions: int
    deletions: int

    @property
    def diff_files(self) -> int:
        return len(self.files)

    @property
    def diff_lines(self) -> int:
        return self.insertions + self.deletions


def _side_tag(side: str | None) -> str:
    """``""`` for an unpaired ticket or pair side A, ``"-b"`` for side B (#16)."""
    if side is None or side == "a":
        return ""
    if side == "b":
        return "-b"
    raise ValueError(f"pair side must be None, 'a' or 'b', got {side!r}")


def branch_name(issue: int, attempt: int, side: str | None = None) -> str:
    """The branch for one attempt: ``fman/issue-<n>/a<attempt>``; ab:pair side ``"b"``
    (#16) gets ``fman/issue-<n>-b/a<attempt>`` (side ``"a"`` keeps the unpaired name)."""
    tag = _side_tag(side)
    if issue < 1 or attempt < 1:
        raise ValueError("issue and attempt must be positive")
    return f"{BRANCH_PREFIX}issue-{issue}{tag}/a{attempt}"


def attempt_dir_name(issue: int, attempt: int, side: str | None = None) -> str:
    """The worktree directory for one attempt: ``issue-<n>-a<k>`` (side B: ``issue-<n>-b-a<k>``)."""
    tag = _side_tag(side)
    if issue < 1 or attempt < 1:
        raise ValueError("issue and attempt must be positive")
    return f"issue-{issue}{tag}-a{attempt}"


def parse_fman_branch(name: str) -> tuple[int, str | None, int | None] | None:
    """``(issue, side, attempt)`` for a worker issue branch, else None (#16).

    ``fman/issue-<n>/a<k>`` -> ``(n, None, k)``; ``fman/issue-<n>-b/a<k>`` -> ``(n, "b", k)``.
    Any other ``fman/issue-<n>[-b]/...`` tail gives ``attempt`` None, so a head branch is
    still tied to its issue (as ``sweep`` always did). Chat and other branches give None."""
    m = _FMAN_BRANCH_RE.match(name or "")
    if m is None:
        return None
    attempt = int(m.group(3)) if m.group(3) else None
    return int(m.group(1)), ("b" if m.group(2) else None), attempt


def parse_attempt_dir(name: str) -> tuple[int, str | None, int] | None:
    """``(issue, side, attempt)`` for a worktree directory name from :func:`attempt_dir_name`,
    else None (scratch, chat, mirror)."""
    m = _ATTEMPT_DIR_RE.match(name or "")
    if m is None:
        return None
    return int(m.group(1)), ("b" if m.group(2) else None), int(m.group(3))


def chat_branch_name(session_id: int) -> str:
    """A chat session's branch: ``fman/chat/<id>`` (7a: under ``fman/``)."""
    if isinstance(session_id, bool) or not isinstance(session_id, int) or session_id < 1:
        raise ValueError(f"chat session id must be a positive int, not {session_id!r}")
    return f"{CHAT_PREFIX}{session_id}"


def check_chat_base(base_branch: str) -> str:
    """The base branch a chat may start from: a plain branch name, never an ``fman/``
    branch (decision 5: a chat must not continue a ticket's branch, it would collide
    with the worker's next attempt). ``origin/`` and ``refs/...`` spellings are checked
    the same way. Returns the bare name; raises :class:`BranchRefused`."""
    name = base_branch.strip() if isinstance(base_branch, str) else ""
    for prefix in ("refs/remotes/origin/", "refs/heads/", "origin/"):
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break
    if not name or name.startswith((BRANCH_PREFIX, "refs/", "origin/")):
        raise BranchRefused(
            f"refusing chat base {base_branch!r}: a chat starts from the repo's base branch, "
            "never from an fman/ branch"
        )
    ok = subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{name}"],
        env=_base_env(),
        capture_output=True,
        timeout=LOCAL_TIMEOUT,
    )
    if ok.returncode != 0:
        raise BranchRefused(f"refusing chat base {base_branch!r}: not a valid branch name")
    return name


def check_branch(branch: str) -> str:
    """Return ``branch`` if foreman-inator may own it, else raise :class:`BranchRefused`."""
    if not isinstance(branch, str) or not branch.startswith(BRANCH_PREFIX):
        raise BranchRefused(f"refusing branch {branch!r}: worker branches must start with 'fman/'")
    if branch == BRANCH_PREFIX:
        raise BranchRefused(f"refusing branch {branch!r}: not a valid fman/ branch name")
    ok = subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{branch}"],
        env=_base_env(),
        capture_output=True,
        timeout=LOCAL_TIMEOUT,
    )
    if ok.returncode != 0:
        raise BranchRefused(f"refusing branch {branch!r}: not a valid git branch name")
    return branch


# --------------------------------------------------------------------------- git plumbing


def _base_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_ENV}
    for k in list(env):
        if k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            del env[k]
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )
    if extra:
        env.update(extra)
    return env


def _auth_header(token: str) -> str:
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return f"Authorization: Basic {basic}"


def _secrets(token: str | None) -> list[str]:
    if not token:
        return []
    return [token, _auth_header(token).split()[-1]]


def _redact(text: str, token: str | None) -> str:
    for secret in _secrets(token):
        text = text.replace(secret, "***")
    return text


log = logging.getLogger(__name__)


def _git(
    args: Sequence[str],
    *,
    cwd: Path,
    token: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = LOCAL_TIMEOUT,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    extra = dict(env or {})
    if token:
        extra.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.extraHeader",
            GIT_CONFIG_VALUE_0=_auth_header(token),
        )
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=_base_env(extra),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise WorktreeError(f"git {args[0]} timed out after {timeout:.0f}s") from None
    except OSError as exc:
        raise WorktreeError(f"could not run git: {exc}") from None
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        msg = f"git {' '.join(args[:2])} failed ({proc.returncode}): {detail}"
        raise WorktreeError(_redact(msg, token))
    return proc


def clear_index_skips(path: Path | str, env: Mapping[str, str] | None = None) -> list[str]:
    """Clear every assume-unchanged and skip-worktree bit in ``path``'s index before
    staging, so nothing changed in the worktree can stay out of a commit: not a bit the
    writer set itself (``git update-index --assume-unchanged``) to keep a change out of
    the commit the checks verified, nor one any tool left behind. Returns the paths it
    cleared. ``env`` picks another index (``GIT_INDEX_FILE``), as ``_diff`` does."""
    out = _git(["ls-files", "-v", "-z"], cwd=path, env=env, check=False).stdout
    assumed, skipped = [], []
    for entry in out.split("\0"):
        if len(entry) < 3:
            continue
        tag, name = entry[0], entry[2:]
        if tag.islower():
            assumed.append(name)
        if tag.upper() == "S":
            skipped.append(name)
    if assumed:
        _git(["update-index", "--no-assume-unchanged", "--", *assumed], cwd=path, env=env,
             check=False)  # fmt: skip
    if skipped:
        _git(["update-index", "--no-skip-worktree", "--", *skipped], cwd=path, env=env,
             check=False)  # fmt: skip
    if (assumed or skipped) and env is None:
        log.warning("cleared git index bits before committing: %s", ", ".join(assumed + skipped))
    return assumed + skipped


def _validate_clone_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme in ("http", "https") and (parts.username or parts.password):
        raise WorktreeError("clone URL must not embed credentials; pass the token separately")


# --------------------------------------------------------------------------- worktree


@dataclass
class Worktree:
    """One checked-out worktree. ``branch`` is None for a detached scratch worktree."""

    mirror: RepoMirror
    path: Path
    branch: str | None
    base_sha: str
    can_push: bool = True
    _removed: bool = field(default=False, repr=False)

    # -- inspection ---------------------------------------------------------

    def head_sha(self) -> str:
        return _git(["rev-parse", "HEAD"], cwd=self.path).stdout.strip()

    def _diff(self, args: Sequence[str]) -> str:
        """``git diff --cached <base>`` over a throwaway index holding the whole tree.

        Covers committed, uncommitted and untracked (non-ignored) changes without touching
        the worktree's real index.
        """
        git_index = Path(_git(["rev-parse", "--git-path", "index"], cwd=self.path).stdout.strip())
        if not git_index.is_absolute():
            git_index = self.path / git_index
        with tempfile.TemporaryDirectory(prefix="fman-index-") as tmp:
            index = Path(tmp) / "index"
            if git_index.exists():
                # copy2 keeps the index's mtime: git treats an entry written in the
                # index's own second as "racy" and compares its content. A fresh mtime
                # made a same-size edit in that second invisible (CI, whole-second git).
                shutil.copy2(git_index, index)
            env = {"GIT_INDEX_FILE": str(index)}
            # the copy keeps any assume-unchanged / skip-worktree bit, which would hide
            # that file's change from the checks and review while the commit has it
            clear_index_skips(self.path, env)
            _git(["add", "-A"], cwd=self.path, env=env)
            return _git(
                ["diff", "--cached", "--no-renames", "--no-color", *args, self.base_sha],
                cwd=self.path,
                env=env,
            ).stdout

    def changed_files(self) -> list[str]:
        """Paths changed against the base commit (renames listed as delete + add)."""
        return sorted(p for p in self._diff(["--name-only", "-z"]).split("\0") if p)

    def snapshot(self, ref: str) -> str:
        """Record the whole worktree (committed, uncommitted and untracked, not ignored
        files) as a commit on ``ref`` in the mirror, touching neither the branch nor the
        index; returns its SHA. A chat takes one before each turn: a tool that deletes
        the worktree mid-turn (``opencode_worktree_remove``, which the stop rule can be
        too late for) then costs at most that turn's edits. Recover with ``git -C
        <mirror> checkout <ref> -- .`` in a fresh checkout, or ``git archive <ref>``."""
        git_index = Path(_git(["rev-parse", "--git-path", "index"], cwd=self.path).stdout.strip())
        if not git_index.is_absolute():
            git_index = self.path / git_index
        with tempfile.TemporaryDirectory(prefix="fman-snap-") as tmp:
            index = Path(tmp) / "index"
            if git_index.exists():
                shutil.copy2(git_index, index)
            env = {"GIT_INDEX_FILE": str(index)}
            clear_index_skips(self.path, env)
            _git(["add", "-A"], cwd=self.path, env=env)
            tree = _git(["write-tree"], cwd=self.path, env=env).stdout.strip()
        ident = self.mirror.identity
        env = {"GIT_AUTHOR_NAME": ident.name, "GIT_AUTHOR_EMAIL": ident.email,
               "GIT_COMMITTER_NAME": ident.name, "GIT_COMMITTER_EMAIL": ident.email}  # fmt: skip
        sha = _git(["commit-tree", tree, "-p", self.head_sha(), "-m", f"snapshot {ref}"],
                   cwd=self.path, env=env).stdout.strip()  # fmt: skip
        _git(["update-ref", ref, sha], cwd=self.path)
        return sha

    def restore_instruction_files(self) -> list[str]:
        """Undo every change to a nested ``AGENTS.md`` / ``CLAUDE.md`` (any case, below
        the root) against the base: a changed or deleted one is checked out from the base,
        an added one (written blind, or brought in inside a moved folder or a package) is
        removed. Returns the paths it undid.

        For a sandboxed writer such a change is never legitimate: it cannot read those
        files, and a ticket that owns one is refused before the run
        (``worker_attempt.instruction_file_refusal``). Committed, it would reach later
        writers through the repo's conventions. Undoing it, rather than failing the
        attempt, keeps the rest of the work."""
        from foreman_inator.runner.sandbox import nested_instruction_files

        clear_index_skips(self.path)
        undone = nested_instruction_files(self.changed_files())
        for rel in undone:
            in_base = _git(["cat-file", "-e", f"{self.base_sha}:{rel}"], cwd=self.path,
                           check=False).returncode == 0  # fmt: skip
            if in_base:
                _git(["checkout", self.base_sha, "--", rel], cwd=self.path, check=False)
                continue
            target = self.path / rel
            if target.is_symlink() or target.is_file():
                target.unlink()
            _git(["rm", "-q", "--cached", "--ignore-unmatch", "--", rel], cwd=self.path,
                 check=False)  # fmt: skip
        if undone:
            log.warning("undid changes to nested instruction files: %s", ", ".join(undone))
        return undone

    def diff_stats(self) -> DiffStats:
        files: list[str] = []
        ins = dels = 0
        for rec in self._diff(["--numstat", "-z"]).split("\0"):
            if not rec:
                continue
            added, removed, path = rec.split("\t", 2)
            files.append(path)
            ins += int(added) if added.isdigit() else 0  # "-" for binary files
            dels += int(removed) if removed.isdigit() else 0
        return DiffStats(files=tuple(sorted(files)), insertions=ins, deletions=dels)

    def diff_text(self) -> str:
        """The full unified diff against the base commit (binary files as stubs)."""
        return self._diff([])

    def conflicted_files(self) -> list[str]:
        """Paths git still lists as unmerged (after ``replay_onto_base``), sorted."""
        out = _git(["diff", "--name-only", "--diff-filter=U", "-z"], cwd=self.path).stdout
        return sorted({p for p in out.split("\0") if p})

    # -- writes -------------------------------------------------------------

    def _current_branch(self) -> str | None:
        proc = _git(["symbolic-ref", "-q", "--short", "HEAD"], cwd=self.path, check=False)
        return proc.stdout.strip() or None

    def commit_all(self, message: str) -> str | None:
        """Stage everything and commit as the mirror's identity. Returns the SHA, or None
        when there is nothing to commit. Refuses unless HEAD is this worktree's fman/ branch."""
        current = self._current_branch()
        if current is None or current != self.branch:
            raise BranchRefused(
                f"refusing to commit: HEAD is {current or 'detached'!r}, expected {self.branch!r}"
            )
        check_branch(current)
        clear_index_skips(self.path)
        _git(["add", "-A"], cwd=self.path)
        if _git(["diff", "--cached", "--quiet"], cwd=self.path, check=False).returncode == 0:
            return None
        ident = self.mirror.identity
        env = {
            "GIT_AUTHOR_NAME": ident.name,
            "GIT_AUTHOR_EMAIL": ident.email,
            "GIT_COMMITTER_NAME": ident.name,
            "GIT_COMMITTER_EMAIL": ident.email,
        }
        _git(
            ["commit", "--no-verify", "--no-gpg-sign", "-q", "-m", message],
            cwd=self.path,
            env=env,
        )
        return self.head_sha()

    def push(
        self, token: str | None, *, remote_branch: str | None = None, force: bool = False
    ) -> None:
        """Push this worktree's branch to ``remote_branch`` (default: the same name).

        Both names must start with ``fman/``. ``force`` is how a later attempt replaces the
        PR's branch (#12); it is only ever applied to an ``fman/`` target.
        """
        if not self.can_push or self.branch is None:
            raise PushRefused(f"worktree {self.path.name} is a scratch worktree and never pushes")
        src = check_branch(self.branch)
        dst = check_branch(remote_branch or self.branch)
        refspec = f"{'+' if force else ''}refs/heads/{src}:refs/heads/{dst}"
        _git(
            ["push", "--porcelain", "--no-verify", "origin", refspec],
            cwd=self.path,
            token=token,
            timeout=NETWORK_TIMEOUT,
        )

    def remove(self, *, delete_branch: bool = True) -> None:
        """Remove the worktree (and its local branch). Safe to call twice or after a crash."""
        self.mirror._remove_path(self.path)
        if delete_branch and self.branch and self.branch.startswith(BRANCH_PREFIX):
            self.mirror._delete_local_branch(self.branch)
            if self.branch.startswith("fman/chat/") and self.mirror._mirror_ok():
                # the chat's pre-turn snapshot (``snapshot``) goes with its branch
                ref = "refs/fman/chat-snapshots/" + self.branch.rsplit("/", 1)[-1]
                _git(["update-ref", "-d", ref], cwd=self.mirror.mirror_path, check=False)
        self._removed = True


@dataclass(frozen=True)
class Replay:
    """The result of ``RepoMirror.replay_onto_base`` (#43)."""

    worktree: Worktree
    conflicted: tuple[str, ...]  # files holding conflict markers, sorted; () = clean
    previous_sha: str  # the PR head whose change was replayed

    @property
    def clean(self) -> bool:
        return not self.conflicted


# --------------------------------------------------------------------------- mirror lock


class MirrorLock:
    """``flock`` on one lock file, re-entrant per thread and exclusive across threads and
    processes.

    One instance per lock path per process (``mirror_lock``): the outermost ``held()``
    takes a thread lock, then the file lock; nested calls on the same thread only count.
    flock locks belong to the open file, so a second ``open`` of the same path in this
    process would deadlock against the first: the registry prevents that."""

    def __init__(self, path: Path, timeout: float = LOCK_TIMEOUT) -> None:
        self.path = path
        self.timeout = timeout
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._fd: int | None = None

    @contextlib.contextmanager
    def held(self) -> Iterator[None]:
        if not self._thread_lock.acquire(timeout=self.timeout):
            raise WorktreeError(f"timed out after {self.timeout:.0f}s waiting for {self.path}")
        try:
            if self._depth == 0:
                self._fd = self._take()
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0 and self._fd is not None:
                    fd, self._fd = self._fd, None
                    with contextlib.suppress(OSError):
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
        finally:
            self._thread_lock.release()

    def _take(self) -> int:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        end = time.monotonic() + self.timeout
        delay = 0.01
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise WorktreeError(
                            f"timed out after {self.timeout:.0f}s waiting for {self.path} "
                            "(another process is changing this mirror)"
                        ) from None
                    time.sleep(delay)
                    delay = min(delay * 2, 0.25)
        except BaseException:
            os.close(fd)
            raise


_LOCKS: dict[str, MirrorLock] = {}
_LOCKS_GUARD = threading.Lock()


def mirror_lock(path: Path | str) -> MirrorLock:
    """This process's one ``MirrorLock`` for ``path``."""
    key = os.path.abspath(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = MirrorLock(Path(key))
        return lock


def _locked[F: Callable[..., Any]](method: F) -> F:
    """Run a ``RepoMirror`` method under its mirror lock."""

    @functools.wraps(method)
    def wrapper(self: RepoMirror, *args: Any, **kw: Any) -> Any:
        with self.lock.held():
            return method(self, *args, **kw)

    return wrapper  # type: ignore[return-value]


# --------------------------------------------------------------------------- mirror


class RepoMirror:
    """The bare mirror for one GitHub repo plus the worktrees beside it."""

    def __init__(
        self,
        root: Path | str,
        repo: str,
        clone_url: str,
        *,
        identity: GitIdentity = DEFAULT_IDENTITY,
    ) -> None:
        if not _REPO_RE.match(repo) or any(p in (".", "..") for p in repo.split("/")):
            raise ValueError(f"repo must look like 'owner/name', got {repo!r}")
        _validate_clone_url(clone_url)
        self.root = Path(root)
        self.repo = repo
        self.clone_url = clone_url
        self.identity = identity
        self.repo_dir = self.root / repo
        self.mirror_path = self.repo_dir / MIRROR_DIRNAME
        self.lock = mirror_lock(self.repo_dir / LOCK_NAME)

    # -- mirror maintenance ---------------------------------------------------

    def _mirror_ok(self) -> bool:
        if not (self.mirror_path / "HEAD").exists():
            return False
        proc = _git(["rev-parse", "--is-bare-repository"], cwd=self.mirror_path, check=False)
        return proc.returncode == 0 and proc.stdout.strip() == "true"

    @_locked
    def ensure(self, token: str | None = None) -> Path:
        """Create the mirror if missing (or half-made by a crash), then fetch. Idempotent."""
        if not self._mirror_ok():
            if self.mirror_path.exists():
                shutil.rmtree(self.mirror_path)
            self.mirror_path.mkdir(parents=True)
            m = self.mirror_path
            _git(["init", "-q", "--bare"], cwd=m)
            _git(["config", "remote.origin.url", self.clone_url], cwd=m)
            _git(["config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"], cwd=m)
            _git(["config", "gc.auto", "0"], cwd=m)
        else:
            _git(["config", "remote.origin.url", self.clone_url], cwd=self.mirror_path)
        self.prune()
        self.fetch(token)
        return self.mirror_path

    @_locked
    def fetch(self, token: str | None = None) -> None:
        _git(
            ["fetch", "-q", "--prune", "--no-tags", "origin"],
            cwd=self.mirror_path,
            token=token,
            timeout=NETWORK_TIMEOUT,
        )

    @_locked
    def prune(self) -> None:
        """Forget worktrees whose directories are gone (e.g. after a crash)."""
        if self.mirror_path.exists():
            _git(["worktree", "prune"], cwd=self.mirror_path, check=False)

    def resolve(self, ref: str) -> str:
        """SHA of a commit: a remote branch name (``main``), ``origin/x``, or any commit-ish."""
        for cand in (f"refs/remotes/origin/{ref}", ref):
            proc = _git(
                ["rev-parse", "--verify", "-q", f"{cand}^{{commit}}"],
                cwd=self.mirror_path,
                check=False,
            )
            if proc.returncode == 0:
                return proc.stdout.strip()
        raise WorktreeError(f"unknown ref {ref!r} in {self.repo}")

    # -- worktrees --------------------------------------------------------------

    def attempt_path(self, issue: int, attempt: int, *, side: str | None = None) -> Path:
        return self.repo_dir / attempt_dir_name(issue, attempt, side)

    @_locked
    def create(
        self,
        base_branch: str,
        issue: int,
        attempt: int,
        *,
        token: str | None = None,
        fetch: bool = True,
        start_point: str | None = None,
        side: str | None = None,
    ) -> Worktree:
        """A fresh worktree on ``fman/issue-<n>/a<attempt>`` from ``origin/<base_branch>``
        (ab:pair ``side="b"``: ``fman/issue-<n>-b/a<attempt>``, #16).

        ``start_point`` (a commit or ``origin/fman/...``) starts the branch from earlier
        work instead, while diffs stay measured against the base branch's commit. When the
        base branch has moved past that work's base, the work is carried onto the current
        base (a squash merge, committed) so the attempt gets the base's fixes; if that
        conflicts, the branch starts from ``start_point`` as it is. A stale worktree or
        branch for the same attempt is replaced.
        """
        branch = check_branch(branch_name(issue, attempt, side))
        if fetch or not self._mirror_ok():
            self.ensure(token)
        base_sha = self.resolve(base_branch)
        start_sha = self.resolve(start_point) if start_point else base_sha
        stale = start_sha != base_sha and not self._is_ancestor(base_sha, start_sha)
        path = self.attempt_path(issue, attempt, side=side)
        self._remove_path(path)
        self._delete_local_branch(branch)
        first = base_sha if stale else start_sha
        _git(
            ["worktree", "add", "-q", "--no-track", "-b", branch, str(path), first],
            cwd=self.mirror_path,
        )
        if stale and not self._carry_onto_base(path, start_sha, base_sha):
            _git(["checkout", "-q", "-B", branch, start_sha], cwd=path)
        _write_base(path, base_sha)
        return Worktree(self, path, branch, base_sha, can_push=True)

    def _is_ancestor(self, ancestor: str, sha: str) -> bool:
        args = ["merge-base", "--is-ancestor", ancestor, sha]
        return _git(args, cwd=self.mirror_path, check=False).returncode == 0

    def _carry_onto_base(self, path: Path, start_sha: str, base_sha: str) -> bool:
        """Squash ``start_sha``'s own change (since its merge base with ``base_sha``) onto
        the worktree at ``base_sha`` and commit it. False, with the worktree reset, when
        git cannot do it cleanly (a conflict)."""
        ident = self.identity
        env = {
            "GIT_AUTHOR_NAME": ident.name,
            "GIT_AUTHOR_EMAIL": ident.email,
            "GIT_COMMITTER_NAME": ident.name,
            "GIT_COMMITTER_EMAIL": ident.email,
        }
        clear_index_skips(path)
        merge = _git(["merge", "--squash", "-q", start_sha], cwd=path, env=env, check=False)
        if merge.returncode != 0:
            _git(["reset", "-q", "--hard", base_sha], cwd=path, check=False)
            return False
        if _git(["diff", "--cached", "--quiet"], cwd=path, check=False).returncode != 0:
            msg = f"Carry earlier attempts' work ({start_sha[:12]}) onto {base_sha[:12]}"
            _git(["commit", "-q", "--no-verify", "-m", msg], cwd=path, env=env)
        return True

    @_locked
    def replay_onto_base(
        self,
        base_branch: str,
        issue: int,
        attempt: int,
        *,
        previous: str,
        token: str | None = None,
        fetch: bool = True,
        side: str | None = None,
    ) -> Replay:
        """#43: a fresh worktree for ``attempt`` on ``origin/<base_branch>`` (the moved base)
        with the change of ``previous`` (the PR head: a commit or ``origin/fman/...``)
        replayed onto it, for the model to finish.

        The change is a squash merge of ``previous`` (everything since its merge base with
        the new base), left uncommitted. Where it conflicts, git's markers (``<<<<<<<``,
        ``=======``, ``>>>>>>>``) stay in the files and ``Replay.conflicted`` lists them;
        ``commit_all`` later stages the resolved files. Diffs are measured against the new
        base. Nothing is pushed: the worker force-pushes the result to the ticket's own
        ``fman/`` PR branch (invariant 7a)."""
        if fetch or not self._mirror_ok():
            self.ensure(token)
        prev_sha = self.resolve(previous)
        wt = self.create(base_branch, issue, attempt, token=token, fetch=False, side=side)
        ident = self.identity
        env = {
            "GIT_AUTHOR_NAME": ident.name,
            "GIT_AUTHOR_EMAIL": ident.email,
            "GIT_COMMITTER_NAME": ident.name,
            "GIT_COMMITTER_EMAIL": ident.email,
        }
        proc = _git(
            ["merge", "--squash", "--no-verify", "-q", prev_sha], cwd=wt.path, env=env, check=False
        )
        conflicted = tuple(wt.conflicted_files())
        if proc.returncode != 0 and not conflicted:
            detail = (proc.stderr or proc.stdout).strip()
            raise WorktreeError(f"replaying {prev_sha[:12]} onto {base_branch} failed: {detail}")
        return Replay(wt, conflicted, prev_sha)

    @_locked
    def scratch(self, commit: str, name: str, *, branch: str | None = None) -> Worktree:
        """A throwaway worktree at ``commit`` that can never push (reviewer revert check,
        replays). Detached by default; pass an ``fman/`` ``branch`` to allow local commits."""
        if not _NAME_RE.match(name):
            raise ValueError(f"bad scratch name {name!r}")
        if not self._mirror_ok():
            raise WorktreeError(f"no mirror for {self.repo}; call ensure() first")
        sha = self.resolve(commit)
        path = self.repo_dir / f"scratch-{name}"
        self._remove_path(path)
        if branch is not None:
            check_branch(branch)
            self._delete_local_branch(branch)
            args = ["worktree", "add", "-q", "--no-track", "-b", branch, str(path), sha]
        else:
            args = ["worktree", "add", "-q", "--detach", str(path), sha]
        _git(args, cwd=self.mirror_path)
        _write_base(path, sha)
        return Worktree(self, path, branch, sha, can_push=False)

    def open(self, issue: int, attempt: int, *, side: str | None = None) -> Worktree:
        """Reattach to an existing attempt worktree (after a worker restart)."""
        path = self.attempt_path(issue, attempt, side=side)
        base = _read_base(path)
        if base is None:
            raise WorktreeError(f"no worktree for issue {issue} attempt {attempt}")
        return Worktree(self, path, branch_name(issue, attempt, side), base, can_push=True)

    def worktrees(self) -> list[Path]:
        """Paths of the worktrees git knows about for this mirror (excluding the mirror)."""
        if not self._mirror_ok():
            return []
        out = _git(["worktree", "list", "--porcelain"], cwd=self.mirror_path).stdout
        paths = [Path(line[9:]) for line in out.splitlines() if line.startswith("worktree ")]
        mirror = self.mirror_path.resolve()
        return [p for p in paths if p.resolve() != mirror]

    @_locked
    def cleanup_issue(self, issue: int, side: str | None = None) -> None:
        """Remove every attempt worktree and local branch for an issue (after merge or drop).
        Remote branches are left alone.

        ab:pair (#16): only ``side``'s names are touched. ``None``/``"a"`` is the unpaired
        layout (``issue-<n>-a*``, ``fman/issue-<n>/``), so cleaning side A or an unpaired
        ticket never removes side B's worktrees, and ``"b"`` never removes side A's."""
        tag = _side_tag(side)
        want_side = "b" if tag else None
        for path in sorted(self.repo_dir.glob(f"issue-{issue}{tag}-a*")):
            parsed = parse_attempt_dir(path.name)
            if parsed is not None and parsed[0] == issue and parsed[1] == want_side:
                self._remove_path(path)
        self.prune()
        for branch in self._local_branches(f"{BRANCH_PREFIX}issue-{issue}{tag}/"):
            self._delete_local_branch(branch)

    # -- chat sessions (#71) -----------------------------------------------------

    def chat_path(self, session_id: int) -> Path:
        chat_branch_name(session_id)  # validates the id
        return self.repo_dir / f"chat-{session_id}"

    @_locked
    def create_chat(
        self,
        base_branch: str,
        session_id: int,
        *,
        token: str | None = None,
        fetch: bool = True,
    ) -> Worktree:
        """A chat session's worktree, ``chat-<id>`` on ``fman/chat/<id>``, from
        ``origin/<base_branch>`` only: the base must be a branch on the remote and never
        an ``fman/`` one (decision 5, ``check_chat_base``). The base commit goes in
        ``fman-base`` as for attempts, so diffs are measured against it.

        Unlike an attempt, an existing chat worktree is never replaced (it is a kept,
        ended session with the user's work in it): ``WorktreeError``; reattach with
        ``open_chat``. A half-made one (no ``fman-base``) is cleared first."""
        base = check_chat_base(base_branch)
        branch = check_branch(chat_branch_name(session_id))
        path = self.chat_path(session_id)
        if _read_base(path) is not None:
            raise WorktreeError(f"chat {session_id} already has a worktree; use open_chat")
        if fetch or not self._mirror_ok():
            self.ensure(token)
        proc = _git(
            ["rev-parse", "--verify", "-q", f"refs/remotes/origin/{base}^{{commit}}"],
            cwd=self.mirror_path,
            check=False,
        )
        if proc.returncode != 0:
            raise WorktreeError(f"no branch {base!r} on the remote of {self.repo}")
        base_sha = proc.stdout.strip()
        self._remove_path(path)
        self._delete_local_branch(branch)
        _git(
            ["worktree", "add", "-q", "--no-track", "-b", branch, str(path), base_sha],
            cwd=self.mirror_path,
        )
        _write_base(path, base_sha)
        return Worktree(self, path, branch, base_sha, can_push=True)

    def open_chat(self, session_id: int) -> Worktree:
        """Reattach to a kept chat worktree (an ``ended`` session, or after a restart).
        Refuses one whose HEAD is no longer its ``fman/chat/<id>`` branch."""
        path = self.chat_path(session_id)
        base = _read_base(path)
        if base is None:
            raise WorktreeError(f"no worktree for chat {session_id}")
        branch = chat_branch_name(session_id)
        head = _git(["symbolic-ref", "-q", "--short", "HEAD"], cwd=path, check=False)
        current = head.stdout.strip()
        if current != branch:
            raise BranchRefused(
                f"chat {session_id} worktree is on {current or 'a detached HEAD'!r}, "
                f"expected {branch!r}"
            )
        return Worktree(self, path, branch, base, can_push=True)

    # -- internals --------------------------------------------------------------

    def _local_branches(self, prefix: str) -> list[str]:
        if not self._mirror_ok():
            return []
        out = _git(
            ["for-each-ref", "--format=%(refname:short)", f"refs/heads/{prefix}"],
            cwd=self.mirror_path,
        ).stdout
        return [b for b in out.splitlines() if b]

    @_locked
    def _remove_path(self, path: Path) -> None:
        path = Path(path)
        if path.parent.resolve() != self.repo_dir.resolve() or path.name == MIRROR_DIRNAME:
            raise WorktreeError(f"refusing to remove {path}: not a worktree of {self.repo}")
        if self._mirror_ok() and path.exists():
            _git(
                ["worktree", "remove", "--force", "--force", str(path)],
                cwd=self.mirror_path,
                check=False,
            )
        if path.exists():
            shutil.rmtree(path)
        self.prune()

    @_locked
    def _delete_local_branch(self, branch: str) -> None:
        if not branch.startswith(BRANCH_PREFIX) or not self._mirror_ok():
            return
        _git(["branch", "-D", "-q", branch], cwd=self.mirror_path, check=False)


def _private_git_dir(path: Path) -> Path | None:
    dotgit = path / ".git"
    if not dotgit.is_file():
        return None
    text = dotgit.read_text().strip()
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text[len("gitdir:") :].strip())
    return gitdir if gitdir.is_absolute() else (path / gitdir).resolve()


def _write_base(path: Path, sha: str) -> None:
    gitdir = _private_git_dir(path)
    if gitdir is None:
        raise WorktreeError(f"{path} is not a linked worktree")
    (gitdir / BASE_FILE).write_text(sha + "\n")


def _read_base(path: Path) -> str | None:
    gitdir = _private_git_dir(path) if path.exists() else None
    f = gitdir / BASE_FILE if gitdir else None
    return f.read_text().strip() if f and f.exists() else None


# --------------------------------------------------------------------------- manager


class WorktreeManager:
    """Entry point for the worker: one :class:`RepoMirror` per repo under ``root``."""

    def __init__(self, root: Path | str, *, identity: GitIdentity = DEFAULT_IDENTITY) -> None:
        self.root = Path(root)
        self.identity = identity

    def mirror(self, repo: str, clone_url: str) -> RepoMirror:
        return RepoMirror(self.root, repo, clone_url, identity=self.identity)

    def create(
        self,
        repo: str,
        base_branch: str,
        ticket: int,
        attempt: int,
        *,
        clone_url: str,
        token: str | None = None,
        start_point: str | None = None,
        side: str | None = None,
    ) -> Worktree:
        """Fetch and create the worktree for attempt ``attempt`` of issue ``ticket``."""
        return self.mirror(repo, clone_url).create(
            base_branch, ticket, attempt, token=token, start_point=start_point, side=side
        )

    def repos(self) -> Iterator[str]:
        """``owner/name`` of every repo with a mirror on disk."""
        for m in sorted(self.root.glob(f"*/*/{MIRROR_DIRNAME}")):
            yield f"{m.parent.parent.name}/{m.parent.name}"
