//! Random schedules keep both invariants: no shared paths, no wait cycle.

mod common;

use common::{assert_no_shared_paths, assert_no_wait_cycle, ticket, Rng, NONE, REPO};
use locks::Locks;

#[test]
fn test_random_schedules_keep_both_invariants() {
    let paths = [
        "a.py",
        "b.py",
        "c.py",
        "src/",
        "src/x.py",
        "src/y/z.py",
        "docs/",
        "docs/i.md",
    ];
    for seed in 0..12u64 {
        let lk = Locks::new();
        let mut rng = Rng::new(seed);
        let ts: Vec<u64> = (0..5).map(|_| ticket(&lk)).collect();
        for _ in 0..120 {
            let t = rng.choice(&ts);
            let op = rng.random();
            if op < 0.6 {
                let k = rng.range(1, 3);
                lk.widen(t, rng.sample(&paths, k), &[]).unwrap();
            } else if op < 0.8 {
                lk.may_start(t).unwrap();
            } else if op < 0.9 {
                lk.release(t).unwrap();
                lk.set_owned(t, NONE).unwrap(); // a fresh ticket in its place
            } else {
                lk.sweep();
            }
            assert_no_shared_paths(&lk);
            assert_no_wait_cycle(&lk, REPO);
        }
    }
}
