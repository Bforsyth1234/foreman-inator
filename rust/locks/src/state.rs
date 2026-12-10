//! The in-memory store the manager guards with one `Mutex`, and the rule helpers that
//! read it (`_missing`, `_conflicts`, `_sweep_repo`, `_cycle_through` in `locks.py`).

use std::collections::{BTreeMap, BTreeSet};

use crate::model::{holder_ids, Conflict, LockError};
use crate::paths::{clean_paths, covered, lock_key, overlaps};

/// A ticket: its repo, its wanted set (`owned_files`) and whether it is still open.
#[derive(Clone, Debug)]
pub(crate) struct Ticket {
    pub repo: String,
    pub owned: Vec<String>,
    pub open: bool,
}

/// One lock row: a lock key and the ticket holding it.
pub(crate) type Row = (String, u64);

#[derive(Debug, Default)]
pub(crate) struct State {
    pub last_id: u64,
    pub tickets: BTreeMap<u64, Ticket>,
    /// repo -> lock key -> holding ticket id; keys iterate in path order.
    pub locks: BTreeMap<String, BTreeMap<String, u64>>,
}

impl State {
    pub fn ticket(&self, id: u64) -> Result<&Ticket, LockError> {
        self.tickets.get(&id).ok_or(LockError::UnknownTicket(id))
    }

    pub fn ticket_mut(&mut self, id: u64) -> Result<&mut Ticket, LockError> {
        self.tickets
            .get_mut(&id)
            .ok_or(LockError::UnknownTicket(id))
    }

    /// The lock rows of `repo`, in path order.
    pub fn rows(&self, repo: &str) -> Vec<Row> {
        self.locks
            .get(repo)
            .map(|m| m.iter().map(|(k, t)| (k.clone(), *t)).collect())
            .unwrap_or_default()
    }

    /// The lock keys `id` holds, by repo and path.
    pub fn held(&self, id: u64) -> Vec<String> {
        self.locks
            .values()
            .flat_map(|m| m.iter().filter(|(_, t)| **t == id).map(|(k, _)| k.clone()))
            .collect()
    }

    /// Drop every lock `id` holds; return how many.
    pub fn release(&mut self, id: u64) -> usize {
        let mut n = 0;
        for m in self.locks.values_mut() {
            let before = m.len();
            m.retain(|_, t| *t != id);
            n += before - m.len();
        }
        self.locks.retain(|_, m| !m.is_empty());
        n
    }

    /// Lock `keys` in `repo` for `id`; a key someone already holds is left alone.
    pub fn insert(&mut self, id: u64, repo: &str, keys: &[String]) {
        if keys.is_empty() {
            return;
        }
        let m = self.locks.entry(repo.to_string()).or_default();
        for k in keys {
            m.entry(k.clone()).or_insert(id);
        }
    }

    /// Add `add` to the ticket's wanted set.
    pub fn want(&mut self, id: u64, add: &[String]) -> Result<(), LockError> {
        let t = self.ticket_mut(id)?;
        t.owned = clean_paths(t.owned.iter().chain(add));
        Ok(())
    }

    /// Release the rows of closed tickets in `repo`; return how many.
    pub fn sweep_repo(&mut self, repo: &str) -> usize {
        let live: BTreeSet<u64> = self
            .tickets
            .iter()
            .filter(|(_, t)| t.open && t.repo == repo)
            .map(|(id, _)| *id)
            .collect();
        let held: BTreeSet<u64> = self.rows(repo).into_iter().map(|(_, t)| t).collect();
        held.difference(&live).map(|id| self.release(*id)).sum()
    }

    /// The ticket's wanted keys not yet inside one of its own locks.
    pub fn missing(&self, id: u64, rows: &[Row]) -> Result<Vec<String>, LockError> {
        let t = self.ticket(id)?;
        let mine: Vec<&str> = rows
            .iter()
            .filter(|(_, h)| *h == id)
            .map(|(k, _)| k.as_str())
            .collect();
        let mut seen = BTreeSet::new();
        Ok(t.owned
            .iter()
            .map(|p| lock_key(p))
            .filter(|k| seen.insert(k.clone()))
            .filter(|k| !covered(k, &mine))
            .collect())
    }

    /// The open tickets of `repo`, in id order.
    pub fn open_in(&self, repo: &str) -> Vec<u64> {
        self.tickets
            .iter()
            .filter(|(_, t)| t.open && t.repo == repo)
            .map(|(id, _)| *id)
            .collect()
    }

    /// A wait-for cycle through `start` (ticket ids, `start` first), or `None`.
    pub fn cycle_through(&self, start: u64, repo: &str) -> Result<Option<Vec<u64>>, LockError> {
        let rows = self.rows(repo);
        let mut edges: BTreeMap<u64, Vec<u64>> = BTreeMap::new();
        for id in self.open_in(repo) {
            let cs = conflicts(id, &self.missing(id, &rows)?, &rows);
            edges.insert(id, holder_ids(&cs));
        }
        let mut parent: BTreeMap<u64, u64> = BTreeMap::new();
        let mut seen = BTreeSet::from([start]);
        let mut frontier = vec![start];
        while !frontier.is_empty() {
            let mut next = Vec::new();
            for node in frontier {
                for &to in edges.get(&node).map(Vec::as_slice).unwrap_or_default() {
                    if to == start {
                        let mut cycle = vec![start];
                        let mut cur = node;
                        while cur != start {
                            cycle.push(cur);
                            match parent.get(&cur) {
                                Some(p) => cur = *p,
                                None => break,
                            }
                        }
                        return Ok(Some(cycle));
                    }
                    if seen.insert(to) {
                        parent.insert(to, node);
                        next.push(to);
                    }
                }
            }
            frontier = next;
        }
        Ok(None)
    }
}

/// Which of `keys` rows of other tickets than `holder` overlap, key by key in order.
pub(crate) fn conflicts(holder: u64, keys: &[String], rows: &[Row]) -> Vec<Conflict> {
    let mut out = Vec::new();
    for k in keys {
        for (path, t) in rows {
            if *t != holder && overlaps(k, path) {
                out.push(Conflict {
                    path: k.clone(),
                    held: path.clone(),
                    holder: *t,
                });
            }
        }
    }
    out
}
