//! The lock manager: the ``Locks`` class of `locks.py`, over in-memory state. Its
//! read-only methods are in `reads`.

use std::sync::{Mutex, MutexGuard};

use crate::graph::youngest_on_cycle;
use crate::model::{Error, LockResult, TicketId};
use crate::paths::{clean_paths, covered, lock_key};
use crate::state::{conflicts, State};

/// File locks for parallel tickets. All the state sits behind one mutex and every
/// public method is one critical section, which is what the store transaction is in
/// Python: two tickets never hold one path, whatever the thread. So a `Locks` can be
/// shared between threads, in an [`Arc`](std::sync::Arc).
#[derive(Debug, Default)]
pub struct Locks {
    state: Mutex<State>,
}

impl Locks {
    /// A manager with no tickets.
    pub fn new() -> Self {
        Self {
            state: Mutex::new(State::default()),
        }
    }

    /// The state, or [`Error::Poisoned`] if a thread died holding it.
    pub(crate) fn lock(&self) -> Result<MutexGuard<'_, State>, Error> {
        self.state.lock().map_err(|_| Error::Poisoned)
    }

    /// Register an open ticket of ``repo`` that wants ``owned_files``, and return its
    /// id: one more than every id handed out before.
    pub fn add_ticket(
        &self,
        repo: &str,
        owned_files: impl IntoIterator<Item = impl AsRef<str>>,
    ) -> Result<TicketId, Error> {
        Ok(self.lock()?.add_ticket(repo, clean_paths(owned_files)))
    }

    /// Mark the ticket closed (done or dropped). Its locks stay until released or swept.
    pub fn close_ticket(&self, id: TicketId) -> Result<(), Error> {
        self.lock()?.get_mut(id)?.open = false;
        Ok(())
    }

    /// Replace the ticket's wanted set with ``files``.
    pub fn set_owned(
        &self,
        id: TicketId,
        files: impl IntoIterator<Item = impl AsRef<str>>,
    ) -> Result<(), Error> {
        self.lock()?.get_mut(id)?.owned = clean_paths(files);
        Ok(())
    }

    /// Add ``files`` to the ticket's wanted set and lock all of it, or nothing new.
    ///
    /// On conflict the ticket keeps what it already held, unless it had to yield to
    /// break a deadlock; [`LockResult::yielded`] says which tickets yielded. The locks
    /// of closed tickets in the repo are swept first, so a leaked lock never blocks
    /// anyone. A closed ticket locks nothing and gets a result with ``closed`` set.
    pub fn acquire(
        &self,
        id: TicketId,
        files: impl IntoIterator<Item = impl AsRef<str>>,
    ) -> Result<LockResult, Error> {
        let add = clean_paths(files);
        let mut st = self.lock()?;
        let ticket = st.get(id)?;
        let (open, repo) = (ticket.open, ticket.repo.clone());
        if !open {
            return Ok(LockResult::closed(id, st.held(id)));
        }
        st.sweep_repo(&repo);
        st.want(id, &add)?;
        let mut yielded = Vec::new();
        loop {
            let rows = st.rows_in(&repo);
            let missing = st.missing(id, &rows);
            let cs = conflicts(id, &missing, &rows);
            if cs.is_empty() {
                st.take(id, &repo, &missing);
                return Ok(LockResult::open(id, st.held(id), cs, yielded));
            }
            if yielded.contains(&id) {
                return Ok(LockResult::open(id, Vec::new(), cs, yielded));
            }
            let Some(victim) = youngest_on_cycle(&st, id, &repo) else {
                return Ok(LockResult::open(id, st.held(id), cs, yielded));
            };
            st.release(victim);
            yielded.push(victim);
        }
    }

    /// Can this ticket's next job start now? Locks its wanted set if so.
    pub fn may_start(&self, id: TicketId) -> Result<LockResult, Error> {
        self.acquire(id, std::iter::empty::<&str>())
    }

    /// After an attempt: wanted ∪ ``diff_files`` ∪ both sides of each rename, atomically.
    pub fn widen(
        &self,
        id: TicketId,
        diff_files: impl IntoIterator<Item = impl AsRef<str>>,
        renames: impl IntoIterator<Item = (impl AsRef<str>, impl AsRef<str>)>,
    ) -> Result<LockResult, Error> {
        let mut paths: Vec<String> = diff_files
            .into_iter()
            .map(|path| path.as_ref().to_string())
            .collect();
        for (old, new) in renames {
            paths.extend([old.as_ref().to_string(), new.as_ref().to_string()]);
        }
        self.acquire(id, paths)
    }

    /// Wanted and held become exactly ``files`` (a published PR's changed files),
    /// atomically: the old rows go and the new ones are taken in one step, so no other
    /// ticket can take one of the kept files in between. Returns the keys dropped.
    /// A closed ticket or an empty ``files`` is left unchanged.
    pub fn narrow(
        &self,
        id: TicketId,
        files: impl IntoIterator<Item = impl AsRef<str>>,
    ) -> Result<Vec<String>, Error> {
        let keep = clean_paths(files);
        if keep.is_empty() {
            return Ok(Vec::new());
        }
        let mut st = self.lock()?;
        let ticket = st.get(id)?;
        let (open, repo) = (ticket.open, ticket.repo.clone());
        if !open {
            return Ok(Vec::new());
        }
        let mut keys: Vec<String> = keep.iter().map(|path| lock_key(path)).collect();
        keys.sort();
        keys.dedup();
        let before = st.held(id);
        let dropped: Vec<String> = before
            .iter()
            .filter(|key| !covered(key, &keys))
            .cloned()
            .collect();
        if dropped.is_empty() && st.get(id)?.owned == keep {
            return Ok(Vec::new());
        }
        st.get_mut(id)?.owned = keep;
        st.release(id);
        let kept: Vec<String> = keys
            .into_iter()
            .filter(|key| covered(key, &before))
            .collect();
        st.take(id, &repo, &kept);
        Ok(dropped)
    }

    /// Drop every lock the ticket holds (merge, drop, handover-and-close). Idempotent;
    /// returns how many rows went.
    pub fn release(&self, id: TicketId) -> Result<usize, Error> {
        let mut st = self.lock()?;
        st.get(id)?;
        Ok(st.release(id))
    }

    /// Delete the lock rows of closed tickets; returns how many.
    pub fn sweep(&self) -> Result<usize, Error> {
        let mut st = self.lock()?;
        let repos = st.repos();
        Ok(repos.iter().map(|repo| st.sweep_repo(repo)).sum())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_poisoned_state_is_an_error() {
        let state = Mutex::new(State::default());
        let _ = std::thread::scope(|s| {
            s.spawn(|| {
                let _held = state.lock().unwrap();
                panic!("a thread died holding the state");
            })
            .join()
        });
        let locks = Locks { state };
        assert_eq!(locks.sweep(), Err(Error::Poisoned));
    }
}
