//! The wait-for graph of `locks.py`'s ``_cycle_through``: who waits on whom, and which
//! ticket must yield to break a cycle.

use std::collections::{BTreeMap, BTreeSet};

use crate::model::TicketId;
use crate::state::State;

/// The youngest ticket (highest id) on a wait-for cycle through ``start``, or [`None`].
///
/// Nodes are tickets; an edge goes from a ticket to each ticket holding what it wants.
/// The search is a breadth-first walk from ``start`` that takes the first edge back to
/// it, nearest layer first and oldest neighbour first, as in Python.
pub(crate) fn youngest_on_cycle(state: &State, start: TicketId, repo: &str) -> Option<TicketId> {
    let rows = state.rows_in(repo);
    let mut edges: BTreeMap<TicketId, BTreeSet<TicketId>> = BTreeMap::new();
    for (id, _) in state.open_in(repo) {
        let holders = state.blocked(id, &rows).into_iter().map(|c| c.holder);
        edges.entry(id).or_default().extend(holders);
    }
    let mut parent: BTreeMap<TicketId, TicketId> = BTreeMap::new();
    let mut seen = BTreeSet::from([start]);
    let mut frontier = vec![start];
    while !frontier.is_empty() {
        let mut next = Vec::new();
        for &node in &frontier {
            for &to in edges.get(&node).into_iter().flatten() {
                if to == start {
                    return Some(youngest_on_path(start, node, &parent));
                }
                if seen.insert(to) {
                    parent.insert(to, node);
                    next.push(to);
                }
            }
        }
        frontier = next;
    }
    None
}

/// The highest id on the cycle ``start`` ← ``node`` ← … ← ``start``.
fn youngest_on_path(
    start: TicketId,
    mut node: TicketId,
    parent: &BTreeMap<TicketId, TicketId>,
) -> TicketId {
    let mut youngest = start;
    while node != start {
        youngest = youngest.max(node);
        node = parent.get(&node).copied().unwrap_or(start);
    }
    youngest
}
