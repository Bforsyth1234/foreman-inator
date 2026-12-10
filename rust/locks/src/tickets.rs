//! `Locks`: ticket bookkeeping and read-only queries, each one critical section.

use crate::manager::Locks;
use crate::model::{holder_ids, Conflict, LockError, Waiter};
use crate::paths::{clean_paths, lock_key};
use crate::state::{conflicts, Ticket};

impl Locks {
    // -- tickets --

    /// A new open ticket in `repo` wanting `owned_files`; ids only increase.
    pub fn add_ticket<I, S>(&self, repo: &str, owned_files: I) -> u64
    where
        I: IntoIterator<Item = S>,
        S: AsRef<str>,
    {
        let owned = clean_paths(owned_files);
        let mut st = self.state();
        st.last_id += 1;
        let id = st.last_id;
        let repo = repo.to_string();
        st.tickets.insert(
            id,
            Ticket {
                repo,
                owned,
                open: true,
            },
        );
        id
    }

    /// Mark the ticket done. Its locks stay until `release` or a sweep.
    pub fn close_ticket(&self, id: u64) -> Result<(), LockError> {
        self.state().ticket_mut(id)?.open = false;
        Ok(())
    }

    /// Replace the ticket's wanted set.
    pub fn set_owned<I, S>(&self, id: u64, files: I) -> Result<(), LockError>
    where
        I: IntoIterator<Item = S>,
        S: AsRef<str>,
    {
        let owned = clean_paths(files);
        self.state().ticket_mut(id)?.owned = owned;
        Ok(())
    }

    /// The ticket's wanted set, as written.
    pub fn owned(&self, id: u64) -> Result<Vec<String>, LockError> {
        Ok(self.state().ticket(id)?.owned.clone())
    }

    // -- reads --

    /// The lock keys the ticket holds, in path order.
    pub fn held(&self, id: u64) -> Result<Vec<String>, LockError> {
        let st = self.state();
        st.ticket(id)?;
        Ok(st.held(id))
    }

    /// Which of `diff_files` other tickets hold. Read-only: locks nothing.
    pub fn conflicts<I, S>(&self, id: u64, diff_files: I) -> Result<Vec<Conflict>, LockError>
    where
        I: IntoIterator<Item = S>,
        S: AsRef<str>,
    {
        let keys: Vec<String> = clean_paths(diff_files)
            .iter()
            .map(|p| lock_key(p))
            .collect();
        let st = self.state();
        let t = st.ticket(id)?;
        Ok(conflicts(id, &keys, &st.rows(&t.repo)))
    }

    /// Open tickets in `repo` paused on someone else's locks, in id order. Read-only.
    pub fn waiting(&self, repo: &str) -> Result<Vec<Waiter>, LockError> {
        let st = self.state();
        let rows = st.rows(repo);
        let mut out = Vec::new();
        for id in st.open_in(repo) {
            let cs = conflicts(id, &st.missing(id, &rows)?, &rows);
            if !cs.is_empty() {
                let blockers = holder_ids(&cs);
                out.push(Waiter {
                    ticket_id: id,
                    blockers,
                    conflicts: cs,
                });
            }
        }
        Ok(out)
    }

    /// Every lock row as `(repo, key, ticket id)`, by repo and path.
    pub fn all_locks(&self) -> Vec<(String, String, u64)> {
        let st = self.state();
        st.locks
            .iter()
            .flat_map(|(r, m)| m.iter().map(|(k, t)| (r.clone(), k.clone(), *t)))
            .collect()
    }
}
