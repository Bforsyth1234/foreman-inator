//! Deadlocks, ported from `tests/test_locks.py`: a waiting ticket keeps its locks, so
//! two tickets can wait on each other; the youngest on the cycle yields.

mod common;

use common::{assert_no_shared_paths, assert_no_wait_cycle, sorted, ticket, widen, REPO};
use locks::manager::Locks;
use locks::model::TicketId;

#[test]
fn test_paused_ticket_cannot_deadlock_with_its_blocker_younger_closes_cycle() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    assert!(locks.acquire(a, ["a.py"]).unwrap().ok() && locks.acquire(b, ["b.py"]).unwrap().ok());
    assert_eq!(
        widen(&locks, a, &["b.py"]).blockers(),
        vec![b],
        "A waits on B"
    );
    let r = widen(&locks, b, &["a.py"]);
    assert!(r.yielded == vec![b] && r.held.is_empty() && r.blockers() == vec![a]);
    assert_no_wait_cycle(&locks, REPO);
    assert!(locks.may_start(a).unwrap().ok(), "A (older) proceeds");
    assert_eq!(sorted(locks.held(a).unwrap()), ["a.py", "b.py"]);
    assert!(!locks.may_start(b).unwrap().ok());
    locks.release(a).unwrap();
    assert!(locks.may_start(b).unwrap().ok());
    assert_eq!(sorted(locks.held(b).unwrap()), ["a.py", "b.py"]);
}

#[test]
fn test_paused_ticket_cannot_deadlock_older_closes_cycle() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    assert!(locks.acquire(a, ["a.py"]).unwrap().ok() && locks.acquire(b, ["b.py"]).unwrap().ok());
    assert_eq!(
        widen(&locks, b, &["a.py"]).blockers(),
        vec![a],
        "B waits on A"
    );
    let r = widen(&locks, a, &["b.py"]);
    assert!(
        r.ok() && r.yielded == vec![b],
        "the youngest (B) yields, A wins now"
    );
    assert!(locks.held(b).unwrap().is_empty());
    assert_no_wait_cycle(&locks, REPO);
    assert_no_shared_paths(&locks, &[a, b]);
}

#[test]
fn test_three_way_cycle_is_broken() {
    let locks = Locks::new();
    let ids: [TicketId; 3] = [
        ticket(&locks, &[]),
        ticket(&locks, &[]),
        ticket(&locks, &[]),
    ];
    for (&t, path) in ids.iter().zip(["a.py", "b.py", "c.py"]) {
        assert!(locks.acquire(t, [path]).unwrap().ok());
    }
    let [a, b, c] = ids;
    assert!(!widen(&locks, a, &["b.py"]).ok(), "a -> b");
    assert!(!widen(&locks, b, &["c.py"]).ok(), "b -> c");
    let r = widen(&locks, c, &["a.py"]);
    assert_eq!(r.yielded, vec![c], "c -> a closes a 3-cycle; c is youngest");
    assert!(r.held.is_empty());
    assert_no_wait_cycle(&locks, REPO);
    assert!(locks.may_start(b).unwrap().ok(), "c.py is free now");
    assert!(
        !locks.may_start(a).unwrap().ok(),
        "still waits on b, which is not waiting"
    );
    assert_no_shared_paths(&locks, &ids);
}
