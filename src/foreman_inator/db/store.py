"""SQLite store: numbered migrations plus typed methods per table.

This module is the public entry point: ``Store`` and every name below are imported
from here. The code lives in smaller modules beside it, so a reader can open only
the part they need:

- ``enums.py``: ``Literal`` types and value tuples for enum columns (CHECK constraints).
- ``rows.py``: ``StoreError``, ``NotFoundError`` and the frozen row dataclasses.
- ``convert.py``: Python value <-> stored value conversions (``_ts``, ``_row_to``).
- ``schema.py``: migration files (``Migration``, ``load_migrations``).
- ``base.py``: ``StoreBase``: connection, lock, transactions, raw reads, ``migrate``.
- ``attempts.py``: attempts, kickbacks, reviews (``AttemptsMixin``).
- ``tickets.py``: tickets, ``ab:pair`` pairs, post-merge signals, split proposals
  (``TicketsMixin``).
- ``experiments.py``: experiments, prompt drafts, variants, champions.
- ``repo_settings.py``: per-repo settings and poll cursors.
- ``spend_ledger.py``: spend ledger, plan spend, spend approvals, plan purchases.
- ``file_locks.py``: file locks (ticket and chat holders).
- ``chat_sessions.py``: chat sessions and turns.

Each ``*Mixin`` subclasses ``StoreBase`` (``TicketsMixin`` subclasses ``AttemptsMixin``,
whose methods it calls), and ``Store`` below combines them all. Imports only go one
way: store.py -> mixins -> base.py -> schema/convert/rows -> enums.
"""

from __future__ import annotations

from foreman_inator.db.attempts import AttemptsMixin
from foreman_inator.db.chat_sessions import ChatSessionsMixin
from foreman_inator.db.convert import _BOOL_FIELDS as _BOOL_FIELDS
from foreman_inator.db.convert import _JSON_TUPLE_FIELDS as _JSON_TUPLE_FIELDS
from foreman_inator.db.convert import _from_db as _from_db
from foreman_inator.db.convert import _row_to as _row_to
from foreman_inator.db.convert import _to_db as _to_db
from foreman_inator.db.convert import _ts as _ts
from foreman_inator.db.enums import (
    CHAT_ENDED_STATES,
    CHAT_FINAL_STATES,
    CHAT_STATES,
    CHAT_TURN_STATUSES,
    CI_STATUSES,
    COLUMNS,
    DEFAULT_CURSOR,
    EXPERIMENT_MODES,
    EXPERIMENT_ORIGINS,
    EXPERIMENT_STATUSES,
    FAILURE_STEPS,
    KICKBACK_BY,
    LOSER_OUTCOMES,
    MODEL_KINDS,
    OPEN_COLUMNS,
    OPPONENT_REASONS,
    OUTCOMES,
    PAIR_SIDES,
    PAIR_STATUSES,
    RAN_APP,
    REVIEW_MODES,
    ROLES,
    SIGNAL_KINDS,
    SOURCES,
    SPEND_BUCKETS,
    TAGS,
    TRIGGERS,
    VERDICTS,
    WRITER_MODES,
    ChatState,
    ChatTurnStatus,
    CiStatus,
    Column,
    DraftStatus,
    EndReason,
    ExperimentMode,
    ExperimentOrigin,
    ExperimentStatus,
    FailureStep,
    KickbackBy,
    LoserOutcome,
    ModelKind,
    OpponentReason,
    Outcome,
    PairSide,
    PairStatus,
    RanApp,
    ReviewMode,
    Role,
    SignalKind,
    Source,
    SpendBucket,
    Tag,
    Trigger,
    Verdict,
    WriterMode,
)
from foreman_inator.db.experiments import ExperimentsMixin
from foreman_inator.db.file_locks import FileLocksMixin
from foreman_inator.db.repo_settings import RepoSettingsMixin
from foreman_inator.db.rows import (
    Attempt,
    ChampionChange,
    ChatSession,
    ChatTurn,
    Experiment,
    FileLock,
    Kickback,
    NotFoundError,
    Pair,
    PlanPurchase,
    PlanSpend,
    PostMergeSignal,
    PromptDraft,
    RepoSettings,
    Review,
    SpendApproval,
    SpendEntry,
    SplitAcceptance,
    SplitIssue,
    SplitProposal,
    SplitSubIssue,
    StoreError,
    Ticket,
    Variant,
)
from foreman_inator.db.schema import _MIGRATION_FILE as _MIGRATION_FILE
from foreman_inator.db.schema import (
    FK_OFF_PRAGMA,
    Migration,
    default_migrations,
    load_migrations,
)
from foreman_inator.db.spend_ledger import SpendLedgerMixin
from foreman_inator.db.tickets import TicketsMixin

__all__ = [
    "CHAT_ENDED_STATES",
    "CHAT_FINAL_STATES",
    "CHAT_STATES",
    "CHAT_TURN_STATUSES",
    "CI_STATUSES",
    "COLUMNS",
    "DEFAULT_CURSOR",
    "EXPERIMENT_MODES",
    "EXPERIMENT_ORIGINS",
    "EXPERIMENT_STATUSES",
    "FAILURE_STEPS",
    "FK_OFF_PRAGMA",
    "KICKBACK_BY",
    "LOSER_OUTCOMES",
    "MODEL_KINDS",
    "OPEN_COLUMNS",
    "OPPONENT_REASONS",
    "OUTCOMES",
    "PAIR_SIDES",
    "PAIR_STATUSES",
    "RAN_APP",
    "REVIEW_MODES",
    "ROLES",
    "SIGNAL_KINDS",
    "SOURCES",
    "SPEND_BUCKETS",
    "TAGS",
    "TRIGGERS",
    "VERDICTS",
    "WRITER_MODES",
    "Attempt",
    "ChampionChange",
    "ChatSession",
    "ChatState",
    "ChatTurn",
    "ChatTurnStatus",
    "CiStatus",
    "Column",
    "DraftStatus",
    "EndReason",
    "Experiment",
    "ExperimentMode",
    "ExperimentOrigin",
    "ExperimentStatus",
    "FailureStep",
    "FileLock",
    "Kickback",
    "KickbackBy",
    "LoserOutcome",
    "Migration",
    "ModelKind",
    "NotFoundError",
    "OpponentReason",
    "Outcome",
    "Pair",
    "PairSide",
    "PairStatus",
    "PlanPurchase",
    "PlanSpend",
    "PostMergeSignal",
    "PromptDraft",
    "RanApp",
    "RepoSettings",
    "Review",
    "ReviewMode",
    "Role",
    "SignalKind",
    "Source",
    "SpendApproval",
    "SpendBucket",
    "SpendEntry",
    "SplitAcceptance",
    "SplitIssue",
    "SplitProposal",
    "SplitSubIssue",
    "Store",
    "StoreError",
    "Tag",
    "Ticket",
    "Trigger",
    "Variant",
    "Verdict",
    "WriterMode",
    "default_migrations",
    "load_migrations",
]


# --- Store ----------------------------------------------------------------------------


class Store(
    TicketsMixin,
    AttemptsMixin,
    ExperimentsMixin,
    RepoSettingsMixin,
    SpendLedgerMixin,
    FileLocksMixin,
    ChatSessionsMixin,
):
    """Typed access to foreman-inator's SQLite database.

    ``Store(path)`` opens (creating the file if needed) and applies pending migrations.
    ``Store(path, read_only=True)`` opens an existing database for reading only and
    never migrates. ``clock`` returns "now" for every timestamp the store writes; tests
    pass a fake clock.
    """

    # -- lifecycle (the rest is in base.py) --

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
