"""Per-attempt spend and input-token budget (#58).

Unit level: ``Spend``'s hook refuses a writer call (cap ``attempt``) once the attempt's
own spend or input tokens would pass its limit, without asking anyone; escalation turns
a budget stop into one hand-over; the summary line shows per-attempt spend vs the limit.

End to end (``fakes.worker_env``: real proxy, real spend hook, fake OpenCode whose bash
steps call the attempt's proxy URL): a cloud model that keeps answering is stopped at
the dollar budget, a local one at the token limit; each ends with ``end_reason`` budget,
exactly one hand-over, and no further attempt on any tier.

Cut off: a writer stopped by the budget or the writer timeout that left a change gets
the usual checks; a passing change goes on to review (no hand-over), its PR body says
so, and a failing one's saved output starts with the "did not finish" reason. Any other
unfinished writer, or one that left no change, fails as before.

Ended at the budget: real OpenCode answers a refused call (HTTP 429) by retrying it, so
the driver ends the writer as soon as the attempt's budget stops it (``budget_stop``)
instead of waiting for the writer timeout; the attempt then goes on as above.

Wrap-up: a writer call made at 70% of the attempt's budget or past it carries the
proxy's notice after the conversation; the attempt otherwise runs as before.
"""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fakes.opencode import Script, bash, edit, fail, hang, say, sleep
from fakes.worker_env import REPO, Env
from foreman_inator.config import Config, ModelEndpoint, SpendCaps
from foreman_inator.db.store import Store
from foreman_inator.pr.summary import summary_line
from foreman_inator.proxy.budget_notice import NOTICE
from foreman_inator.proxy.server import CallContext
from foreman_inator.routing import escalation as esc
from foreman_inator.spend import FLAG_ATTEMPT_BUDGET, Spend
from foreman_inator.tracing.recorder import load_recording, recording_path

LOCAL = ModelEndpoint("qwen", 1, "local", "qwen3.6:35b-a3b", "http://127.0.0.1:11434/v1", "qwen")
CLOUD = ModelEndpoint("claude", 3, "cloud", "claude-x", "https://api.anthropic.com/v1", "claude")
SINCE = datetime(2000, 1, 1, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path):
    s = Store(tmp_path / "fman.db")
    yield s
    s.close()


def attempt(store: Store, model: str = "claude", tier: int = 3) -> int:
    """A new ticket (next issue number) with one running attempt."""
    n = store.query("SELECT COUNT(*) AS n FROM tickets")[0]["n"] + 1
    t = store.create_ticket(repo="me/toy", issue_number=n, title="t", request="r",
                            base_branch="main")  # fmt: skip
    return store.add_attempt(t.id, model=model, tier=tier, trigger="first").id


def ctx(attempt_id: int, **kw) -> CallContext:
    return CallContext(kind="attempt", attempt_id=attempt_id, **kw)


def handover_comments(env: Env, n: int) -> list[str]:
    return [c for c in env.issue_comments(n) if "key=handover-" in c]


def call(spend: Spend, store: Store, ep: ModelEndpoint, c: CallContext, cost: float,
         tokens_in: int = 0, tokens_cached: int = 0) -> bool:  # fmt: skip
    """One call as the proxy makes it: estimate, then usage on the attempt row, then the
    actual (estimate == actual cost)."""
    if not spend.hook(ep, cost, c, phase="estimate"):
        return False
    if c.review_id is None:
        store.add_attempt_usage(
            c.attempt_id, tokens_in=tokens_in, cost_usd=cost, tokens_cached=tokens_cached
        )
    spend.hook(ep, cost, c, phase="actual")
    return True


# --------------------------------------------------------------------------- Spend


