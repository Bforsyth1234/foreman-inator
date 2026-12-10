//! Helpers shared by the test files: the ``ticket()`` of `tests/test_locks.py` and the
//! two invariants it checks.

#![allow(dead_code)]

use std::collections::BTreeMap;

use locks::manager::Locks;
use locks::model::{LockResult, TicketId};
use locks::paths::overlaps;

pub const REPO: &str = "me/toy";

/// An open ticket in ``repo`` that wants ``owned``.
pub fn ticket_in(locks: &Locks, repo: &str, owned: &[&str]) -> TicketId {
    locks.add_ticket(repo, owned).unwrap()
}

/// An open ticket in ``REPO`` that wants ``owned``.
pub fn ticket(locks: &Locks, owned: &[&str]) -> TicketId {
    ticket_in(locks, REPO, owned)
}

/// ``widen`` with no renames.
pub fn widen(locks: &Locks, id: TicketId, diff: &[&str]) -> LockResult {
    locks
        .widen(id, diff, std::iter::empty::<(&str, &str)>())
        .unwrap()
}

/// The lock keys, in path order.
pub fn sorted(mut keys: Vec<String>) -> Vec<String> {
    keys.sort();
    keys
}

/// Who waits on whom, as ``(ticket, blockers)``.
pub fn waiters(locks: &Locks, repo: &str) -> Vec<(TicketId, Vec<TicketId>)> {
    locks
        .waiting(repo)
        .unwrap()
        .into_iter()
        .map(|w| (w.ticket_id, w.blockers))
        .collect()
}

/// The core invariant: no two tickets hold overlapping locks in one repo.
pub fn assert_no_shared_paths(locks: &Locks, ids: &[TicketId]) {
    let held: Vec<Vec<String>> = ids.iter().map(|&id| locks.held(id).unwrap()).collect();
    for (i, a) in held.iter().enumerate() {
        for (b, &other) in held.iter().zip(ids).skip(i + 1) {
            for p in a {
                for q in b {
                    assert!(
                        !overlaps(p, q),
                        "{} holds {p} and {other} holds {q}",
                        ids[i]
                    );
                }
            }
        }
    }
}

/// The second invariant: no ticket waits on a ticket that waits back on it.
pub fn assert_no_wait_cycle(locks: &Locks, repo: &str) {
    let edges: BTreeMap<TicketId, Vec<TicketId>> = waiters(locks, repo).into_iter().collect();
    let mut seen: BTreeMap<TicketId, u8> = BTreeMap::new();
    for &start in edges.keys() {
        if !seen.contains_key(&start) {
            visit(&edges, &mut seen, start);
        }
    }
}

/// A depth-first walk from ``node``; ``1`` marks a node on the path being walked.
fn visit(
    edges: &BTreeMap<TicketId, Vec<TicketId>>,
    seen: &mut BTreeMap<TicketId, u8>,
    node: TicketId,
) {
    seen.insert(node, 1);
    for &next in edges.get(&node).into_iter().flatten() {
        assert_ne!(
            seen.get(&next),
            Some(&1),
            "wait-for cycle through {node} -> {next}: {edges:?}"
        );
        if !seen.contains_key(&next) {
            visit(edges, seen, next);
        }
    }
    seen.insert(node, 2);
}

/// Compile-time proof that a manager can be shared between threads.
pub fn assert_send_sync<T: Send + Sync>() {}
