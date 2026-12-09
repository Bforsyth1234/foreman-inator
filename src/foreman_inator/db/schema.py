"""Migration files: finding and reading them.

The schema lives in ``migrations/NNN_<name>.sql`` (loaded with ``importlib.resources``
so it works from an installed wheel). Each file is applied once, inside one
``BEGIN IMMEDIATE`` transaction together with its ``schema_migrations`` row
(``StoreBase.migrate`` in base.py). Later items add ``002_<name>.sql`` and so on;
they never edit an applied file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

from foreman_inator.db.rows import StoreError


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str


# --- Migrations -----------------------------------------------------------------------

_MIGRATION_FILE = re.compile(r"^(\d{3})_([a-z0-9_]+)\.sql$")
#: First line of a migration that rebuilds a referenced table (#43): applied with foreign
#: keys off, and checked with ``PRAGMA foreign_key_check`` before it commits.
FK_OFF_PRAGMA = "-- fman: foreign_keys off"


def default_migrations() -> Traversable:
    """The packaged migrations folder."""
    return resources.files("foreman_inator.db").joinpath("migrations")


def load_migrations(source: Traversable | Path | None = None) -> list[Migration]:
    """Read ``NNN_<name>.sql`` files from ``source`` (default: the packaged folder)."""
    folder = default_migrations() if source is None else source
    found: dict[int, Migration] = {}
    for entry in folder.iterdir():
        if not entry.name.endswith(".sql"):
            continue
        match = _MIGRATION_FILE.match(entry.name)
        if match is None:
            raise StoreError(f"bad migration file name {entry.name!r}: want NNN_name.sql")
        version = int(match.group(1))
        if version in found:
            raise StoreError(f"two migrations with version {version:03d}")
        found[version] = Migration(version, entry.name, entry.read_text(encoding="utf-8"))
    if not found:
        raise StoreError(f"no migrations found in {folder}")
    return [found[v] for v in sorted(found)]
