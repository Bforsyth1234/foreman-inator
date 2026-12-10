//! What the lock manager reports: a result, a conflict, a waiter and an error.

use std::fmt;

/// A ticket's id. Ids only increase, so the youngest ticket has the highest one.
pub type TicketId = u64;

/// ``path`` (wanted by a ticket) is blocked by lock ``held`` of ticket ``holder``.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Conflict {
    /// The wanted path, as a lock key.
    pub path: String,
    /// The lock key that blocks it.
    pub held: String,
    /// The ticket holding that lock.
    pub holder: TicketId,
}

/// What an [`acquire`](crate::manager::Locks::acquire),
/// [`widen`](crate::manager::Locks::widen) or [`may_start`](crate::manager::Locks::may_start)
/// call left behind.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LockResult {
    /// The ticket the call was for.
    pub ticket_id: TicketId,
    /// The ticket's lock keys after the call.
    pub held: Vec<String>,
    /// What keeps the ticket from starting or publishing, if anything.
    pub conflicts: Vec<Conflict>,
    /// Tickets made to release their locks to break a deadlock.
    pub yielded: Vec<TicketId>,
    /// The ticket is closed (done or dropped): nothing was locked.
    pub closed: bool,
}

impl LockResult {
    /// What a call left behind for an open ticket.
    pub(crate) fn open(
        ticket_id: TicketId,
        held: Vec<String>,
        conflicts: Vec<Conflict>,
        yielded: Vec<TicketId>,
    ) -> Self {
        Self {
            ticket_id,
            held,
            conflicts,
            yielded,
            closed: false,
        }
    }

    /// A closed ticket: nothing was locked, whatever it still holds.
    pub(crate) fn closed(ticket_id: TicketId, held: Vec<String>) -> Self {
        Self {
            ticket_id,
            held,
            conflicts: Vec::new(),
            yielded: Vec::new(),
            closed: true,
        }
    }

    /// The ticket holds everything it wants and may start or publish.
    pub fn ok(&self) -> bool {
        self.conflicts.is_empty() && !self.closed
    }

    /// The tickets holding what this ticket wants, each once, oldest first.
    pub fn blockers(&self) -> Vec<TicketId> {
        ticket_ids(&self.conflicts)
    }
}

/// An open ticket that wants paths other tickets hold.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Waiter {
    /// The waiting ticket.
    pub ticket_id: TicketId,
    /// The tickets it waits on, each once, oldest first.
    pub blockers: Vec<TicketId>,
    /// Each wanted path and the lock that blocks it.
    pub conflicts: Vec<Conflict>,
}

/// Why the manager refused a call.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    /// No ticket has this id.
    UnknownTicket(TicketId),
    /// A thread panicked while holding the manager's state, which may be inconsistent.
    Poisoned,
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::UnknownTicket(id) => write!(f, "no ticket {id}"),
            Error::Poisoned => f.write_str("a thread panicked while holding the lock state"),
        }
    }
}

impl std::error::Error for Error {}

/// The tickets behind ``conflicts``, each once, oldest first.
pub(crate) fn ticket_ids(conflicts: &[Conflict]) -> Vec<TicketId> {
    let mut ids: Vec<TicketId> = conflicts.iter().map(|c| c.holder).collect();
    ids.sort_unstable();
    ids.dedup();
    ids
}
