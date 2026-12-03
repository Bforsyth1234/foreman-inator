"""Packaging checks (#31): what a published wheel and sdist would contain.

Builds the real distributions with ``uv build`` into ``tmp_path`` (never into the repo),
then checks package data, entry points and dependency metadata, and runs the built
wheel's own ``fman`` / ``foreman-inator`` entry points. The wheel is unpacked with
``--no-deps`` on top of this test environment, so no network is needed for that part.
If the build itself cannot run (no ``uv``, or it needs the network and there is none),
the tests skip instead of failing.

The release workflow (``.github/workflows/release.yml``) runs only on a tag or by hand, so
the rest of this file runs its ``build``-job checks against the built files here, and
checks that the workflow, ``pyproject.toml`` and ``docs/releasing.md`` agree. The release
checklist in ``docs/releasing.md`` is the maintainer's path through the first publish, so
it must carry the two things the issue asks for: the name check before that publish, and
TestPyPI before PyPI.
"""

from __future__ import annotations

import email
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import textwrap
import tomllib
import zipfile
from pathlib import Path

import pytest

from foreman_inator import __version__

REPO = Path(__file__).resolve().parents[1]
PKG_SRC = REPO / "src" / "foreman_inator"
WORKFLOW = REPO / ".github" / "workflows" / "release.yml"
RELEASING = REPO / "docs" / "releasing.md"
ENTRY_POINTS = {"foreman-inator", "fman"}
TAG_CHECK = "Read version; check it matches the tag"
CONTENTS_CHECK = "Check package contents and metadata"


def _online() -> bool:
    try:
        socket.create_connection(("pypi.org", 443), timeout=3).close()
    except OSError:
        return False
    return True


