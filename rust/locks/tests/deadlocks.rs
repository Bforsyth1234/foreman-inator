//! Deadlocks: the youngest ticket on a wait-for cycle yields.

mod common;

use std::collections::BTreeSet;

use common::{assert_no_shared_paths, assert_no_wait_cycle, ticket, REPO};
use locks::Locks;

fn held_set(lk: &Locks, id: u64) -> BTreeSet<String> {
    lk.held(id).unwrap().into_iter().collect()
}

#[test]
fn test_paused_ticket_cannot_deadlock_with_its_blocker_younger_closes_cycle() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let b = ticket(&lk);
    assert!(lk.acquire(a, ["a.py"]).unwrap().ok() && lk.acquire(b, ["b.py"]).unwrap().ok());
    assert_eq!(lk.widen(a, ["b.py"], &[]).unwrap().blockers(), [b]); // A waits on B
    let r = lk.widen(b, ["a.py"], &[]).unwrap(); // a cycle; B is younger and yields
    assert_eq!(r.yielded, [b]);
    assert!(r.held.is_empty());
    assert_eq!(r.blockers(), [a]);
    assert_no_wait_cycle(&lk, REPO);
    assert!(lk.may_start(a).unwrap().ok()); // A (older) proceeds
    let want: BTreeSet<String> = ["a.py", "b.py"].map(String::from).into();
    assert_eq!(held_set(&lk, a), want);
    assert!(!lk.may_start(b).unwrap().ok());
    lk.release(a).unwrap();
    assert!(lk.may_start(b).unwrap().ok());
}

#[test]
fn test_paused_ticket_cannot_deadlock_older_closes_cycle() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let b = ticket(&lk);
    assert!(lk.acquire(a, ["a.py"]).unwrap().ok() && lk.acquire(b, ["b.py"]).unwrap().ok());
    assert_eq!(lk.widen(b, ["a.py"], &[]).unwrap().blockers(), [a]); // B waits on A
    let r = lk.widen(a, ["b.py"], &[]).unwrap(); // closes the cycle; B yields, A wins
    assert!(r.ok());
    assert_eq!(r.yielded, [b]);
    assert!(lk.held(b).unwrap().is_empty());
    assert_no_wait_cycle(&lk, REPO);
    assert_no_shared_paths(&lk);
}

#[test]
fn test_three_way_cycle_is_broken() {
    let lk = Locks::new();
    let (a, b, c) = (ticket(&lk), ticket(&lk), ticket(&lk));
    for (t, p) in [(a, "a.py"), (b, "b.py"), (c, "c.py")] {
        assert!(lk.acquire(t, [p]).unwrap().ok());
    }
    assert!(!lk.widen(a, ["b.py"], &[]).unwrap().ok()); // a -> b
    assert!(!lk.widen(b, ["c.py"], &[]).unwrap().ok()); // b -> c
    let r = lk.widen(c, ["a.py"], &[]).unwrap(); // c -> a closes a 3-cycle
    assert_eq!(r.yielded, [c]);
    assert_no_wait_cycle(&lk, REPO);
    assert!(lk.may_start(b).unwrap().ok()); // c.py is free now
    assert!(!lk.may_start(a).unwrap().ok()); // still waits on b: progress
}
