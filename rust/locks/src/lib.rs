//! File locks for parallel tickets: a port of the lock rules of
//! `src/foreman_inator/locks.py` (see its module docstring, the specification), with the
//! SQLite store replaced by in-memory state behind one `Mutex`.
//!
//! Out of scope: pairs, chat-session holders, dormant tickets and file prediction.

#![forbid(unsafe_code)]

mod manager;
mod model;
mod paths;
mod state;
mod tickets;

pub use manager::Locks;
pub use model::{Conflict, LockError, LockResult, Waiter};
pub use paths::{clean_paths, covered, deglob, is_dir, lock_key, normalise, overlaps};
