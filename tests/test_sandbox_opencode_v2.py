"""Sandbox rules added for OpenCode 2.5 (checked on the real 2.5.0 binary under real
sandbox-exec, 2026-12-10):

* nested ``AGENTS.md`` / ``CLAUDE.md`` cannot be read (2.5 injects the one next to any
  file its read tool opens, and no setting stops it; a read it cannot open is skipped);
* nothing in the sandbox may connect to the OpenCode server's own port (the shell tool's
  environment holds the server password, so with a loopback network a writer could drive
  the server's API: 200 without the rule, refused with it).
"""

from __future__ import annotations

import re
from pathlib import Path

from foreman_inator.runner import opencode as oc
from foreman_inator.runner import sandbox as sb


def _policy(tmp: Path, **kw) -> sb.Policy:
    return sb.Policy(
        worktree=tmp / "wt", scratch=tmp / "scratch", home=tmp / "home",
        foreman_home=tmp / "home" / ".foreman-inator", **kw,
    )  # fmt: skip


def _deny_regex(profile: str, op: str = "file-read*") -> re.Pattern[str]:
    (line,) = [
        ln for ln in profile.splitlines()
        if "[Aa][Gg][Ee][Nn][Tt][Ss]" in ln and ln.startswith(f"(deny {op} ")
    ]  # fmt: skip
    return re.compile(line.split('(regex #"', 1)[1].rsplit('"))', 1)[0])


def test_no_new_nested_instruction_file_can_be_created(tmp_path: Path):
    """Creating (or renaming a file to) a nested AGENTS.md / CLAUDE.md is denied, as a
    file or a link: OpenCode 2.5 would inject one the writer made itself."""
    wt = str(tmp_path / "wt")
    profile = sb.render_profile(_policy(tmp_path, deny_nested_instructions=True))
    rx = _deny_regex(profile, "file-write-create")
    assert rx.match(f"{wt}/sub/AGENTS.md") and rx.match(f"{wt}/a/b/claude.md")
    assert not rx.match(f"{wt}/AGENTS.md") and not rx.match(f"{wt}/sub/new.py")
    # after the worktree's write allow, so it wins
    assert profile.index("(deny file-write-create") > profile.index("(allow file-write*")


def test_instruction_files_are_unreadable_except_the_roots_own(tmp_path: Path):
    """No ``AGENTS.md`` / ``CLAUDE.md`` (any case) is readable anywhere but at the
    worktree root (a link out of the worktree must not reach one either); symlinks with
    those names are refused their lookup too; the root's own and the writer's scratch
    dir are allowed again last."""
    wt = str(tmp_path / "wt")
    assert "Gg" not in sb.render_profile(_policy(tmp_path))  # off unless asked for
    profile = sb.render_profile(_policy(tmp_path, deny_nested_instructions=True))
    rx = _deny_regex(profile)
    for path in (f"{wt}/sub/AGENTS.md", f"{wt}/a/b/c/CLAUDE.md", f"{wt}/sub/agents.md",
                 f"{wt}/sub/Claude.MD", f"{wt}/pkg/.hidden/AGENTS.md",
                 f"{tmp_path}/scratch/d/AGENTS.md", "/opt/x/CLAUDE.md"):  # fmt: skip
        assert rx.search(path), path
    for path in ("sub/AGENTS.md.bak", "sub/MY_AGENTS.md", "sub/x.py", "sub/AGENTS.mdx"):
        assert not rx.search(f"{wt}/{path}"), path
    allows = [ln for ln in profile.splitlines()
              if ln.startswith("(allow file-read") and "[Aa][Gg]" in ln]  # fmt: skip
    (allow,) = [ln for ln in allows if ln.startswith("(allow file-read* (regex")]
    root = re.compile(allow.split('(regex #"', 1)[1].rsplit('"))', 1)[0])
    assert root.match(f"{wt}/AGENTS.md") and root.match(f"{wt}/claude.md")
    assert not root.match(f"{wt}/sub/AGENTS.md")
    # the root's own and the scratch dir's, each for reads and (links) for the lookup
    assert len(allows) == 4 and sum(f'(subpath "{tmp_path}/scratch")' in ln for ln in allows) == 2
    # after the worktree's read allow (last match wins); the allows after the denies
    assert profile.index("[Aa][Gg]") > profile.index(f'(subpath "{wt}")')
    deny = profile.index('(deny file-read* (regex #"/(')
    assert min(profile.index(ln) for ln in allows) > profile.index("(vnode-type SYMLINK)") > deny


