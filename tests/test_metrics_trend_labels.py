"""#186: trend buckets are labelled by their range, and the one holding today is partial."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from foreman_inator.db.store import Store
from foreman_inator.metrics import web
from foreman_inator.metrics.web import create_app

BASE = "http://127.0.0.1:8642"
FRIDAY = date(2026, 12, 11)


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 11, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.t


def _client(tmp_path: Path, done: list[tuple[str, str, float]]) -> TestClient:
    """One accepted ticket per (created, done, cost)."""
    clock = Clock()
    s = Store(tmp_path / "t.db", clock=clock)
    for n, (created, accepted, cost) in enumerate(done, 1):
        clock.t = datetime.fromisoformat(created).replace(tzinfo=UTC)
        t = s.create_ticket(
            repo="acme/app",
            issue_number=n,
            title="t",
            request="r",
            base_branch="main",
            routed_tier=1,
        )
        a = s.add_attempt(t.id, model="small", tier=1, trigger="first", kind="local")
        s.finish_attempt(a.id, "accepted", cost_usd=cost)
        s.set_accepted_attempt(t.id, a.id)
        clock.t = datetime.fromisoformat(accepted).replace(tzinfo=UTC)
        s.set_column(t.id, "done")
    s.close()
    return TestClient(create_app(tmp_path / "t.db"), base_url=BASE)


@pytest.fixture(autouse=True)
def _friday(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web, "local_today", lambda: FRIDAY)


def _chart(body: str) -> str:
    return body.split("<h3>Cost per accepted ticket</h3>", 1)[1].split("</svg>", 1)[0]


def _x_labels(svg: str) -> list[str]:
    return re.findall(
        r'<text class="axis" x="[\d.]+" y="\d+" text-anchor="\w+">([^<]*)</text>', svg
    )


def _dots(svg: str) -> list[tuple[str, str]]:
    return re.findall(r'<circle class="([^"]*)"[^>]*><title>([^<]*)</title>', svg)


TWO_WEEKS = [
    ("2026-11-16T09:00:00", "2026-11-17T12:00:00", 1.0),
    ("2026-12-07T09:00:00", "2026-12-11T08:00:00", 2.0),
]


def test_week_labels_are_ranges_and_the_current_week_is_partial(tmp_path: Path) -> None:
    body = _client(tmp_path, TWO_WEEKS).get("/", params={"bucket": "week"}).text
    assert "Trends (by week the ticket was accepted)" in body
    svg = _chart(body)
    assert _x_labels(svg) == ["Nov 16 - 22", "Nov 23 - 29", "Dec 7 - today"]
    assert [cls for cls, _ in _dots(svg)] == ["dot", "dot partial"]
    assert "the week so far" in body


def test_hover_has_range_value_count_and_so_far(tmp_path: Path) -> None:
    body = _client(tmp_path, TWO_WEEKS).get("/").text
    assert [t for _, t in _dots(_chart(body))] == [
        "Nov 16, 2026 - Nov 22, 2026: $1.00 (1 accepted)",
        "Dec 7, 2026 - Dec 11, 2026, so far: $2.00 (1 accepted)",
    ]


def test_month_labels_and_day_buckets_unchanged(tmp_path: Path) -> None:
    c = _client(
        tmp_path,
        [
            ("2026-11-02T09:00:00", "2026-11-03T12:00:00", 1.0),
            ("2026-12-09T09:00:00", "2026-12-09T12:00:00", 1.0),
            ("2026-12-10T09:00:00", "2026-12-11T08:00:00", 1.0),
        ],
    )
    month = c.get("/", params={"bucket": "month"}).text
    assert "Trends (by month the ticket was accepted)" in month
    assert _x_labels(_chart(month)) == ["Nov 2026", "Dec 1 - today"]
    assert [cls for cls, _ in _dots(_chart(month))] == ["dot", "dot partial"]
    day = c.get("/", params={"bucket": "day", "since": "2026-12-01"}).text
    svg = _chart(day)
    assert _x_labels(svg) == ["2026-12-09", "2026-12-10", "2026-12-11"]
    assert [cls for cls, _ in _dots(svg)] == ["dot", "dot partial"]


def test_a_range_ending_last_week_has_no_partial_bucket(tmp_path: Path) -> None:
    data = [TWO_WEEKS[0], ("2026-11-30T09:00:00", "2026-12-11T08:00:00", 2.0)]
    body = _client(tmp_path, data).get("/", params={"until": "2026-12-06"}).text
    svg = _chart(body)
    assert _x_labels(svg) == ["Nov 16 - 22", "Nov 23 - 29", "Dec 7 - 13"]
    assert [cls for cls, _ in _dots(svg)] == ["dot", "dot"]
    assert "so far" not in body


def test_api_adds_bucket_end_and_partial(tmp_path: Path) -> None:
    trend = _client(tmp_path, TWO_WEEKS).get("/api/metrics").json()["report"]["trend"]
    assert [(p["bucket"], p["bucket_end"], p["partial"], p["accepted"]) for p in trend] == [
        ("2026-11-16", "2026-11-22", False, 1),
        ("2026-11-23", "2026-11-29", False, 0),
        ("2026-11-30", "2026-12-06", False, 0),
        ("2026-12-07", "2026-12-13", True, 1),
    ]
    assert {"spend_usd", "local", "cost_per_accepted", "local_share"} <= set(trend[0])