def test_cloud_attempt_stops_at_its_dollar_budget_without_asking(store):
    spend = Spend(store, Config(), attempt_budget_usd=1.0)
    aid = attempt(store)
    assert [call(spend, store, CLOUD, ctx(aid), 0.3) for _ in range(4)] == [
        True, True, True, False,  # 0.9 + 0.3 > 1.0: refused before it is sent
    ]  # fmt: skip
    stop = spend.budget_stop(aid)
    assert stop is not None and stop.cap == "attempt" and not stop.needs_approval
    assert stop.flag_reason.startswith(f"{FLAG_ATTEMPT_BUDGET}: spent $0.90 of $1.00")
    # The check is before the call, so the flag names the call that would have gone over.
    assert "$1.00 (next call estimated at $0.30)" in stop.flag_reason
    assert spend.refusal_for_attempt(aid) is None  # no spend-cap pause either
    assert store.spend_total("live", since=SINCE) == pytest.approx(0.9)
    # Reaching the budget exactly is allowed (the caps' boundary).
    other = attempt(store)
    assert call(spend, store, CLOUD, ctx(other), 1.0)
    assert spend.budget_stop(other) is None


def test_budget_counts_in_flight_reservations_of_the_attempt(store):
    spend = Spend(store, Config(), attempt_budget_usd=1.0)
    aid = attempt(store)
    assert spend.hook(CLOUD, 0.6, ctx(aid, token="a"), phase="estimate")
    assert not spend.hook(CLOUD, 0.6, ctx(aid, token="b"), phase="estimate")


def test_reviews_are_outside_the_attempt_budget(store):
    spend = Spend(store, Config(), attempt_budget_usd=0.5)
    aid = attempt(store)
    rid = store.record_review(aid, reviewer_model="claude", verdict="approve").id
    assert call(spend, store, CLOUD, ctx(aid, review_id=rid), 2.0)
    assert spend.budget_stop(aid) is None


def test_local_attempt_stops_at_its_input_token_limit(store):
    spend = Spend(store, Config(), attempt_max_input_tokens_local=250_000)
    aid = attempt(store, model="qwen", tier=1)
    got = [call(spend, store, LOCAL, ctx(aid), 0.0, tokens_in=100_000) for _ in range(4)]
    assert got == [True, True, True, False]  # 300,000 >= 250,000 before the 4th call
    stop = spend.budget_stop(aid)
    assert stop is not None and stop.detail == "sent 300,000 uncached input tokens of 250,000"
    assert stop.flag_reason.startswith(FLAG_ATTEMPT_BUDGET)
    assert store.spend_total("live", since=SINCE) == 0  # local writes no ledger row


def test_cached_input_does_not_count_toward_the_input_token_limit(store):
    """A writer re-sends its whole conversation on every call. The part the provider
    reads from its prompt cache is the same text again, so only the rest is counted: 20
    calls of 180,000 tokens (3.6M sent) with 10,000 new each stay under a 250,000 limit
    that the total passed on the second call."""
    spend = Spend(store, Config(), attempt_max_input_tokens_cloud=250_000)
    aid = attempt(store)
    sent = [
        call(spend, store, CLOUD, ctx(aid), 0.0, tokens_in=180_000, tokens_cached=170_000)
        for _ in range(20)
    ]
    assert all(sent) and spend.budget_stop(aid) is None
    a = store.get_attempt(aid)
    assert (a.tokens_in, a.tokens_cached) == (3_600_000, 3_400_000)  # the row keeps both
    # The uncached part is still limited: 200,000 so far, and one cache miss passes it.
    assert call(spend, store, CLOUD, ctx(aid), 0.0, tokens_in=180_000, tokens_cached=64)
    assert not call(spend, store, CLOUD, ctx(aid), 0.0, tokens_in=180_000, tokens_cached=170_000)
    stop = spend.budget_stop(aid)
    assert stop is not None and stop.detail == "sent 379,936 uncached input tokens of 250,000"


def test_limits_are_off_by_default_and_the_day_cap_still_pauses(store):
    spend = Spend(store, Config(spend_caps=SpendCaps(daily_usd=1.0)))
    aid = attempt(store)
    assert call(spend, store, CLOUD, ctx(aid), 0.9)
    assert call(spend, store, LOCAL, ctx(aid), 0.0, tokens_in=10**9)
    assert not call(spend, store, CLOUD, ctx(aid), 0.2)
    assert spend.budget_stop(aid) is None
    r = spend.refusal_for_attempt(aid)
    assert r is not None and r.cap == "daily" and r.needs_approval


# --------------------------------------------------------------------------- store


