"""The worker hands the driver the attempt's own Rules and Steps (``WriterPrompt.rules``)
for the instructions file that outlasts a context compaction, whatever writer template
built the prompt (the champion's or a challenger's)."""

from __future__ import annotations

from pathlib import Path

from fakes.worker_env import REPO, USER, Env, passing
from foreman_inator.tickets.prompt import trusted_parts


def test_the_worker_passes_the_prompts_own_rules_to_the_driver(tmp_path: Path):
    env = Env(tmp_path)
    try:
        n = env.gh.create_issue(REPO, "Add feature", "Add feature().", author=USER)
        env.gh.apply_label(REPO, n, "agent", by=USER)
        env.once(passing())
        (prompt,) = env.driver.prompts[:1]
        (rules,) = env.driver.rules[:1]
        assert rules is not None and rules == trusted_parts(prompt)
        assert "Add feature()." not in rules
    finally:
        env.close()
