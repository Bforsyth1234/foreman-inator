"""One check run at a time (``runner.check_slot``), through ``verify.run``."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from foreman_inator.runner import check_slot, verify
from foreman_inator.runner.check_slot import CheckSlot

# Each run records when it started and ended its command, then sleeps in between.
SPAN = (
    "import sys, time\n"
    "out = sys.argv[1]\n"
    "open(out, 'a').write(f'start {time.time()}\\n')\n"
    "time.sleep(float(sys.argv[2]))\n"
    "open(out, 'a').write(f'end {time.time()}\\n')\n"
)


def _cmd(tmp: Path, name: str, seconds: float) -> verify.VerifyCommand:
    script = tmp / "span.py"
    script.write_text(SPAN)
    argv = [sys.executable, str(script), str(tmp / f"{name}.times"), str(seconds)]
    return verify.VerifyCommand.from_override(" ".join(argv))


def _span(tmp: Path, name: str) -> tuple[float, float]:
    rows = dict(line.split() for line in (tmp / f"{name}.times").read_text().splitlines())
    return float(rows["start"]), float(rows["end"])


def _run_both(tmp: Path) -> list[verify.VerifyResult]:
    results: list[verify.VerifyResult] = []

    def one(name: str) -> None:
        results.append(verify.run(_cmd(tmp, name, 0.8), tmp, timeout=30,
                                  output_path=tmp / f"{name}.log"))  # fmt: skip

    threads = [threading.Thread(target=one, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_two_check_runs_take_turns(tmp_path):
    check_slot.set_gate(CheckSlot(tmp_path / "run" / "check-slot.lock"))
    results = _run_both(tmp_path)
    assert all(r.passed for r in results), [r.output_tail() for r in results]
    (a0, a1), (b0, b1) = _span(tmp_path, "a"), _span(tmp_path, "b")
    assert a1 <= b0 or b1 <= a0  # no overlap


def test_without_a_gate_runs_overlap(tmp_path):
    """The control for the test above: unthrottled (tests, one-off commands)."""
    assert check_slot.gate() is None
    _run_both(tmp_path)
    (a0, a1), (b0, b1) = _span(tmp_path, "a"), _span(tmp_path, "b")
    assert a0 < b1 and b0 < a1


def test_waiting_does_not_count_against_the_timeout(tmp_path):
    gate = CheckSlot(tmp_path / "check-slot.lock")
    check_slot.set_gate(gate)
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with CheckSlot(gate.lock_path).hold():  # another process's run, in effect
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    threading.Timer(1.5, release.set).start()
    r = verify.run(_cmd(tmp_path, "c", 0.1), tmp_path, timeout=1.0,
                   output_path=tmp_path / "c.log")  # fmt: skip
    t.join()
    assert r.passed and not r.timed_out
    assert "waited" in r.output_path.read_text()


def test_cancel_while_waiting_fails_without_running(tmp_path):
    gate = CheckSlot(tmp_path / "check-slot.lock")
    check_slot.set_gate(gate)
    cancel = threading.Event()
    with CheckSlot(gate.lock_path).hold():
        threading.Timer(0.5, cancel.set).start()
        r = verify.run(_cmd(tmp_path, "d", 0.1), tmp_path, timeout=30, cancel=cancel,
                       output_path=tmp_path / "d.log")  # fmt: skip
    assert not r.passed and not (tmp_path / "d.times").exists()
    assert "check slot" in r.output_path.read_text()


def test_a_thread_may_take_its_own_gate_again(tmp_path):
    gate = CheckSlot(tmp_path / "check-slot.lock")
    with gate.hold() as w1, gate.hold() as w2:
        assert w1 >= 0 and w2 == 0.0


@pytest.mark.timeout(30)
def test_another_process_holding_the_gate_blocks(tmp_path):
    lock = tmp_path / "check-slot.lock"
    code = (
        "import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        "time.sleep(1.0)\n"
    )
    p = subprocess.Popen([sys.executable, "-c", code, str(lock)], stdout=subprocess.PIPE,
                         text=True)  # fmt: skip
    assert p.stdout is not None and p.stdout.readline().strip() == "held"
    start = time.monotonic()
    with CheckSlot(lock).hold() as waited:
        pass
    p.wait(10)
    assert waited >= 0.5 and time.monotonic() - start >= 0.5


def test_worker_and_experiment_runs_install_the_shared_gate(foreman_home):
    gate = check_slot.install_shared()
    assert gate.lock_path == foreman_home / "run" / "check-slot.lock"
    assert check_slot.install_shared() is gate  # once per process
