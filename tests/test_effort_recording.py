"""#206: a recording says which ``reasoning_effort`` its model was configured with.

The header of an attempt's recording (and of a chat session's) and the attempt span carry
the model's ``reasoning_effort`` as it was set when the attempt started, read off the
endpoint the attempt runs with: ``high`` for a model that sets it, null (header) or
nothing (span) for a model that does not, never a guess. What the model actually took is
on the call spans: a call the proxy dropped the field for says so in
``llm.dropped_params`` (``tests/test_proxy.py``). Per-call output tokens stay on their
``llm`` rows.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from fakes.worker_env import Env, passing
from foreman_inator import tracing
from foreman_inator.config import local_tier2_models
from foreman_inator.tracing.recorder import load_recording, recording_path


@pytest.mark.parametrize("effort", ["high", None])
def test_the_attempt_recording_and_span_carry_the_models_reasoning_effort(
    tmp_path: Path, effort
) -> None:
    inkling, *rest = local_tier2_models()
    e = Env(tmp_path, models=(replace(inkling, reasoning_effort=effort), *rest))
    try:
        with tracing.capture_spans() as exporter:
            n = e.label()  # tier 1: the model the effort is on
            e.once(passing())
        (a,) = e.attempts(n)
        rec = load_recording(recording_path(e.tmp / "recordings", e.ticket(n).id, a.id))
    finally:
        e.close()

    assert rec.header["model"] == inkling.name
    assert rec.header["reasoning_effort"] == effort  # the configured value, null when unset
    (attempt,) = [s for s in exporter.get_finished_spans() if s.name == "attempt"]
    assert attempt.attributes["attempt.model"] == inkling.name
    if effort is None:
        assert "attempt.reasoning_effort" not in attempt.attributes
    else:
        assert attempt.attributes["attempt.reasoning_effort"] == effort
    # each call's own output tokens are still on its llm row
    calls = rec.llm_rows()
    assert calls, "the writer's proxy call was recorded"
    assert [row["usage"]["output_tokens"] for row in calls] == [7] * len(calls)