@pytest.fixture(scope="module")
def dists(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not on PATH")
    out = tmp_path_factory.mktemp("dist")
    proc = subprocess.run(
        [uv, "build", "--no-sources", "--out-dir", str(out), str(REPO)],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0:
        if not _online():
            pytest.skip(f"uv build needs the network and there is none:\n{proc.stderr}")
        pytest.fail(f"uv build failed:\n{proc.stderr}")
    wheels = list(out.glob("*.whl"))
    sdists = list(out.glob("*.tar.gz"))
    assert len(wheels) == 1 and len(sdists) == 1, list(out.iterdir())
    return {"wheel": wheels[0], "sdist": sdists[0], "dir": out}


def _package_data() -> set[str]:
    files = [*PKG_SRC.glob("prompts/*.md"), *PKG_SRC.glob("db/migrations/*.sql")]
    assert files, "no package data found in the source tree"
    return {p.relative_to(PKG_SRC.parent).as_posix() for p in files}


def _wheel_metadata(wheel: Path) -> email.message.Message:
    with zipfile.ZipFile(wheel) as zf:
        name = next(n for n in zf.namelist() if n.endswith(".dist-info/METADATA"))
        return email.message_from_bytes(zf.read(name))


def test_wheel_ships_every_prompt_and_migration_and_no_tests(dists: dict[str, Path]) -> None:
    with zipfile.ZipFile(dists["wheel"]) as zf:
        names = set(zf.namelist())
    missing = _package_data() - names
    assert not missing, f"package data missing from the wheel: {sorted(missing)}"
    assert "foreman_inator/cli.py" in names
    leaked = sorted(
        n
        for n in names
        if n.startswith("tests/")
        or "/tests/" in n
        or n.endswith("conftest.py")
        or "__pycache__" in n
        or n.endswith(".pyc")
    )
    assert not leaked, f"wheel contains test or cache files: {leaked}"


def test_sdist_ships_package_data_and_license(dists: dict[str, Path]) -> None:
    with tarfile.open(dists["sdist"]) as tf:
        names = {m.name.split("/", 1)[1] for m in tf.getmembers() if "/" in m.name}
    missing = {f"src/{p}" for p in _package_data()} - names
    assert not missing, f"package data missing from the sdist: {sorted(missing)}"
    assert {"LICENSE", "README.md", "pyproject.toml", "PKG-INFO"} <= names
    assert not any(n.startswith("tests/") for n in names)


def test_wheel_entry_points(dists: dict[str, Path]) -> None:
    with zipfile.ZipFile(dists["wheel"]) as zf:
        name = next(n for n in zf.namelist() if n.endswith(".dist-info/entry_points.txt"))
        text = zf.read(name).decode()
    assert "[console_scripts]" in text
    for script in ENTRY_POINTS:
        assert f"{script} = foreman_inator.cli:app" in text


def test_wheel_metadata_is_uploadable(dists: dict[str, Path]) -> None:
    """PyPI refuses direct URL requirements; the license must be the SPDX expression."""
    meta = _wheel_metadata(dists["wheel"])
    assert meta["Name"] == "foreman-inator"
    assert meta["License-Expression"] == "MIT"
    assert meta["Requires-Python"] == ">=3.12"
    requires = meta.get_all("Requires-Dist") or []
    direct = [r for r in requires if " @ " in r or "://" in r]
    assert not direct, f"direct URL requirements would be refused by PyPI: {direct}"
    # Documents the known gap (docs/releasing.md): fde-kit is a bare name in the wheel,
    # resolvable only where fde-kit is already installed or published.
    assert "fde-kit" in requires
    urls = meta.get_all("Project-URL") or []
    assert any(
        u.startswith("Repository, https://github.com/Bforsyth1234/foreman-inator") for u in urls
    )


def test_built_wheel_entry_points_run(dists: dict[str, Path], tmp_path: Path) -> None:
    """Unpack the wheel (no deps) and run its own entry points; every command is listed."""
    uv = shutil.which("uv")
    assert uv is not None
    target = tmp_path / "site"
    subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--offline",
            "--no-deps",
            "--no-config",
            "--python",
            sys.executable,
            "--target",
            str(target),
            str(dists["wheel"]),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    # Run each console script exactly as its entry point says, with the unpacked wheel
    # first on sys.path so it shadows the editable source install.
    runner = (
        "import sys\n"
        "from importlib.metadata import distribution\n"
        "import foreman_inator\n"
        f"assert foreman_inator.__file__.startswith({str(target)!r}), foreman_inator.__file__\n"
        "name = sys.argv.pop(1)\n"
        "ep = next(e for e in distribution('foreman-inator').entry_points if e.name == name)\n"
        "sys.argv[0] = name\n"
        "ep.load()()\n"
    )
    env = {**os.environ, "PYTHONPATH": str(target), "COLUMNS": "200", "NO_COLOR": "1"}

    def run(*args: str) -> str:
        proc = subprocess.run(
            [sys.executable, "-c", runner, *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    for script in sorted(ENTRY_POINTS):
        assert run(script, "--version").strip() == f"foreman-inator {__version__}"

    import typer

    from foreman_inator.cli import app

    commands = set(typer.main.get_command(app).commands)  # type: ignore[attr-defined]
    assert {"run", "status", "setup"} <= commands
    help_text = run("fman", "--help")
    missing = sorted(c for c in commands if c not in help_text)
    assert not missing, f"`fman --help` from the wheel does not list: {missing}"


def _inline_check(workflow: str, step: str) -> str:
    """The Python body of a ``python3 - <<'PY'`` step of the release workflow, dedented."""
    try:
        start = workflow.index(f"- name: {step}\n")
    except ValueError:
        pytest.fail(f"{WORKFLOW.name} has no step named {step!r}")
    body_at = workflow.index("<<'PY'\n", start) + len("<<'PY'\n")
    end = re.search(r"\n[ \t]*PY[ \t]*\n", workflow[body_at:]).start() + body_at
    return textwrap.dedent(workflow[body_at:end]) + "\n"


def _as_seen_by_the_build_job(tmp_path: Path, dists: dict[str, Path]) -> Path:
    """A directory with what the `build` job's checks read: `src/` and the built `dist/`."""
    work = tmp_path / "build-job"
    (work / "dist").mkdir(parents=True)
    for kind in ("wheel", "sdist"):
        shutil.copy2(dists[kind], work / "dist")
    (work / "src").mkdir()
    (work / "src" / "foreman_inator").symlink_to(PKG_SRC, target_is_directory=True)
    return work


def _run_check(script: str, cwd: Path, tag: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(cwd / "github_output.txt")}
    if tag is not None:
        env.update(REF_TYPE="tag", REF_NAME=tag)
    return subprocess.run(
        [sys.executable, "-"],
        input=script,
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
        timeout=60,
    )


def test_release_workflow_checks_pass_on_the_built_distributions(
    dists: dict[str, Path], tmp_path: Path
) -> None:
    """On a `v<version>` tag, the `build` job's two checks accept what `uv build` makes."""
    workflow = WORKFLOW.read_text()
    work = _as_seen_by_the_build_job(tmp_path, dists)

    proc = _run_check(_inline_check(workflow, TAG_CHECK), work, tag=f"v{__version__}")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"version={__version__}\n" in (work / "github_output.txt").read_text()

    proc = _run_check(_inline_check(workflow, CONTENTS_CHECK), work)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_release_workflow_checks_reject_a_bad_tag_and_a_missing_file(
    dists: dict[str, Path], tmp_path: Path
) -> None:
    """The same checks fail the build for a tag that is not `v<version>`, or a file the
    source tree has and the wheel does not."""
    workflow = WORKFLOW.read_text()
    work = _as_seen_by_the_build_job(tmp_path, dists)

    proc = _run_check(_inline_check(workflow, TAG_CHECK), work, tag=f"v{__version__}-wrong")
    assert proc.returncode == 1, proc.stdout
    assert "::error::" in proc.stdout and "does not match package version" in proc.stdout

    # Replace the link to the real source tree with a copy that has one prompt more.
    link = work / "src" / "foreman_inator"
    assert link.is_symlink()
    link.unlink()
    shutil.copytree(PKG_SRC / "prompts", link / "prompts")
    (link / "prompts" / "extra.md").write_text("# not in the wheel\n")
    (link / "db").symlink_to(PKG_SRC / "db", target_is_directory=True)

    proc = _run_check(_inline_check(workflow, CONTENTS_CHECK), work)
    assert proc.returncode == 1, proc.stdout
    assert "wheel is missing foreman_inator/prompts/extra.md" in proc.stdout


def test_release_workflow_is_pinned_and_documented() -> None:
    """Every action is pinned to a full commit SHA, the docs give the same pins, and the
    docs describe every job."""
    workflow = WORKFLOW.read_text()
    docs = RELEASING.read_text()
    uses = re.findall(r"^[ \t]*(?:- )?uses:[ \t]*(\S+)", workflow, re.M)
    pins = re.findall(
        r"uses:\s*([\w.-]+/[\w.-]+)@([0-9a-f]{40})\s*#\s*(v[\w.-]+)\s*$", workflow, re.M
    )
    assert uses and len(pins) == len(uses), f"not pinned to a full commit SHA: {uses}"
    for action, sha, tag in pins:
        row = f"| `{action}` | {tag} | `{sha}` |"
        assert row in docs, f"{RELEASING.name} lacks the pin row for {action} {tag} {sha}"
    jobs = re.findall(r"^  ([\w-]+):\s*$", workflow[workflow.index("\njobs:\n") :], re.M)
    assert {"build", "smoke", "github-release"} <= set(jobs)
    for job in jobs:
        assert f"| `{job}` |" in docs, f"{RELEASING.name} does not describe the `{job}` job"


def test_release_workflow_smoke_tests_every_entry_point() -> None:
    """The `smoke` job runs each console script that `pyproject.toml` declares."""
    scripts = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts
    workflow = WORKFLOW.read_text()
    smoke = workflow[workflow.index("\n  smoke:\n") : workflow.index("\n  publish-skipped:\n")]
    for name in scripts:
        assert f"--no-sync {name} --version" in smoke, f"the smoke job never runs `{name}`"


def _release_checklist(docs: str) -> list[str]:
    """The numbered steps of the "Release checklist" section of docs/releasing.md."""
    assert "\n## Release checklist\n" in docs, f"{RELEASING.name} has no release checklist"
    section = re.split(r"\n#{2,} ", docs.split("\n## Release checklist\n", 1)[1], maxsplit=1)[0]
    parts = re.split(r"^(\d+)\. ", section, flags=re.M)
    numbers, steps = parts[1::2], parts[2::2]
    assert numbers == [str(n) for n in range(1, len(numbers) + 1)], "steps are not numbered 1..N"
    assert steps, "the release checklist has no numbered steps"
    return [s.strip() for s in steps]


def test_release_checklist_reruns_the_name_check_before_the_first_publish() -> None:
    """The issue's approach: confirm the name is free on PyPI and as a GitHub App name
    before the first publish, and record the date. The name check is written down with
    its date, and step 1 of the checklist sends the maintainer back to it, because a free
    name is not reserved."""
    docs = RELEASING.read_text()
    heading = re.search(r"^## Name check \((\d{4}-\d{2}-\d{2})\)$", docs, re.M)
    assert heading, f"{RELEASING.name} has no dated '## Name check (YYYY-MM-DD)' section"
    table = re.split(r"\n#{2,} ", docs[heading.end() :], maxsplit=1)[0]
    checked = set(re.findall(r"^\| `foreman-inator` \| ([^|]+?) \|", table, re.M))
    assert {"PyPI", "GitHub App slug"} <= checked, (
        f"the name check covers only {sorted(checked)}, not PyPI and the GitHub App slug"
    )
    first = _release_checklist(docs)[0]
    assert "name check" in first, (
        "step 1 of the release checklist must re-run the name check before the first "
        "publish: a free name is not reserved"
    )


def test_release_checklist_dry_runs_on_testpypi_before_the_tag_that_publishes_to_pypi() -> None:
    """The issue: the first release goes to TestPyPI, then PyPI. A `v*` tag is what
    publishes to PyPI, so the checklist's TestPyPI step must come before its tag step, and
    it must be required for a first release, not optional."""
    steps = _release_checklist(RELEASING.read_text())
    dry_run = [i for i, s in enumerate(steps) if "TestPyPI" in s]
    tag = [i for i, s in enumerate(steps) if "git tag v" in s]
    assert dry_run and tag, "the checklist needs a TestPyPI step and a tag step"
    assert dry_run[0] < tag[0], (
        f"the TestPyPI step ({dry_run[0] + 1}) must come before the tag step ({tag[0] + 1})"
    )
    assert "first release" in steps[dry_run[0]], (
        "the TestPyPI step must say it is done for the first release, not only optionally"
    )
