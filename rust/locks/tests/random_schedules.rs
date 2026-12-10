//! Random schedules keep both invariants, ported from `tests/test_locks.py`. The
//! standard library has no random numbers, so the schedule comes from a small generator
//! with a fixed seed.

mod common;

use common::{assert_no_shared_paths, assert_no_wait_cycle, ticket, REPO};
use locks::manager::Locks;
use locks::model::TicketId;

const PATHS: [&str; 8] = [
    "a.py",
    "b.py",
    "c.py",
    "src/",
    "src/x.py",
    "src/y/z.py",
    "docs/",
    "docs/i.md",
];

#[test]
fn test_random_schedules_keep_both_invariants() {
    let mut yields = 0;
    for seed in 0..12 {
        let locks = Locks::new();
        let mut rng = Rng::new(seed);
        let ts: Vec<TicketId> = (0..5).map(|_| ticket(&locks, &[])).collect();
        for _ in 0..120 {
            let &t = rng.choose(&ts);
            let op = rng.next_f64();
            if op < 0.6 {
                let k = rng.range(1, 3);
                let files = rng.sample(&PATHS, k);
                let no_renames: [(&str, &str); 0] = [];
                let r = locks.widen(t, files, no_renames).unwrap();
                yields += r.yielded.len();
            } else if op < 0.8 {
                locks.may_start(t).unwrap();
            } else if op < 0.9 {
                locks.release(t).unwrap();
                locks.set_owned(t, Vec::<String>::new()).unwrap();
            } else {
                locks.sweep().unwrap();
            }
            assert_no_shared_paths(&locks, &ts);
            assert_no_wait_cycle(&locks, REPO);
        }
    }
    assert!(
        yields > 0,
        "no schedule reached a deadlock, so the yields went untested"
    );
}

/// A small deterministic generator (SplitMix64).
struct Rng(u64);

impl Rng {
    fn new(seed: u64) -> Self {
        Self(seed)
    }

    fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    /// Uniform in ``[0, 1)``.
    fn next_f64(&mut self) -> f64 {
        (self.next_u64() >> 11) as f64 / (1u64 << 53) as f64
    }

    /// Uniform in ``lo..=hi``.
    fn range(&mut self, lo: usize, hi: usize) -> usize {
        lo + (self.next_u64() % ((hi - lo + 1) as u64)) as usize
    }

    /// A random item of ``items``.
    fn choose<'a, T>(&mut self, items: &'a [T]) -> &'a T {
        &items[self.range(0, items.len() - 1)]
    }

    /// ``k`` distinct items of ``items``, in a random order.
    fn sample<'a, T>(&mut self, items: &'a [T], k: usize) -> Vec<&'a T> {
        let mut index: Vec<usize> = (0..items.len()).collect();
        let mut out = Vec::with_capacity(k);
        for n in (items.len() - k..items.len()).rev() {
            index.swap(n, self.range(0, n));
            out.push(&items[index[n]]);
        }
        out
    }
}
