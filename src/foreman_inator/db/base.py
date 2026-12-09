"""``StoreBase``: the store's connection, transactions, raw reads and migration runner.

One ``Store`` holds one connection guarded by a re-entrant lock, so the worker's
threads can share it. A metrics page in another process opens its own
``Store(path, read_only=True)``. WAL mode lets that reader run beside the writer.

Each table group's mixin (tickets.py, attempts.py, ...) subclasses ``StoreBase``;
``Store`` in store.py combines them.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

from foreman_inator.db.convert import _to_db, _ts
from foreman_inator.db.rows import NotFoundError, StoreError
from foreman_inator.db.schema import FK_OFF_PRAGMA, Migration, load_migrations


class StoreBase:
    """Connection, transactions, raw reads and migrations; ``Store`` documents the
    constructor."""

    def __init__(
        self,
        path: str | Path,
        *,
        read_only: bool = False,
        auto_migrate: bool = True,
        clock: Callable[[], datetime] | None = None,
        migrations: Traversable | Path | None = None,
        busy_timeout_ms: int = 5000,
    ) -> None:
        self.path = Path(path)
        self.read_only = read_only
        self._clock = clock or (lambda: datetime.now(UTC))
        self._migrations_source = migrations
        self._lock = threading.RLock()
        self._tx_depth = 0
        if read_only:
            uri = f"{self.path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=False)
        else:
            conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        conn.execute("PRAGMA foreign_keys = ON")
        if not read_only:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        self._conn = conn
        if auto_migrate and not read_only:
            self.migrate()

    # -- lifecycle --

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def now(self) -> datetime:
        return self._clock()

    # -- transactions and raw reads --

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Group several writes atomically. Nested calls join the outer transaction."""
        with self._lock:
            if self._tx_depth:
                self._tx_depth += 1
                try:
                    yield self._conn
                finally:
                    self._tx_depth -= 1
                return
            self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")
            finally:
                self._tx_depth = 0

    def query(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> list[sqlite3.Row]:
        """Run a read query (for metrics). Rows support ``row["name"]``."""
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def _insert(self, table: str, values: dict[str, Any]) -> int:
        names = list(values)
        cols = ", ".join(f'"{n}"' for n in names)
        marks = ", ".join("?" for _ in names)
        params = [_to_db(n, values[n]) for n in names]
        with self.transaction() as conn:
            cur = conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", params)
            return int(cur.lastrowid or 0)

    def _update(
        self, table: str, key: str, key_value: Any, values: dict[str, Any], allowed: frozenset[str]
    ) -> None:
        bad = set(values) - allowed
        if bad:
            raise TypeError(f"cannot update {table} field(s): {', '.join(sorted(bad))}")
        if not values:
            return
        sets = ", ".join(f'"{n}" = ?' for n in values)
        params = [_to_db(n, v) for n, v in values.items()] + [key_value]
        with self.transaction() as conn:
            cur = conn.execute(f"UPDATE {table} SET {sets} WHERE {key} = ?", params)
            if cur.rowcount == 0:
                raise NotFoundError(f"no {table} row with {key} = {key_value!r}")

    # -- migrations --

    def schema_version(self) -> int:
        """Highest applied migration version (0 for an empty database)."""
        if not self._has_table("schema_migrations"):
            return 0
        row = self._one("SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations")
        return int(row["v"]) if row else 0

    def _has_table(self, name: str) -> bool:
        row = self._one("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,))
        return row is not None

    def _applied_versions(self) -> set[int]:
        rows = self.query("SELECT version FROM schema_migrations")
        return {int(r["version"]) for r in rows}

    def migrate(self) -> list[int]:
        """Apply pending migrations in order; return the versions applied (empty = no-op)."""
        if self.read_only:
            raise StoreError("read-only store cannot migrate")
        migrations = load_migrations(self._migrations_source)
        known = {m.version for m in migrations}
        applied_now: list[int] = []
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                " version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL"
                ") STRICT"
            )
            applied = self._applied_versions()
            unknown = applied - known
            if unknown:
                raise StoreError(
                    f"database has migrations this code does not know: {sorted(unknown)}"
                )
            for m in migrations:
                if m.version in applied:
                    continue
                self._apply(m)
                applied_now.append(m.version)
        return applied_now

    def _apply(self, m: Migration) -> None:
        body = m.sql.rstrip()
        if not body.endswith(";"):
            body += ";"
        name = m.name.replace("'", "''")
        # A table rebuild (SQLite's documented procedure) needs foreign keys off, which
        # cannot change inside a transaction; the check below stands in for them.
        fk_off = m.sql.lstrip().startswith(FK_OFF_PRAGMA)
        # The schema_migrations row goes first, so a second process racing on the same
        # version fails on its primary key and rolls back instead of re-running DDL.
        script = (
            "BEGIN IMMEDIATE;\n"
            "INSERT INTO schema_migrations (version, name, applied_at) "
            f"VALUES ({m.version}, '{name}', '{_ts(self.now())}');\n"
            f"{body}\n"
        )
        if fk_off:
            self._conn.execute("PRAGMA foreign_keys = OFF")
        try:
            self._conn.executescript(script)
            if fk_off:
                bad = self._conn.execute("PRAGMA foreign_key_check").fetchall()
                if bad:
                    raise StoreError(
                        f"migration {m.name} broke foreign keys: {[tuple(r) for r in bad][:5]}"
                    )
            self._conn.execute("COMMIT")
        except (sqlite3.Error, StoreError):
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            if m.version in self._applied_versions():
                return  # another process applied it first
            raise
        finally:
            if fk_off:
                self._conn.execute("PRAGMA foreign_keys = ON")

    def _has_column(self, table: str, column: str) -> bool:
        with self._lock:
            rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(r["name"] == column for r in rows)