def test_nested_instruction_files_helper_matches_the_profile():
    owned = ["src/x.py", "AGENTS.md", "pkg/AGENTS.md", "./docs/claude.md", "pkg/AGENTS.md.txt"]
    assert sb.nested_instruction_files(owned) == ["pkg/AGENTS.md", "./docs/claude.md"]


def test_the_servers_own_port_is_denied_last_on_every_network(tmp_path: Path):
    for network in ("none", "loopback", "allow"):
        profile = sb.render_profile(
            _policy(tmp_path, network=network, proxy_port=4100, deny_ports=(51234,))
        )
        lines = [ln for ln in profile.splitlines() if "network" in ln and "51234" in ln]
        assert lines == ['(deny network-outbound (remote ip "localhost:51234"))'], network
        # after every outbound allow: the last match wins
        allows = [i for i, ln in enumerate(profile.splitlines()) if "allow network" in ln]
        deny = profile.splitlines().index(lines[0])
        assert all(i < deny for i in allows), network
    assert "deny network-outbound" not in sb.render_profile(_policy(tmp_path, network="loopback"))


def test_the_opencode_server_asks_for_both(tmp_path: Path):
    wt = tmp_path / "wt"
    wt.mkdir()
    policy = sb.Policy.create(wt, tmp_path / "scratch", mode="on", home=tmp_path / "home")
    server = oc.OpenCodeServer(
        wt, config={}, attempt_dir=tmp_path / "a", shared_dir=tmp_path / "s", sandbox=policy
    )
    server.port = 51234  # chosen at start (free_port)
    bound = server.sandbox_policy()
    assert bound is not None
    assert bound.deny_nested_instructions and bound.deny_ports == (51234,)


def _repo(tmp: Path) -> Path:
    import os
    import subprocess

    wt = tmp / "repo"
    (wt / "sub").mkdir(parents=True)
    (wt / "b").mkdir()
    (wt / "sub" / "AGENTS.md").write_text("nested\n")
    (wt / "notes.txt").write_text("notes\n")
    (wt / "AGENTS.md").write_text("root\n")
    os.symlink("../notes.txt", wt / "b" / "AGENTS.md")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.email=x@y", "-c", "user.name=x", "commit", "-qm", "i"]):  # fmt: skip
        subprocess.run(["git", *args], cwd=wt, check=True, capture_output=True)
    return wt


def _flags(wt: Path) -> set[str]:
    import subprocess

    out = subprocess.run(["git", "ls-files", "-v"], cwd=wt, capture_output=True, text=True)
    return {ln[2:] for ln in out.stdout.splitlines() if ln[:1].islower()}