def test_migration_007_end_reason_is_checked(store):
    aid = attempt(store)
    a = store.set_attempt_end_reason(aid, "budget", "spent $1.02 of $1.00")
    assert (a.end_reason, a.end_detail) == ("budget", "spent $1.02 of $1.00")
    with pytest.raises(sqlite3.IntegrityError), store.transaction() as conn:
        conn.execute("UPDATE attempts SET end_reason = 'bored' WHERE id = ?", (aid,))


# --------------------------------------------------------------------------- escalation


LADDER = esc.build_ladder(
    [ModelEndpoint(n, t, "local", n, "http://x", n) for n, t in [("a", 1), ("b", 2), ("c", 3)]]
)


def _failed(store: Store, model: str, tier: int, end_reason: str | None):
    aid = attempt(store, model, tier)
    store.finish_attempt(aid, "failed_checks", tests_passed=False)
    if end_reason:
        store.set_attempt_end_reason(aid, "budget", "spent $1.60 of $1.50")
    return store.get_attempt(aid)


def test_a_budget_stop_hands_over_with_no_retry_on_any_tier(store):
    stopped = _failed(store, "a", 1, "budget")
    step = esc.next_step(esc.History((stopped,)), LADDER)
    assert isinstance(step, esc.HandToUser) and not step.mark_ready
    assert step.reason.startswith("attempt_budget: spent $1.60 of $1.50 on tier 1 (a)")
    plain = _failed(store, "a", 1, None)
    assert isinstance(esc.next_step(esc.History((plain,)), LADDER), esc.Retry)


# --------------------------------------------------------------------------- summary


def test_summary_shows_per_attempt_spend_against_the_limit(store):
    a1 = _failed(store, "a", 1, "budget")
    store.add_attempt_usage(a1.id, cost_usd=1.6)
    t = store.get_ticket(a1.ticket_id)
    line = summary_line(t, [store.get_attempt(a1.id)], [], [], attempt_budget_usd=1.5)
    assert "max $1.60 per attempt of $1.50 limit, 1 stopped at the attempt budget" in line
    assert "per attempt" not in summary_line(t, [a1], [], [])


# --------------------------------------------------------------------------- end to end


def big_call() -> dict:
    """A bash step that sends one ~100,000-input-token chat call through the attempt's
    proxy URL (300,000 prompt chars; ``max_tokens`` 37 keeps the estimate near actual)."""
    code = (
        "import json,os,urllib.request as u;"
        "c=json.load(open(os.environ['OPENCODE_CONFIG']))['providers']['fman'];"
        "m=list(c['models'])[0];"
        "r=u.Request(c['settings']['baseURL']+'/chat/completions',"
        "data=json.dumps({'model':m,'max_tokens':37,"
        "'messages':[{'role':'user','content':'x'*300000}]}).encode(),"
        "headers={'Content-Type':'application/json'});"
        "print(u.urlopen(r).status)"
    )
    return bash(f'"{sys.executable}" -c "{code}"')


def keeps_answering(calls: int = 12) -> Script:
    """A writer that would keep calling the model, then fails its checks."""
    failing = edit("feature.py", "def feature():\n    return 0\n")
    return Script([*(big_call() for _ in range(calls)), failing, say("Tried.")])


def budget_env(tmp: Path, *, parallel: int = 1, **limits) -> Env:
    e = Env(tmp, parallel=parallel)
    e.worker.shutdown(timeout=5)
    e.spend = Spend(e.store, e.config, **limits)
    e.proxy.spend_hook = e.spend.hook
    e.worker = e.new_worker()
    for _ in range(40):  # the fake model reports what a long conversation would
        e.models.queue_reply("working", tokens=(100_000, 50))
    return e


