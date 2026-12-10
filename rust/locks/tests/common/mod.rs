//! Helpers shared by the integration tests (the fixtures of `tests/test_locks.py`).
#![allow(dead_code)]

use std::collections::BTreeMap;

use locks::{overlaps, Locks};

pub const REPO: &str = "me/toy";

pub const NONE: [&str; 0] = [];

/// A new open ticket in `REPO` wanting nothing.
pub fn ticket(lk: &Locks) -> u64 {
    lk.add_ticket(REPO, NONE)
}

/// The core invariant: no two tickets hold overlapping locks in one repo.
pub fn assert_no_shared_paths(lk: &Locks) {
    let rows = lk.all_locks();
    for (i, a) in rows.iter().enumerate() {
        for b in &rows[i + 1..] {
            if a.0 == b.0 && a.2 != b.2 {
                assert!(!overlaps(&a.1, &b.1), "{a:?} and {b:?} overlap");
            }
        }
    }
}

/// No ticket waits, directly or not, on itself.
pub fn assert_no_wait_cycle(lk: &Locks, repo: &str) {
    let edges: BTreeMap<u64, Vec<u64>> = lk
        .waiting(repo)
        .unwrap()
        .into_iter()
        .map(|w| (w.ticket_id, w.blockers))
        .collect();
    let mut state: BTreeMap<u64, u8> = BTreeMap::new();
    fn visit(n: u64, edges: &BTreeMap<u64, Vec<u64>>, state: &mut BTreeMap<u64, u8>) {
        state.insert(n, 1);
        for &m in edges.get(&n).map(Vec::as_slice).unwrap_or_default() {
            assert_ne!(
                state.get(&m),
                Some(&1),
                "wait-for cycle {n} -> {m}: {edges:?}"
            );
            if !state.contains_key(&m) {
                visit(m, edges, state);
            }
        }
        state.insert(n, 2);
    }
    for &n in edges.keys() {
        if !state.contains_key(&n) {
            visit(n, &edges, &mut state);
        }
    }
}

/// A small deterministic generator (splitmix64): the standard library has no RNG.
pub struct Rng(u64);

impl Rng {
    pub fn new(seed: u64) -> Self {
        Rng(seed)
    }

    pub fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    /// A float in `[0, 1)`.
    pub fn random(&mut self) -> f64 {
        (self.next_u64() >> 11) as f64 / (1u64 << 53) as f64
    }

    /// An integer in `lo..=hi`.
    pub fn range(&mut self, lo: usize, hi: usize) -> usize {
        lo + (self.next_u64() % (hi - lo + 1) as u64) as usize
    }

    pub fn choice<T: Copy>(&mut self, items: &[T]) -> T {
        items[self.range(0, items.len() - 1)]
    }

    /// `k` distinct items of `items`, in random order.
    pub fn sample<T: Copy>(&mut self, items: &[T], k: usize) -> Vec<T> {
        let mut pool = items.to_vec();
        let mut out = Vec::new();
        for _ in 0..k {
            let i = self.range(0, pool.len() - 1);
            out.push(pool.swap_remove(i));
        }
        out
    }
}
