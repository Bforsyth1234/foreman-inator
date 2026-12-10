"""``Store`` methods for per-repo settings and poll cursors."""

from __future__ import annotations

from foreman_inator.db.base import StoreBase
from foreman_inator.db.convert import _row_to, _ts
from foreman_inator.db.enums import (
    DEFAULT_CURSOR,
    REVIEW_MODES,
    WRITER_MODES,
    ReviewMode,
    WriterMode,
)
from foreman_inator.db.rows import (
    RepoSettings,
)


class RepoSettingsMixin(StoreBase):
    """RepoSettings methods of ``Store`` (store.py)."""

    # -- repo settings --

    def get_repo_settings(self, repo: str) -> RepoSettings | None:
        row = self._one("SELECT * FROM repo_settings WHERE repo = ?", (repo,))
        return _row_to(RepoSettings, row) if row else None

    def set_verify_command(self, repo: str, verify_command: str | None) -> RepoSettings:
        now = _ts(self.now())
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO repo_settings (repo, verify_command, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (repo) DO UPDATE SET verify_command = excluded.verify_command,"
                " updated_at = excluded.updated_at",
                (repo, verify_command, now),
            )
        settings = self.get_repo_settings(repo)
        assert settings is not None
        return settings

    def set_install_command(self, repo: str, install_command: str | None) -> RepoSettings:
        """Save ``repo``'s dependency-install command (#45); None clears it (detected
        again from the lockfiles)."""
        now = _ts(self.now())
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO repo_settings (repo, install_command, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (repo) DO UPDATE SET install_command = excluded.install_command,"
                " updated_at = excluded.updated_at",
                (repo, install_command, now),
            )
        settings = self.get_repo_settings(repo)
        assert settings is not None
        return settings

    def set_profile(
        self, repo: str, writer_mode: WriterMode | None, review_mode: ReviewMode | None
    ) -> RepoSettings:
        """Save ``repo``'s profile (#51). None stores NULL (``normal``). Presets and
        ``--writer`` / ``--review`` are resolved by ``routing.profile.resolve``."""
        if writer_mode is not None and writer_mode not in WRITER_MODES:
            raise ValueError(f"unknown writer mode {writer_mode!r}; valid: {WRITER_MODES}")
        if review_mode is not None and review_mode not in REVIEW_MODES:
            raise ValueError(f"unknown review mode {review_mode!r}; valid: {REVIEW_MODES}")
        now = _ts(self.now())
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO repo_settings (repo, writer_mode, review_mode, updated_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT (repo) DO UPDATE SET"
                " writer_mode = excluded.writer_mode, review_mode = excluded.review_mode,"
                " updated_at = excluded.updated_at",
                (repo, writer_mode, review_mode, now),
            )
        settings = self.get_repo_settings(repo)
        assert settings is not None
        return settings

    def set_cloud(self, repo: str, cloud: bool) -> RepoSettings:
        """Save ``repo``'s cloud setting (#49). False is "local only": the repo's code
        never goes to a cloud model (escalation, review, spend gate, experiments)."""
        now = _ts(self.now())
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO repo_settings (repo, cloud, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (repo) DO UPDATE SET cloud = excluded.cloud,"
                " updated_at = excluded.updated_at",
                (repo, int(bool(cloud)), now),
            )
        settings = self.get_repo_settings(repo)
        assert settings is not None
        return settings

    def repo_allows_cloud(self, repo: str | None) -> bool:
        """False only when ``repo`` is set local only (#49). A repo with no settings row,
        or None (no repo known), allows cloud: the default (invariant 7c's caps apply)."""
        if not repo:
            return True
        settings = self.get_repo_settings(repo)
        return True if settings is None else bool(settings.cloud)

    def local_only_repos(self) -> frozenset[str]:
        """Every repo set local only (#49)."""
        if not self._has_column("repo_settings", "cloud"):
            return frozenset()
        rows = self.query("SELECT repo FROM repo_settings WHERE cloud = 0")
        return frozenset(r["repo"] for r in rows)

    def set_chat_network(self, repo: str, on: bool) -> RepoSettings:
        """Save ``repo``'s chat network opt-in (#60, decision 4). True gives the repo's
        chat sandbox the dependency-install outbound policy (ports 443/80); tickets are
        unaffected."""
        now = _ts(self.now())
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO repo_settings (repo, chat_network, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (repo) DO UPDATE SET chat_network = excluded.chat_network,"
                " updated_at = excluded.updated_at",
                (repo, int(bool(on)), now),
            )
        settings = self.get_repo_settings(repo)
        assert settings is not None
        return settings

    def repo_allows_chat_network(self, repo: str | None) -> bool:
        """True only when ``repo`` opted in with ``set_chat_network``. Closed by default:
        a repo with no settings row, or None, gets no network (fail closed, 7g)."""
        if not repo:
            return False
        settings = self.get_repo_settings(repo)
        return False if settings is None else bool(settings.chat_network)

    def mark_verify_prompted(self, repo: str) -> bool:
        """Record the one-time "no verify command" flag. True only on the first call."""
        now = _ts(self.now())
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO repo_settings (repo, updated_at) VALUES (?, ?)"
                " ON CONFLICT (repo) DO NOTHING",
                (repo, now),
            )
            cur = conn.execute(
                "UPDATE repo_settings SET verify_prompted_at = ?, updated_at = ?"
                " WHERE repo = ? AND verify_prompted_at IS NULL",
                (now, now, repo),
            )
            return cur.rowcount == 1

    # -- poll cursors --

    def get_cursor(self, repo: str, name: str = DEFAULT_CURSOR) -> str | None:
        row = self._one("SELECT value FROM poll_cursors WHERE repo = ? AND name = ?", (repo, name))
        return row["value"] if row else None

    def set_cursor(self, repo: str, value: str, name: str = DEFAULT_CURSOR) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO poll_cursors (repo, name, value, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (repo, name) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (repo, name, value, _ts(self.now())),
            )