def test_cloud_writer_that_keeps_answering_stops_at_the_attempt_budget(tmp_path: Path):
    e = budget_env(tmp_path, attempt_budget_usd=1.0)
    try:
        n = e.label("Big", "Rework it.", "tier:3")  # tier 3: GLM, $1.40/M in, $4.40/M out
        e.once(keeps_answering())
        (a,) = e.attempts(n)
        assert (a.model, a.outcome, a.end_reason) == ("glm", "failed_checks", "budget")
        # Each call costs ~$0.1402 and is estimated at ~$0.1403: seven fit in $1.00.
        assert a.tokens_in == 700_000
        spent = e.store.spend_total("live", since=SINCE)
        assert spent == pytest.approx(a.cost_usd) and 0.98 <= spent <= 1.0
        for _ in range(3):
            e.once(keeps_answering())
        assert len(e.attempts(n)) == 1  # no retry on this or any other tier
        t = e.ticket(n)
        assert t.flag_reason.startswith("attempt_budget: spent $0.98 of $1.00 (next call estimated")
        assert "on tier 3 (glm); stopped at the per-attempt budget" in t.flag_reason
        assert len(handover_comments(e, n)) == 1
        assert e.store.spend_total("live", since=SINCE) == pytest.approx(spent)
    finally:
        e.close()


def test_local_writer_stops_at_the_input_token_limit(tmp_path: Path):
    e = budget_env(tmp_path, attempt_max_input_tokens_local=250_000)
    try:
        n = e.label()  # tier 1: a local model
        e.once(keeps_answering())
        (a,) = e.attempts(n)
        assert (a.tier, a.outcome, a.end_reason) == (1, "failed_checks", "budget")
        assert (
            a.tokens_in == 300_000
            and a.end_detail == "sent 300,000 uncached input tokens of 250,000"
        )
        e.once(keeps_answering())
        e.once(keeps_answering())
        assert len(e.attempts(n)) == 1
        assert e.ticket(n).flag_reason.startswith(
            "attempt_budget: sent 300,000 uncached input tokens"
        )
        assert len(handover_comments(e, n)) == 1
    finally:
        e.close()


# --------------------------------------------------------------------------- cut off


CUT_OFF_LINE = "before it reported being done, so the change may be incomplete."


def did_the_work() -> list[dict]:
    """A change that passes the checks (``fakes.worker_env``'s verify reads status.txt)."""
    return [edit("status.txt", "pass\n"), edit("feature.py", "def feature():\n    return 1\n")]


def verify_log(e: Env, a) -> str:
    return Path(a.verify_output_path).read_text(encoding="utf-8")


def pr_body(e: Env, n: int) -> str:
    return e.gh._pr(REPO, e.ticket(n).pr_number).body


def timeout_env(tmp: Path) -> Env:
    e = Env(tmp)
    e.worker.attempt_timeout = 2.0
    return e


def test_a_timed_out_writer_whose_change_passes_goes_on_to_review(tmp_path: Path):
    e = timeout_env(tmp_path)
    try:
        n = e.label()
        e.once(Script([*did_the_work(), hang()]))
        (a,) = e.attempts(n)
        assert a.tests_passed and a.outcome != "failed_checks" and a.verify_output_path is None
        assert (a.end_reason, a.end_detail) == ("timeout", "timed out after 2s")
        t = e.ticket(n)
        assert t.flag_reason is None and t.pr_number is not None and e.review_calls == 1
        body = pr_body(e, n)
        assert f"stopped by the writer timeout (timed out after 2s) {CUT_OFF_LINE}" in body
    finally:
        e.close()


def test_a_timed_out_writer_whose_change_fails_saves_the_reason_then_the_tests(tmp_path: Path):
    e = timeout_env(tmp_path)
    try:
        n = e.label()
        e.once(Script([edit("feature.py", "def feature():\n    return 0\n"), hang()]))
        (a,) = e.attempts(n)
        assert (a.outcome, a.tests_passed, a.end_reason) == ("failed_checks", False, "timeout")
        log = verify_log(e, a)
        assert log.startswith("The coding agent did not finish: timed out after 2s\n\n")
        assert "fail" in log.split("\n\n", 1)[1]  # verify ran: `cat status.txt` printed it
        assert e.ticket(n).flag_reason is None  # a plain check failure: escalation retries
    finally:
        e.close()


def test_a_timed_out_writer_with_no_change_fails_as_before(tmp_path: Path):
    e = timeout_env(tmp_path)
    try:
        n = e.label()
        e.once(Script([hang()]))
        (a,) = e.attempts(n)
        assert (a.outcome, a.end_reason, a.diff_files) == ("failed_checks", None, 0)
        assert verify_log(e, a) == "The coding agent did not finish: timed out after 2s\n"
    finally:
        e.close()


