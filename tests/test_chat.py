"""Chat skeleton (todo #71 / #75 design pass): the settled pure helpers in ``chat/helpers.py``."""

from __future__ import annotations

import json

import pytest

from foreman_inator import chat
from foreman_inator.chat import helpers
from foreman_inator.config import ModelEndpoint
from foreman_inator.runner.worktree import check_branch


def ep(name: str, tier: int, kind: str = "local") -> ModelEndpoint:
    return ModelEndpoint(name, tier, kind, name, "http://127.0.0.1:11434/v1", "fam")  # type: ignore[arg-type]


MODELS = (
    ep("small", 1),
    ep("glm", 2, "cloud"),
    ep("qwen-local", 2),  # second in tier 2's try order
    ep("opus", 3, "cloud"),
    ep("fable", 3, "cloud"),
)


# --------------------------------------------------------------------------- commands


def test_plain_text_goes_to_the_model_unchanged():
    assert chat.parse_command("  fix the bug\n") == "  fix the bug\n"


@pytest.mark.parametrize(
    ("line", "name", "arg"),
    [
        ("/tier up", "tier", "up"),
        ("/up", "tier", "up"),
        ("/down", "tier", "down"),
        ("/TIER 3", "tier", "3"),
        ("/pr  Add a flag ", "pr", "Add a flag"),
        ("/abort", "abort", ""),
        ("/approve", "approve", ""),
        ("/issue", "issue", ""),
        ("/issue create", "issue", "create"),
        ("/issue  the login page hangs ", "issue", "the login page hangs"),
    ],
)
def test_commands(line, name, arg):
    assert chat.parse_command(line) == chat.Command(name, arg)


def test_double_slash_sends_text():
    assert chat.parse_command("//tier is a word") == "/tier is a word"


def test_unknown_command_is_refused_not_sent():
    with pytest.raises(chat.ChatError, match="unknown command /tierr"):
        chat.parse_command("/tierr up")


# --------------------------------------------------------------------------- branch


def test_chat_branch_is_an_fman_branch():
    assert chat.chat_branch(7) == "fman/chat/7"
    assert check_branch(chat.chat_branch(7)) == "fman/chat/7"


@pytest.mark.parametrize("bad", [0, -1, True, "7", 1.0])
def test_chat_branch_rejects_bad_ids(bad):
    with pytest.raises(ValueError):
        chat.chat_branch(bad)


# --------------------------------------------------------------------------- ladder


def test_ladder_takes_first_model_per_tier():
    ladder = chat.tier_ladder(MODELS)
    assert [(r.tier, r.endpoint.name) for r in ladder] == [(1, "small"), (2, "glm"), (3, "opus")]


def test_local_only_ladder_has_no_cloud_model():
    ladder = chat.tier_ladder(MODELS, local_only=True)
    assert [(r.tier, r.endpoint.name) for r in ladder] == [(1, "small"), (2, "qwen-local")]
    assert all(r.endpoint.kind == "local" for r in ladder)
    with pytest.raises(chat.ChatError, match="top tier"):
        chat.move_tier(ladder, 2, "up")


def test_ladder_skips_empty_tiers():
    ladder = chat.tier_ladder((ep("a", 1), ep("c", 3, "cloud")))
    assert chat.move_tier(ladder, 1, "up").tier == 3
    assert chat.move_tier(ladder, 3, "down").tier == 1
    with pytest.raises(chat.ChatError, match="tier 2 has no model"):
        chat.move_tier(ladder, 1, "2")


def test_move_tier_bounds_and_bad_args():
    ladder = chat.tier_ladder(MODELS)
    assert chat.move_tier(ladder, 1, "").tier == 2
    assert chat.move_tier(ladder, 1, "3").endpoint.name == "opus"
    with pytest.raises(chat.ChatError, match="lowest"):
        chat.move_tier(ladder, 1, "down")
    with pytest.raises(chat.ChatError, match="top"):
        chat.move_tier(ladder, 3, "up")
    with pytest.raises(chat.ChatError, match="up, down"):
        chat.move_tier(ladder, 1, "sideways")


def test_start_rung():
    ladder = chat.tier_ladder(MODELS)
    assert chat.start_rung(ladder).tier == 1
    assert chat.start_rung(ladder, 3).endpoint.name == "opus"
    assert chat.start_rung(ladder, default_tier=2).tier == 2
    with pytest.raises(chat.ChatError, match="no model is available"):
        chat.start_rung(chat.tier_ladder((ep("x", 3, "cloud"),), local_only=True))


# --------------------------------------------------------------------------- /issue (GH #192)

TITLE = "Login page hangs on empty password"
BODY = "## What happens\n\nThe page spins forever.\n\n```python\nwait()\n```\n\nDone."


def fenced(info: str, content: str) -> str:
    """A four-backtick block, so that its content may hold three-backtick fences."""
    return f"````{info}\n{content}\n````"


@pytest.mark.parametrize(
    ("arg", "action"),
    [
        ("", "show"),
        ("   ", "show"),
        ("create", "create"),
        (" CREATE ", "create"),
        ("Discard", "discard"),
        ("create a login page", None),  # a request to draft, never a create
        ("created", None),
        ("discard it", None),
        ("a login page", None),
    ],
)
def test_issue_action(arg, action):
    assert chat.issue_action(arg) == action


