//! The file-lock rules of `src/foreman_inator/locks.py` (todo #19), ported to a
//! standalone crate with the SQLite store replaced by in-memory state. The Python
//! module's docstring is the specification; the Python code does not change and nothing
//! calls this crate yet (#159).
//!
//! Two tickets never edit the same file at once. Each ticket has a *wanted* set of paths
//! and a *held* set: a ticket may start or publish only when it holds everything it
//! wants, and one that wants a path another ticket holds waits, keeping what it holds,
//! until the holder releases. Pairs, chat-session holders, dormant tickets and path
//! prediction are not ported.
//!
//! [`paths`] turns paths into lock keys and says which keys cover a common file;
//! [`model`] holds what the manager reports; [`manager::Locks`] is the manager.

pub mod manager;
pub mod model;
pub mod paths;

mod graph;
mod reads;
mod state;
