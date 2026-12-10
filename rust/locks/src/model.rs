//! Results and errors of the lock manager.

use std::collections::BTreeSet;
use std::fmt;

/// `path` (wanted by the ticket) is blocked by lock `held` of ticket `holder`.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct Conflict {
    pub path: String,
    pub held: String,
    pub holder: u64,
}

/// The distinct holders of `conflicts`, in id order.
pub(crate) fn holder_ids(conflicts: &[Conflict]) -> Vec<u64> {
    let ids: BTreeSet<u64> = conflicts.iter().map(|c| c.holder).collect();
    ids.into_iter().collect()
}

/// What an `acquire`/`widen`/`may_start` call left behind.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct LockResult {
    pub ticket_id: u64,
    /// The ticket's lock keys after the call, in path order.
    pub held: Vec<String>,
    pub conflicts: Vec<Conflict>,
    /// Tickets made to release everything to break a deadlock.
    pub yielded: Vec<u64>,
    /// The ticket is closed: nothing was locked.
    pub closed: bool,
}

impl LockResult {
    /// The ticket holds everything it wants and may start or publish.
    pub fn ok(&self) -> bool {
        self.conflicts.is_empty() && !self.closed
    }

    /// Tickets holding what this ticket wants, in id order.
    pub fn blockers(&self) -> Vec<u64> {
        holder_ids(&self.conflicts)
    }
}

/// An open ticket that wants paths other tickets (`blockers`) hold.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Waiter {
    pub ticket_id: u64,
    pub blockers: Vec<u64>,
    pub conflicts: Vec<Conflict>,
}

/// Errors of the lock manager.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum LockError {
    /// No ticket has this id.
    UnknownTicket(u64),
}

impl fmt::Display for LockError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            LockError::UnknownTicket(id) => write!(f, "unknown ticket #{id}"),
        }
    }
}

impl std::error::Error for LockError {}