def test_instruction_links_are_refused_but_their_targets_stay_readable(tmp_path: Path):
    """The read deny is matched on the resolved path, so a nested ``AGENTS.md`` /
    ``CLAUDE.md`` symlink is refused its own lookup instead: reading through it fails,
    and its target (an ordinary file, or the root ``AGENTS.md``) stays readable. Covers
    a tracked link, one moved in inside a directory (no create rule sees that), and an
    instruction file reached through a link out of the worktree (real sandbox-exec)."""
    import os
    import subprocess

    import pytest

    wt = _repo(tmp_path)  # b/AGENTS.md -> ../notes.txt
    (wt / "c").mkdir()
    os.symlink("../AGENTS.md", wt / "c" / "CLAUDE.md")  # the common root link
    os.symlink("AGENTS.md", wt / "CLAUDE.md")  # a root link: readable
    subprocess.run(["git", "add", "-A"], cwd=wt, check=True)
    files, links = oc.unreadable_paths(wt)
    assert (sorted(files), sorted(links)) == (["sub/AGENTS.md"], ["b/AGENTS.md", "c/CLAUDE.md"])
    if not sb.SeatbeltBackend().available():
        pytest.skip("sandbox-exec enforcement runs on macOS only")
    scratch, outside = tmp_path / "scratch", tmp_path / "outside"
    for d in (scratch, tmp_path / "home", outside / "d", outside / "e"):
        d.mkdir(parents=True)
    os.symlink("../../repo/notes.txt", outside / "d" / "AGENTS.md")
    (outside / "e" / "AGENTS.md").write_text("outside rules\n")
    # the writer's own scratch (pytest's tmp dirs, fixtures) stays readable, links too
    (scratch / "t").mkdir()
    (scratch / "t" / "AGENTS.md").write_text("scratch\n")
    os.symlink("AGENTS.md", scratch / "t" / "CLAUDE.md")
    policy = sb.Policy.create(wt, scratch, mode="on", home=tmp_path / "home",
                              writes=[outside])  # fmt: skip
    server = oc.OpenCodeServer(
        wt, config={}, attempt_dir=tmp_path / "a", shared_dir=tmp_path / "s", sandbox=policy
    )
    bound = server.sandbox_policy()
    assert bound is not None
    script = (f"mv {outside}/d moved; ln -s {outside}/e out; "
              "cat b/AGENTS.md c/CLAUDE.md moved/AGENTS.md out/AGENTS.md sub/AGENTS.md; "
              f"cat notes.txt AGENTS.md CLAUDE.md {scratch}/t/CLAUDE.md")  # fmt: skip
    out = subprocess.run(sb.wrap(["/bin/sh", "-c", script], bound), cwd=wt,
                         capture_output=True, text=True)  # fmt: skip
    # only the targets by their own names, the root's link, and the scratch files
    assert out.stdout == "notes\nroot\nroot\nscratch\n", out.stderr
    assert out.stderr.count("Operation not permitted") == 5, out.stderr


def test_the_index_is_refreshed_before_the_run_and_left_unmarked(tmp_path: Path, monkeypatch):
    """Under the sandbox git could not hash a denied nested AGENTS.md ("fatal: cannot
    hash", real 2.5.0 run) when its index entry was stale. The server's start refreshes
    the index outside the sandbox; nothing is left in the worktree (no assume-unchanged
    marks a commit could forget), whether the start works or fails."""
    from fakes.opencode import FakeOpenCode, Script, say

    wt = _repo(tmp_path)
    fake = FakeOpenCode(tmp_path / "oc", Script([say("hi")]))
    monkeypatch.setattr(oc.sandbox_mod, "wrap", lambda argv, policy: list(argv))
    refreshed: list[list[str]] = []
    real = oc.refresh_index
    monkeypatch.setattr(oc, "refresh_index", lambda w, p: refreshed.append(list(p)) or real(w, p))
    policy = sb.Policy.create(wt, tmp_path / "scratch", mode="on", home=tmp_path / "home")
    server = oc.OpenCodeServer(
        wt, config={}, attempt_dir=tmp_path / "a", shared_dir=tmp_path / "s",
        opencode_bin=fake.bin, sandbox=policy,
    )  # fmt: skip
    server.start()
    server.stop()
    assert refreshed == [["sub/AGENTS.md"]] and _flags(wt) == set()

    def no_sandbox(argv, policy):
        raise sb.SandboxUnavailable("sandbox-exec missing")

    monkeypatch.setattr(oc.sandbox_mod, "wrap", no_sandbox)
    broken = oc.OpenCodeServer(
        wt, config={}, attempt_dir=tmp_path / "b", shared_dir=tmp_path / "s",
        opencode_bin=fake.bin, sandbox=policy,
    )  # fmt: skip
    import pytest

    with pytest.raises(sb.SandboxUnavailable):
        broken.start()
    assert _flags(wt) == set()


def _attempt_worktree(tmp: Path):
    """An attempt worktree made by the app's own manager, with a tracked nested AGENTS.md."""
    import subprocess

    from foreman_inator.runner.worktree import GitIdentity, WorktreeManager

    def git(*args: str, cwd: Path) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    remote = tmp / "remote" / "acme" / "widgets.git"
    remote.mkdir(parents=True)
    git("init", "-q", "--bare", "--initial-branch=trunk", cwd=remote)
    seed = tmp / "seed"
    (seed / "sub").mkdir(parents=True)
    git("init", "-q", "--initial-branch=trunk", cwd=seed)
    (seed / "sub" / "AGENTS.md").write_text("rules\n")
    (seed / "notes.txt").write_text("notes\n")
    git("add", "-A", cwd=seed)
    git("-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q", "-m", "first", cwd=seed)
    git("push", "-q", str(remote), "trunk", cwd=seed)
    mgr = WorktreeManager(tmp / "home" / "worktrees", identity=GitIdentity("bot", "b@x.y"))
    return mgr.create("acme/widgets", "trunk", 7, 1, clone_url=str(remote))


