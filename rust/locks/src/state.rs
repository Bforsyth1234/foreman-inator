//! The in-memory state the manager's rules run on: the tickets (their repo, whether they
//! are open, and their wanted files) and the lock rows, plus the row-level rules of
//! `locks.py` that neither lock nor decide.

use std::collections::{BTreeMap, BTreeSet};

use crate::model::{Conflict, Error, TicketId};
use crate::paths::{clean_paths, covered, lock_key, overlaps};

#[derive(Debug)]
pub(crate) struct Ticket {
    pub repo: String,
    /// Open (todo, in progress, testing) or closed (done or dropped).
    pub open: bool,
    /// The wanted set: clean paths, first spelling first.
    pub owned: Vec<String>,
}

/// One lock row: a lock key and the ticket holding it.
pub(crate) struct Row {
    pub path: String,
    pub holder: TicketId,
}

#[derive(Debug, Default)]
pub(crate) struct State {
    next_id: TicketId,
    tickets: BTreeMap<TicketId, Ticket>,
    /// repo → lock key → holder, iterated in repo-then-path order.
    rows: BTreeMap<String, BTreeMap<String, TicketId>>,
}

impl State {
    /// Register an open ticket; its id is one more than every id handed out before.
    pub fn add_ticket(&mut self, repo: &str, owned: Vec<String>) -> TicketId {
        self.next_id += 1;
        let ticket = Ticket {
            repo: repo.to_string(),
            open: true,
            owned,
        };
        self.tickets.insert(self.next_id, ticket);
        self.next_id
    }

    /// The ticket with this id, or [`Error::UnknownTicket`].
    pub fn get(&self, id: TicketId) -> Result<&Ticket, Error> {
        self.tickets.get(&id).ok_or(Error::UnknownTicket(id))
    }

    /// The ticket with this id, to change, or [`Error::UnknownTicket`].
    pub fn get_mut(&mut self, id: TicketId) -> Result<&mut Ticket, Error> {
        self.tickets.get_mut(&id).ok_or(Error::UnknownTicket(id))
    }

    /// The open tickets of a repo, oldest first.
    pub fn open_in(&self, repo: &str) -> Vec<(TicketId, &Ticket)> {
        self.tickets
            .iter()
            .filter(|(_, t)| t.open && t.repo == repo)
            .map(|(&id, t)| (id, t))
            .collect()
    }

    /// Add ``add`` to the ticket's wanted set.
    pub fn want(&mut self, id: TicketId, add: &[String]) -> Result<(), Error> {
        let owned = clean_paths(self.get(id)?.owned.iter().chain(add));
        self.get_mut(id)?.owned = owned;
        Ok(())
    }

    /// The ticket's wanted paths.
    fn wanted(&self, id: TicketId) -> &[String] {
        self.tickets.get(&id).map_or(&[], |t| t.owned.as_slice())
    }

    /// The lock keys a ticket holds, in path order.
    pub fn held(&self, id: TicketId) -> Vec<String> {
        self.rows
            .values()
            .flatten()
            .filter(|(_, &holder)| holder == id)
            .map(|(path, _)| path.clone())
            .collect()
    }

    /// The lock rows of a repo, in path order.
    pub fn rows_in(&self, repo: &str) -> Vec<Row> {
        self.rows.get(repo).map_or_else(Vec::new, |paths| {
            paths
                .iter()
                .map(|(path, &holder)| Row {
                    path: path.clone(),
                    holder,
                })
                .collect()
        })
    }

    /// The repos that have a lock row.
    pub fn repos(&self) -> Vec<String> {
        self.rows
            .iter()
            .filter(|(_, paths)| !paths.is_empty())
            .map(|(repo, _)| repo.clone())
            .collect()
    }

    /// Lock ``keys`` for the ticket. They must be free: the overlap check comes first.
    pub fn take(&mut self, holder: TicketId, repo: &str, keys: &[String]) {
        if keys.is_empty() {
            return;
        }
        let paths = self.rows.entry(repo.to_string()).or_default();
        paths.extend(keys.iter().cloned().map(|key| (key, holder)));
    }

    /// Drop every lock the ticket holds; returns how many rows went.
    pub fn release(&mut self, id: TicketId) -> usize {
        self.rows
            .values_mut()
            .map(|paths| {
                let mine: Vec<String> = paths
                    .iter()
                    .filter(|(_, &holder)| holder == id)
                    .map(|(path, _)| path.clone())
                    .collect();
                for key in &mine {
                    paths.remove(key);
                }
                mine.len()
            })
            .sum()
    }

    /// Drop the lock rows of tickets in ``repo`` that are not open; returns how many
    /// rows went.
    pub fn sweep_repo(&mut self, repo: &str) -> usize {
        let open: BTreeSet<TicketId> = self.open_in(repo).into_iter().map(|(id, _)| id).collect();
        let stale: BTreeSet<TicketId> = self
            .rows_in(repo)
            .into_iter()
            .map(|row| row.holder)
            .filter(|holder| !open.contains(holder))
            .collect();
        stale.into_iter().map(|id| self.release(id)).sum()
    }

    /// The ticket's wanted keys not yet inside a lock of its own.
    pub fn missing(&self, id: TicketId, rows: &[Row]) -> Vec<String> {
        missing(self.wanted(id), id, rows)
    }

    /// Which of the ticket's wanted keys other tickets hold: whom it waits on.
    pub fn blocked(&self, id: TicketId, rows: &[Row]) -> Vec<Conflict> {
        conflicts(id, &self.missing(id, rows), rows)
    }
}

/// A holder's wanted keys not yet inside a lock of its own.
pub(crate) fn missing(owned: &[String], holder: TicketId, rows: &[Row]) -> Vec<String> {
    let mine: Vec<&str> = rows
        .iter()
        .filter(|row| row.holder == holder)
        .map(|row| row.path.as_str())
        .collect();
    let mut keys: Vec<String> = Vec::new();
    for path in owned {
        let key = lock_key(path);
        if !keys.contains(&key) {
            keys.push(key);
        }
    }
    keys.into_iter()
        .filter(|key| !covered(key, mine.iter().copied()))
        .collect()
}

/// Each of ``keys`` against the rows in path order: the other tickets' locks that
/// cover it.
pub(crate) fn conflicts(holder: TicketId, keys: &[String], rows: &[Row]) -> Vec<Conflict> {
    let mut out = Vec::new();
    for key in keys {
        for row in rows {
            if row.holder != holder && overlaps(key, &row.path) {
                out.push(Conflict {
                    path: key.clone(),
                    held: row.path.clone(),
                    holder: row.holder,
                });
            }
        }
    }
    out
}
