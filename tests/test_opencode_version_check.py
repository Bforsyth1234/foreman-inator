"""``fman setup`` warns when the installed OpenCode is not the 1.18.x line the driver
(config schema, HTTP API, context compaction) was written and verified against."""

from __future__ import annotations

from foreman_inator.runner.opencode import OPENCODE_VERSION
from foreman_inator.setup.deps import check_opencode, format_report


def _check(version_out: str):
    return check_opencode(run=lambda argv: version_out, which=lambda name: "/opt/bin/opencode")


def test_the_supported_line_passes_quietly():
    assert OPENCODE_VERSION.startswith("1.18.")
    for out in ("1.18.7\n", "1.18.9\n"):
        c = _check(out)
        assert c.ok and c.warning is None
        assert "[ok ] opencode" in format_report([c])


def test_another_version_is_reported_with_a_clear_warning():
    for out in ("1.19.6\n", "opencode v2.5.0\n", "dev build\n"):
        c = _check(out)
        assert c.ok and c.warning is not None
        assert OPENCODE_VERSION in c.warning and "compaction" in c.warning
        report = format_report([c])
        assert "[warn] opencode" in report and c.warning in report


def test_missing_opencode_is_still_missing():
    c = check_opencode(run=lambda argv: "", which=lambda name: None)
    assert not c.ok and c.warning is None
