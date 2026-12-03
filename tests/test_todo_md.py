"""todo #22 (GH #11): the plan says, in each place a reader looks, what is left of the
bot-inator item. The item itself lives in another repo, so this repo's record of it is
the only part a test can reach."""

from __future__ import annotations

import re
from pathlib import Path

TODO = Path(__file__).resolve().parents[1] / "todo.md"
BOT_ITEM = re.compile(r"item #(\d+)")


def _lines(text: str, prefix: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith(prefix)]


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    return text[start : text.index("\n## ", start + 1)]


def _open_item(text: str) -> tuple[str, str]:
    """The #22 header and write-up while the item is open (an archived stub is done)."""
    (header,) = _lines(text, "#22 — ")
    assert "[x]" not in header, "todo #22 is archived: drop this module with it"
    start = text.index(header)
    return header, text[start : text.index("\n### ", start)]


def test_the_open_item_is_live_and_names_its_github_mirror():
    header, _ = _open_item(TODO.read_text())
    assert "[~] live" in header
    assert "· GH #11" in header


def test_the_users_step_is_in_the_item_and_in_the_live_checks_list():
    text = TODO.read_text()
    header, item = _open_item(text)
    (live,) = _lines(item, "Live (user):")
    (listed,) = _lines(_section(text, "## Live checks"), "- #22 ")
    assert "GH #11" in listed
    # One bot-inator item, the same number in the header, the step and the list.
    numbers = {BOT_ITEM.search(part)[1] for part in (header, live, listed)}
    assert len(numbers) == 1


def test_the_wave_table_no_longer_calls_it_unstarted():
    (row,) = _lines(TODO.read_text(), "| 7 |")
    status = row.split("|")[-2]
    assert "[ ]" not in status and "[~] live" in status
