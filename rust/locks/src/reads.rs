//! The read-only half of [`Locks`], the ``-- reads --`` of `locks.py`: what a ticket
//! wants and holds, which of some files other tickets hold, and who waits on whom.

use crate::manager::Locks;
use crate::model::{ticket_ids, Conflict, Error, TicketId, Waiter};
use crate::paths::{clean_paths, lock_key};
use crate::state::conflicts;

impl Locks {
    /// The ticket's wanted set.
    pub fn owned_files(&self, id: TicketId) -> Result<Vec<String>, Error> {
        Ok(self.lock()?.get(id)?.owned.clone())
    }

    /// The lock keys the ticket holds, in path order.
    pub fn held(&self, id: TicketId) -> Result<Vec<String>, Error> {
        let st = self.lock()?;
        st.get(id)?;
        Ok(st.held(id))
    }

    /// Which of ``diff_files`` other tickets hold. Read-only: locks nothing.
    pub fn conflicts(
        &self,
        id: TicketId,
        diff_files: impl IntoIterator<Item = impl AsRef<str>>,
    ) -> Result<Vec<Conflict>, Error> {
        let keys: Vec<String> = clean_paths(diff_files)
            .iter()
            .map(|path| lock_key(path))
            .collect();
        let st = self.lock()?;
        let rows = st.rows_in(&st.get(id)?.repo);
        Ok(conflicts(id, &keys, &rows))
    }

    /// Open tickets in ``repo`` that are paused on another ticket's locks. Read-only.
    pub fn waiting(&self, repo: &str) -> Result<Vec<Waiter>, Error> {
        let st = self.lock()?;
        let rows = st.rows_in(repo);
        Ok(st
            .open_in(repo)
            .into_iter()
            .filter_map(|(id, _)| {
                let cs = st.blocked(id, &rows);
                (!cs.is_empty()).then(|| Waiter {
                    ticket_id: id,
                    blockers: ticket_ids(&cs),
                    conflicts: cs,
                })
            })
            .collect())
    }
}