def test_issue_prompt_asks_for_the_one_parseable_form():
    prompt = chat.issue_prompt("the login page hangs")
    assert "the user's request: the login page hangs" in prompt
    assert "````issue" in prompt and "title: <one line>" in prompt
    assert "Do not use GitHub" in prompt and "without any" in prompt
    assert chat.parse_issue_draft(prompt) == chat.IssueDraft(
        "<one line>",
        "<the body, in Markdown: what is wrong or wanted, where, and how to check it>",
    )


def test_issue_draft_is_parsed_from_the_tagged_block():
    """The block tagged ``issue`` is the draft; an untagged one is not, even a valid one."""
    reply = "Here it is.\n\n" + fenced("", "title: Wrong\nnot the draft") + "\n\n"
    reply += fenced("issue", f"title: {TITLE}\n\n{BODY}")
    assert chat.parse_issue_draft(reply) == chat.IssueDraft(TITLE, BODY)  # inner ``` kept
    tagged_only = fenced("", "title: Wrong\nnot the draft") + "\n\n" + fenced("issue", "no title")
    assert chat.parse_issue_draft(tagged_only) is None
    assert chat.parse_issue_draft(fenced("ISSUE md", f"title: {TITLE}\n\n{BODY}")) == (
        chat.IssueDraft(TITLE, BODY)
    )


def test_issue_draft_without_a_tag_takes_the_last_valid_block():
    reply = (
        fenced("", "title: One\nbody one")
        + "\n\n"
        + fenced("", "no title here")
        + "\n\n"
        + fenced("md", f"title: {TITLE}\n\n{BODY}")
    )
    assert chat.parse_issue_draft(reply) == chat.IssueDraft(TITLE, BODY)
    assert chat.parse_issue_draft(fenced("", "no title here")) is None
    assert chat.parse_issue_draft("I cannot draft that.") is None


def test_issue_draft_fence_variants():
    assert chat.parse_issue_draft("~~~issue\ntitle: Tilde\nBody.\n~~~") == chat.IssueDraft(
        "Tilde", "Body."
    )
    unclosed = f"````issue\ntitle: {TITLE}\n\n{BODY}"  # a reply cut short keeps its draft
    assert chat.parse_issue_draft(unclosed) == chat.IssueDraft(TITLE, BODY)
    crlf = "````issue\r\ntitle: Lines end in CR LF\r\n\r\nBody.\r\n````"
    assert chat.parse_issue_draft(crlf) == chat.IssueDraft("Lines end in CR LF", "Body.")


@pytest.mark.parametrize(
    "content",
    [
        "",
        "no title here",
        "title:",
        "title:   \nbody",
        f"title: {TITLE}",  # no body
        "title: Only a title\n\n   ",
        f"Intro\ntitle: {TITLE}\n\n{BODY}",  # the title line comes first
    ],
)
def test_issue_draft_needs_a_title_line_and_a_body(content):
    assert chat.parse_issue_draft(fenced("issue", content)) is None


def test_issue_draft_title_is_one_clean_line_within_githubs_limits():
    draft = chat.parse_issue_draft(fenced("issue", f"title:  A\x00b\tc \n\n{BODY}"))
    assert (draft.title, draft.body) == ("A b c", BODY)
    x = chat.parse_issue_draft(fenced("issue", f"title: {'x' * 300}\n\n{BODY}"))
    assert len(x.title) == chat.ISSUE_TITLE_LIMIT == 256
    emoji = chat.parse_issue_draft(fenced("issue", f"title: {'😀' * 200}\n\n{BODY}"))
    assert emoji.title == "😀" * 128 and helpers._units(emoji.title) == 256
    long_body = chat.parse_issue_draft(fenced("issue", f"title: {TITLE}\n\n{'😀' * 40_000}"))
    assert len(long_body.body) == 32_768 and helpers._units(long_body.body) == 65_536
    assert chat.ISSUE_BODY_LIMIT == 65_536


# --------------------------------------------------------------------------- events


def test_sse_frame_is_one_data_line_even_for_hostile_text():
    hostile = "ok\n\nevent: end\ndata: {}\r\nid: 99\n</script><script>alert(1)</script>"
    frame = chat.ChatEvent(5, "text", {"text": hostile}).to_sse()
    assert frame.endswith("\n\n")
    lines = frame[:-2].split("\n")
    assert lines[0] == "id: 5"
    assert lines[1] == "event: text"
    assert len(lines) == 3 and lines[2].startswith("data: ")
    assert "\r" not in frame
    assert json.loads(lines[2].removeprefix("data: ")) == {"text": hostile}


def test_event_type_and_seq_checked():
    with pytest.raises(ValueError):
        chat.ChatEvent(1, "script")
    with pytest.raises(ValueError):
        chat.ChatEvent(0, "text")


def test_text_delta():
    assert chat.text_delta("", "Hel") == ("append", "Hel")
    assert chat.text_delta("Hel", "Hello") == ("append", "lo")
    assert chat.text_delta("Hello", "Bye") == ("replace", "Bye")


def test_event_buffer_replays_after_seq_and_drops_old():
    buf = chat.EventBuffer(limit=3)
    for i in range(5):
        buf.add("status", {"i": i})
    assert buf.last_seq == 5
    assert [e.seq for e in buf.after(0)] == [3, 4, 5]
    assert [e.data["i"] for e in buf.after(4)] == [4]
    assert buf.after(5) == []
