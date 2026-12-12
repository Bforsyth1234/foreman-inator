"""Conversions between Python values and stored column values, shared by every table."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import fields
from datetime import UTC, datetime
from typing import Any

# --- Conversions ----------------------------------------------------------------------

_BOOL_FIELDS = frozenset(
    {
        "tests_passed",
        "build_passed",
        "tests_nonvacuous",
        "shadow",
        "ci_passed",
        "cloud",
        "chat_network",
        "plan",
    }
)
_JSON_TUPLE_FIELDS = frozenset({"owned_files", "depends_on", "files"})


def _ts(value: datetime) -> str:
    """Datetime → stored text. Naive values are taken as UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _to_db(name: str, value: Any) -> Any:
    if value is None:
        return None
    if name in _JSON_TUPLE_FIELDS:
        if isinstance(value, str):
            raise TypeError(f"{name} must be a sequence of paths, not a string")
        return json.dumps(list(value))
    if isinstance(value, datetime):
        return _ts(value)
    if isinstance(value, bool):
        return int(value)
    return value


def _from_db(name: str, value: Any) -> Any:
    if value is None:
        return None
    if name in _BOOL_FIELDS:
        return bool(value)
    if name in _JSON_TUPLE_FIELDS:
        return tuple(json.loads(value))
    if name.endswith("_at"):
        return datetime.fromisoformat(value)
    return value


def _row_to[T](cls: type[T], row: sqlite3.Row) -> T:
    # A column a later migration adds is missing from rows read part-way through the
    # migrations (a test of an older migration): the field's default stands in for it.
    have = set(row.keys())
    values = {f.name: _from_db(f.name, row[f.name]) for f in fields(cls) if f.name in have}  # type: ignore[arg-type]
    return cls(**values)
