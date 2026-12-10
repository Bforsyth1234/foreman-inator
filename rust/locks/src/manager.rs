//! The lock manager: every public method is one critical section of one `Mutex`, which
//! stands in for the `BEGIN IMMEDIATE` transaction of `locks.py`.

use std::collections::BTreeSet;
use std::sync::{Mutex, MutexGuard};

use crate::model::{LockError, LockResult};
use crate::paths::{clean_paths, covered, lock_key};
use crate::state::{conflicts, State};

/// Per-repo file locks for tickets, safe to share between threads in an `Arc`.
#[derive(Debug, Default)]
pub struct Locks {
    state: Mutex<State>,
}

impl Locks {
    pub fn new() -> Self {
        Self::default()
    }

    /// The state. No method panics while holding it, so a poisoned lock still holds
    /// consistent state and is recovered rather than propagated.
    pub(crate) fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    // -- writes --

    /// Add `files` to the ticket's wanted set and lock all of it, or nothing new.
    ///
    /// On conflict the ticket keeps what it held, unless it had to yield to break a
    /// deadlock: the youngest ticket on a wait-for cycle releases everything.
    pub fn acquire<I, S>(&self, id: u64, files: I) -> Result<LockResult, LockError>
    where
        I: IntoIterator<Item = S>,
        S: AsRef<str>,
    {
        let add = clean_paths(files);
        let mut st = self.state();
        let t = st.ticket(id)?;
        let repo = t.repo.clone();
        let done = |st: &State, conflicts, yielded| LockResult {
            ticket_id: id,
            held: st.held(id),
            conflicts,
            yielded,
            closed: false,
        };
        if !t.open {
            return Ok(LockResult {
                closed: true,
                ..done(&st, Vec::new(), Vec::new())
            });
        }
        st.sweep_repo(&repo);
        st.want(id, &add)?;
        let mut yielded: Vec<u64> = Vec::new();
        loop {
            let rows = st.rows(&repo);
            let missing = st.missing(id, &rows)?;
            let cs = conflicts(id, &missing, &rows);
            if cs.is_empty() {
                st.insert(id, &repo, &missing);
                return Ok(done(&st, cs, yielded));
            }
            if yielded.contains(&id) {
                return Ok(done(&st, cs, yielded));
            }
            let Some(cycle) = st.cycle_through(id, &repo)? else {
                return Ok(done(&st, cs, yielded));
            };
            let Some(&victim) = cycle.iter().max() else {
                return Ok(done(&st, cs, yielded));
            };
            st.release(victim);
            yielded.push(victim);
        }
    }

    /// Can this ticket's next job start now? Locks its wanted set if so.
    pub fn may_start(&self, id: u64) -> Result<LockResult, LockError> {
        self.acquire(id, std::iter::empty::<&str>())
    }

    /// After an attempt: wanted ∪ diff files ∪ both sides of each rename, atomically.
    pub fn widen<I, S>(
        &self,
        id: u64,
        diff_files: I,
        renames: &[(&str, &str)],
    ) -> Result<LockResult, LockError>
    where
        I: IntoIterator<Item = S>,
        S: AsRef<str>,
    {
        let mut paths: Vec<String> = diff_files
            .into_iter()
            .map(|p| p.as_ref().to_string())
            .collect();
        for (old, new) in renames {
            paths.push((*old).to_string());
            paths.push((*new).to_string());
        }
        self.acquire(id, paths)
    }

    /// Wanted and held become exactly `files` (a published PR's changed files), in one
    /// critical section. Returns the keys dropped. A closed ticket or no usable file
    /// leaves everything unchanged.
    pub fn narrow<I, S>(&self, id: u64, files: I) -> Result<Vec<String>, LockError>
    where
        I: IntoIterator<Item = S>,
        S: AsRef<str>,
    {
        let keep = clean_paths(files);
        let mut st = self.state();
        let t = st.ticket(id)?;
        if keep.is_empty() || !t.open {
            return Ok(Vec::new());
        }
        let repo = t.repo.clone();
        let unchanged = t.owned == keep;
        let before = st.held(id);
        let keys: Vec<String> = keep
            .iter()
            .map(|p| lock_key(p))
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect();
        let dropped: Vec<String> = before
            .iter()
            .filter(|k| !covered(k, &keys))
            .cloned()
            .collect();
        if dropped.is_empty() && unchanged {
            return Ok(Vec::new());
        }
        st.ticket_mut(id)?.owned = keep;
        st.release(id);
        let kept: Vec<String> = keys.into_iter().filter(|k| covered(k, &before)).collect();
        st.insert(id, &repo, &kept);
        Ok(dropped)
    }

    /// Drop every lock the ticket holds; return how many. Safe to call twice.
    pub fn release(&self, id: u64) -> Result<usize, LockError> {
        let mut st = self.state();
        st.ticket(id)?;
        Ok(st.release(id))
    }

    /// Delete the lock rows of closed tickets; return how many.
    pub fn sweep(&self) -> usize {
        let mut st = self.state();
        let repos: Vec<String> = st.locks.keys().cloned().collect();
        repos.iter().map(|r| st.sweep_repo(r)).sum()
    }
}