def test_a_commit_after_the_writer_set_index_bits_still_has_its_changes(tmp_path: Path):
    """The writer marks its own changes assume-unchanged / skip-worktree (to keep them out
    of the commit the checks saw), or a tool left such a bit: the diff the checks see and
    the commit both still have every change (``commit_all`` and the diff clear the bits;
    the chat PR, fork and attempt commits all go through ``commit_all``)."""
    import subprocess

    wt = _attempt_worktree(tmp_path)
    (wt.path / "sub" / "AGENTS.md").write_text("changed by the writer\n")
    (wt.path / "notes.txt").write_text("hidden change\n")
    subprocess.run(["git", "update-index", "--assume-unchanged", "sub/AGENTS.md"],
                   cwd=wt.path, check=True)  # fmt: skip
    subprocess.run(["git", "update-index", "--skip-worktree", "notes.txt"], cwd=wt.path,
                   check=True)  # fmt: skip
    st = subprocess.run(["git", "status", "--short"], cwd=wt.path, capture_output=True,
                        text=True)  # fmt: skip
    assert st.stdout == ""  # git alone would have committed nothing
    assert sorted(wt.changed_files()) == ["notes.txt", "sub/AGENTS.md"]
    head = wt.commit_all("the change")
    assert head is not None
    show = subprocess.run(["git", "show", "--name-only", "--format=", head], cwd=wt.path,
                          capture_output=True, text=True).stdout.split()  # fmt: skip
    assert sorted(show) == ["notes.txt", "sub/AGENTS.md"]
    assert _flags(wt.path) == set()


def test_changes_to_nested_instruction_files_are_undone_before_a_commit(tmp_path: Path):
    """The writer cannot read nested instruction files, but it can overwrite, delete or
    add one blind, or bring one in inside a moved folder: every such change is undone
    (the base version back, an added one removed); the rest of the work is kept."""
    import os
    import subprocess

    wt = _attempt_worktree(tmp_path)  # tracks sub/AGENTS.md and notes.txt
    p = wt.path
    (p / "sub" / "AGENTS.md").write_text("overwritten\n")
    (p / "other").mkdir()
    (p / "other" / "claude.md").write_text("added\n")
    (p / "moved" / "pkg").mkdir(parents=True)
    (p / "moved" / "pkg" / "AGENTS.md").write_text("came with a folder\n")
    (p / "moved" / "pkg" / "code.py").write_text("kept = 1\n")
    os.symlink("../notes.txt", p / "other" / "AGENTS.md")
    (p / "notes.txt").write_text("real work\n")
    undone = wt.restore_instruction_files()
    assert sorted(undone) == ["moved/pkg/AGENTS.md", "other/AGENTS.md", "other/claude.md",
                              "sub/AGENTS.md"]  # fmt: skip
    assert (p / "sub" / "AGENTS.md").read_text() == "rules\n"
    assert not (p / "other" / "claude.md").exists() and not (p / "moved/pkg/AGENTS.md").exists()
    assert not (p / "other" / "AGENTS.md").is_symlink()
    assert sorted(wt.changed_files()) == ["moved/pkg/code.py", "notes.txt"]
    (p / "sub" / "AGENTS.md").unlink()  # a deletion, staged too
    subprocess.run(["git", "add", "-A"], cwd=p, check=True)
    assert wt.restore_instruction_files() == ["sub/AGENTS.md"]
    head = wt.commit_all("work")
    assert head is not None
    show = subprocess.run(["git", "show", "--name-only", "--format=", head], cwd=p,
                          capture_output=True, text=True).stdout.split()  # fmt: skip
    assert sorted(show) == ["moved/pkg/code.py", "notes.txt"]
    assert wt.restore_instruction_files() == []