def test_a_budget_stopped_writer_whose_change_passes_is_not_handed_over(tmp_path: Path):
    e = budget_env(tmp_path, attempt_max_input_tokens_local=250_000)
    try:
        n = e.label()  # tier 1: a local model
        # The work first: the driver now ends the writer as soon as a call is refused.
        refused = Script([*did_the_work(), *(big_call() for _ in range(4)), fail("refused")])
        e.once(refused)
        (a,) = e.attempts(n)
        assert a.tests_passed and a.outcome != "failed_checks"
        assert (a.end_reason, a.end_detail) == (
            "budget",
            "sent 300,000 uncached input tokens of 250,000",
        )
        t = e.ticket(n)
        assert t.flag_reason is None and handover_comments(e, n) == []
        assert t.pr_number is not None and e.review_calls == 1
        body = pr_body(e, n)
        assert (
            "stopped by the per-attempt budget (sent 300,000 uncached input tokens of 250,000) "
            + CUT_OFF_LINE
        ) in body
    finally:
        e.close()


def test_a_model_error_with_an_earlier_attempts_change_fails_as_before(tmp_path: Path):
    """Not a timeout or budget stop: the change in the worktree (left by attempt 1, and
    one that would pass the checks) is not checked; the attempt fails as before."""
    e = Env(tmp_path)
    try:
        n = e.label()
        e.once(Script([*did_the_work(), fail("upstream model error")]))
        e.once(Script([fail("upstream model error")]))  # a2 starts from a1's work
        a1, a2 = e.attempts(n)
        for a in (a1, a2):
            assert a.diff_files == 2 and a.end_reason is None
            assert (a.outcome, a.tests_passed) == ("failed_checks", False)
            assert (
                verify_log(e, a)
                == "The coding agent did not finish: provider.error: upstream model error\n"
            )
        assert e.ticket(n).pr_number is None and e.review_calls == 0
    finally:
        e.close()


# --------------------------------------------------------------------------- ended at the budget

#: Far longer than any of these tests takes; under pytest-timeout (60 s), so a writer
#: that is not ended at its budget fails on the elapsed-time assertion.
LONG_TIMEOUT = 45.0
PROMPT = 20.0  # generous: these attempts take a few seconds


