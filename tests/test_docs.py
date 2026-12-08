"""The docs a stranger reads first stay true to the code (todo #32).

README.md, docs/setup.md and docs/how-it-works.md are checked the way the #32 build
checked them by hand: every relative link and anchor resolves, every ``fman`` command
they show is registered, the README's opening embeds ``docs/demo.gif``, and the
README's tier table and install block match the default model ladder in
``config.py``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import typer

from foreman_inator import config as config_mod
from foreman_inator.cli import app

REPO = Path(__file__).resolve().parents[1]
DOCS = [REPO / "README.md", REPO / "docs" / "setup.md", REPO / "docs" / "how-it-works.md"]
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
FENCE = re.compile(r"^```.*$", re.M)


def _prose(path: Path) -> str:
    """The file without fenced code blocks or inline code, where ``[]()`` is not a link."""
    text = path.read_text(encoding="utf-8")
    lines, in_fence = [], False
    for line in text.splitlines():
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            lines.append(line)
    return re.sub(r"`[^`]*`", "", "\n".join(lines))


def _slug(heading: str) -> str:
    heading = re.sub(r"[`*_]", "", heading.strip()).lower()
    return re.sub(r"[^\w\- ]", "", heading).replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    return {_slug(m.group(2)) for m in re.finditer(r"^(#{1,6})\s+(.*)$", path.read_text(), re.M)}


def _targets(text: str) -> list[str]:
    return [t for t in LINK.findall(text) if not re.match(r"[a-z]+:", t)]


def test_every_relative_link_and_anchor_resolves() -> None:
    broken: list[str] = []
    for doc in DOCS:
        for target in _targets(_prose(doc)):
            file_part, _, anchor = target.partition("#")
            linked = (doc.parent / file_part).resolve() if file_part else doc
            if not linked.exists():
                broken.append(f"{doc.name}: {target} (no such file)")
            elif anchor and anchor not in _anchors(linked):
                broken.append(f"{doc.name}: {target} (no such heading)")
    assert broken == []


def _commands(group: typer.Typer) -> dict[str, Any]:
    """Command name -> command; group name -> the group's own Typer."""
    return {c.name: c for c in group.registered_commands} | {
        g.name: getattr(g, "typer_instance", g) for g in group.registered_groups
    }


def _shown_commands(text: str) -> list[tuple[str, str | None]]:
    """Every ``fman <command> [<subcommand>]`` in the text, placeholders left out."""
    found: list[tuple[str, str | None]] = []
    for m in re.finditer(r"(?:^|[\s`'(])fman\s+([a-z][\w-]*)(?:\s+([a-z][\w-]*))?", text):
        found.append((m.group(1), m.group(2)))
    return found


def test_every_documented_command_is_registered() -> None:
    top = _commands(app)
    unknown: list[str] = []
    for doc in DOCS:
        for name, sub in _shown_commands(doc.read_text(encoding="utf-8")):
            if name not in top:
                unknown.append(f"{doc.name}: fman {name}")
            elif isinstance(top[name], typer.Typer) and sub and sub not in _commands(top[name]):
                unknown.append(f"{doc.name}: fman {name} {sub}")
    assert unknown == []


def test_readme_tier_table_matches_the_default_ladder() -> None:
    readme = DOCS[0].read_text(encoding="utf-8")
    rows = re.findall(r"^\|\s*(\d)\s*\|\s*([^|]+)\|\s*(Local|Cloud)[^|]*\|", readme, re.M)
    by_tier: dict[int, list[config_mod.ModelEndpoint]] = {}
    for endpoint in config_mod.default_models():
        by_tier.setdefault(endpoint.tier, []).append(endpoint)
    assert [int(tier) for tier, _, _ in rows] == sorted(by_tier)
    for tier, _, where in rows:
        kinds = {e.kind for e in by_tier[int(tier)]}
        assert kinds == {where.lower()}, f"tier {tier}: README says {where}, config says {kinds}"


def test_readme_installs_the_default_local_models() -> None:
    readme = DOCS[0].read_text(encoding="utf-8")
    pulled = set(re.findall(r"^ollama pull (\S+)", readme, re.M))
    local = {e.model for e in config_mod.default_models() if e.kind == "local"}
    assert local and pulled == local


def test_readme_opens_with_pitch_status_and_no_promised_support() -> None:
    readme = DOCS[0].read_text(encoding="utf-8")
    opening, _, first_section = readme.partition("\n## ")
    opening = opening.lower()
    assert "label a github issue" in opening
    assert "no promised support" in opening
    assert re.search(r"!\[[^\]]*\]\(docs/demo\.gif\)", opening)
    demo = REPO / "docs" / "demo.gif"
    assert demo.is_file() and demo.read_bytes()[:4] == b"GIF8"
    assert first_section.startswith("Install and first run")


def test_setup_guide_sends_a_stranger_to_the_install_that_works() -> None:
    setup = DOCS[1].read_text(encoding="utf-8")
    assert "uv tool install git+https://github.com/Bforsyth1234/foreman-inator" in setup
    assert "latest wave branch" not in setup