class TimedDriver:
    """Wraps the env's OpenCode driver: keeps each run's result by attempt id."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.results: dict[int, object] = {}

    def run(self, **kw):
        result = self.inner.run(**kw)
        self.results[kw["attempt_id"]] = result
        return result


def ended_env(tmp: Path, **kw) -> tuple[Env, TimedDriver]:
    e = budget_env(tmp, attempt_max_input_tokens_local=250_000, **kw)
    e.worker.attempt_timeout = LONG_TIMEOUT
    timed = TimedDriver(e.driver.inner)
    e.driver.inner = timed
    return e, timed


def over_budget_then_hangs() -> list[dict]:
    """Three ~100,000-token calls, then one refused (300,000 >= 250,000), then the writer
    waits, as OpenCode does between retries of a refused call."""
    return [*(big_call() for _ in range(4)), hang()]


def keeps_retrying(times: int = 30) -> list[dict]:
    """Three calls, then the refused call again and again, a second apart."""
    retries = [step for _ in range(times) for step in (big_call(), sleep(1.0))]
    return [*(big_call() for _ in range(3)), *retries]


def stopped_reason(e: Env, n: int, a) -> str:
    rec = load_recording(recording_path(e.tmp / "recordings", e.ticket(n).id, a.id))
    return rec.result["stopped_reason"]


def aborts(e: Env) -> list[str]:
    return [c["path"] for c in e.oc.calls() if c["path"].endswith("/interrupt")]


DETAIL = "sent 300,000 uncached input tokens of 250,000"


def test_a_writer_ended_at_its_budget_with_a_passing_change_goes_on_to_review(tmp_path):
    e, timed = ended_env(tmp_path)
    try:
        n = e.label()  # tier 1: a local model
        t0 = time.monotonic()
        e.once(Script([*did_the_work(), *over_budget_then_hangs()]))
        assert time.monotonic() - t0 < PROMPT  # not the 45 s writer timeout
        (a,) = e.attempts(n)
        assert timed.results[a.id].status == "budget_stopped"
        assert len(aborts(e)) == 1
        assert a.outcome != "superseded" and a.tests_passed and a.outcome != "failed_checks"
        assert (a.end_reason, a.end_detail) == ("budget", DETAIL)
        t = e.ticket(n)
        assert t.flag_reason is None and handover_comments(e, n) == []
        assert t.pr_number is not None and e.review_calls == 1
        assert f"stopped by the per-attempt budget ({DETAIL}) {CUT_OFF_LINE}" in pr_body(e, n)
        assert stopped_reason(e, n, a) == "budget"
    finally:
        e.close()


def test_a_writer_that_keeps_retrying_the_refused_call_with_no_change_is_handed_over(tmp_path):
    e, timed = ended_env(tmp_path)
    try:
        n = e.label()
        t0 = time.monotonic()
        e.once(Script(keeps_retrying()))
        assert time.monotonic() - t0 < PROMPT  # the retries would run 30 s, the timeout 45
        (a,) = e.attempts(n)
        assert timed.results[a.id].status == "budget_stopped"
        assert (a.outcome, a.tests_passed, a.diff_files) == ("failed_checks", False, 0)
        assert (a.end_reason, a.end_detail) == ("budget", DETAIL)
        assert verify_log(e, a) == (
            f"The coding agent did not finish: stopped at the per-attempt budget ({DETAIL})\n"
        )
        assert stopped_reason(e, n, a) == "budget"
        e.once()
        assert len(e.attempts(n)) == 1  # counted, and not retried on any tier
        assert e.ticket(n).flag_reason.startswith(f"{FLAG_ATTEMPT_BUDGET}: {DETAIL}")
        assert len(handover_comments(e, n)) == 1
    finally:
        e.close()


def test_a_writer_whose_failing_change_was_ended_at_its_budget_names_the_budget(tmp_path):
    e, _ = ended_env(tmp_path)
    try:
        n = e.label()
        broken = edit("feature.py", "def feature():\n    return 0\n")
        t0 = time.monotonic()
        e.once(Script([broken, *over_budget_then_hangs()]))
        assert time.monotonic() - t0 < PROMPT
        (a,) = e.attempts(n)
        assert (a.outcome, a.end_reason, a.end_detail) == ("failed_checks", "budget", DETAIL)
        log = verify_log(e, a)
        assert log.startswith(
            f"The coding agent did not finish: stopped at the per-attempt budget ({DETAIL})\n\n"
        )
        assert "timed out" not in log
        e.once()
        assert e.ticket(n).flag_reason.startswith(f"{FLAG_ATTEMPT_BUDGET}: {DETAIL}")
    finally:
        e.close()


def test_a_first_call_refused_at_the_budget_is_not_relaunched(tmp_path):
    """No tokens reached the attempt row, but a budget stop is never "could not start"."""
    e = budget_env(tmp_path, attempt_budget_usd=0.05)
    e.worker.attempt_timeout = LONG_TIMEOUT
    try:
        n = e.label("Big", "Rework it.", "tier:3")  # GLM: one call is ~$0.14
        t0 = time.monotonic()
        e.once(Script([big_call(), hang()]))
        assert time.monotonic() - t0 < PROMPT
        assert len(e.oc.launches()) == 1
        (a,) = e.attempts(n)
        assert (a.outcome, a.end_reason, a.tokens_in) == ("failed_checks", "budget", 0)
        e.once()
        assert len(e.attempts(n)) == 1 and len(e.oc.launches()) == 1
        assert e.ticket(n).flag_reason.startswith(f"{FLAG_ATTEMPT_BUDGET}: spent $0.00 of $0.05")
    finally:
        e.close()


def test_ending_one_attempt_at_its_budget_leaves_a_concurrent_one_alone(tmp_path):
    """Two attempts at once: A (local, capped) is ended at its budget; B (cloud, no cap)
    goes on to finish after A has ended, its session never aborted."""
    e, timed = ended_env(tmp_path, parallel=2)
    try:
        e.store.set_verify_command(REPO, "ls mod_*.py")
        e.oc.set_script(
            Script(
                [
                    bash('n=$(basename "$PWD" | cut -d- -f2); echo "x = $n" > "mod_$n.py"'),
                    *(big_call() for _ in range(4)),
                    sleep(6.0),
                    say("Done."),
                ]
            )
        )
        e.driver.barrier = threading.Barrier(2)  # both attempts must be running together
        a = e.label("First", "Touch `a.py`.")  # tier 1: local, 250,000-token cap
        b = e.label("Second", "Touch `b.py`.", "tier:3")  # GLM: no cap set
        e.worker.poll_and_handle()
        e.worker.dispatch(inline=False)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            with e.worker._lock:
                if not e.worker._running:
                    break
            time.sleep(0.05)
        assert e.driver.max_in_flight == 2
        (aa,), (ab,) = e.attempts(a), e.attempts(b)
        ra, rb = timed.results[aa.id], timed.results[ab.id]
        assert ra.status == "budget_stopped" and aa.end_reason == "budget"
        assert rb.status == "finished" and ab.end_reason is None and ab.tests_passed
        assert rb.seconds > ra.seconds and rb.seconds >= 6.0
        assert aborts(e) == [f"/api/session/{ra.session_id}/interrupt"]
    finally:
        e.close()


def test_a_writer_under_its_budget_runs_as_before(tmp_path):
    e, timed = ended_env(tmp_path)
    try:
        n = e.label()
        e.once(Script([big_call(), big_call(), *did_the_work(), say("Done.")]))
        (a,) = e.attempts(n)
        assert timed.results[a.id].status == "finished" and aborts(e) == []
        assert a.tests_passed and a.end_reason is None and a.end_detail is None
        assert e.ticket(n).pr_number is not None and e.review_calls == 1
        assert stopped_reason(e, n, a) == "end_turn"
    finally:
        e.close()


# --------------------------------------------------------------------------- status


def test_status_shows_the_dollar_budget_only_for_metered_models(store):
    from foreman_inator.worker_status import _attempt_text

    metered, plan = attempt(store, model="claude"), attempt(store, model="glm")
    for aid in (metered, plan):
        store.add_attempt_usage(aid, tokens_in=10, cost_usd=0.63)
    text = lambda aid: _attempt_text(  # noqa: E731
        [store.get_attempt(aid)], 1.5, frozenset({"glm"})
    )
    assert "$0.63 of $1.50" in text(metered)
    # A flat-fee plan model skips the USD budget: its list-price cost stands alone.
    assert "$0.63)" in text(plan) and "of $1.50" not in text(plan)


# --------------------------------------------------------------------------- wrap-up


def test_a_writer_past_70_percent_of_its_budget_is_told_to_wrap_up(tmp_path):
    """Four ~100,000-token calls under a 400,000 limit: the fourth is made at 75% and
    carries the notice; nothing else changes (the attempt finishes, passes, is reviewed)."""
    e = budget_env(tmp_path, attempt_max_input_tokens_local=400_000)
    timed = e.driver.inner = TimedDriver(e.driver.inner)
    try:
        n = e.label()
        e.once(Script([*(big_call() for _ in range(4)), *did_the_work(), say("Done.")]))
        (a,) = e.attempts(n)
        assert timed.results[a.id].status == "finished" and aborts(e) == []
        assert a.tests_passed and a.end_reason is None and a.tokens_in == 400_000
        assert e.ticket(n).pr_number is not None and e.review_calls == 1
        writer = [r.json["messages"] for r in e.models.requests
                  if r.json["messages"][0]["content"] == "x" * 300_000]  # fmt: skip
        assert [len(m) for m in writer] == [1, 1, 1, 2]
        assert writer[3][1] == {"role": "user", "content": NOTICE.format(
            usage="300,000 of 400,000 uncached input tokens, 75%")}  # fmt: skip
        others = [r for r in e.models.requests if r.json["messages"] not in writer]
        assert others and all("foreman-inator worker" not in str(r.json) for r in others)
    finally:
        e.close()
