//! Widening, ported from `tests/test_locks.py`.

mod common;

use common::{assert_no_shared_paths, sorted, ticket, waiters, widen, REPO};
use locks::manager::Locks;

#[test]
fn test_diff_touching_a_locked_file_pauses_the_ticket() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    assert!(locks.acquire(a, ["src/a.py"]).unwrap().ok());
    assert!(locks.acquire(b, ["src/b.py"]).unwrap().ok());
    let diff = ["src/b.py", "src/a.py", "tests/test_b.py"];
    let c = &locks.conflicts(b, diff).unwrap()[0];
    assert_eq!(
        (c.path.as_str(), c.held.as_str(), c.holder),
        ("src/a.py", "src/a.py", a)
    );
    assert_eq!(locks.held(b).unwrap(), ["src/b.py"]);
    let r = widen(&locks, b, &diff);
    assert!(!r.ok());
    assert_eq!(r.blockers(), vec![a]);
    let paths: Vec<&str> = r.conflicts.iter().map(|c| c.path.as_str()).collect();
    assert_eq!(paths, ["src/a.py"]);
    assert_eq!(r.held, ["src/b.py"], "nothing new taken; keeps what it had");
    assert_eq!(
        locks.held(a).unwrap(),
        ["src/a.py"],
        "the earlier holder wins"
    );
    assert_eq!(waiters(&locks, REPO), vec![(b, vec![a])]);
    assert_no_shared_paths(&locks, &[a, b]);
    locks.release(a).unwrap();
    let r = locks.may_start(b).unwrap();
    assert!(r.ok());
    assert_eq!(sorted(r.held), ["src/a.py", "src/b.py", "tests/test_b.py"]);
}

#[test]
fn test_two_unpredicted_tickets_first_to_widen_wins() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    assert!(locks.may_start(a).unwrap().ok() && locks.may_start(b).unwrap().ok());
    assert!(widen(&locks, b, &["app.py"]).ok());
    let r = widen(&locks, a, &["app.py", "util.py"]);
    assert!(r.blockers() == vec![b] && r.held.is_empty());
    assert_no_shared_paths(&locks, &[a, b]);
}

#[test]
fn test_renames_lock_both_paths() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    let r = locks
        .widen(
            a,
            std::iter::empty::<&str>(),
            [("old/name.py", "new/name.py")],
        )
        .unwrap();
    assert!(r.ok());
    assert_eq!(r.held, ["new/name.py", "old/name.py"]);
    assert_eq!(locks.held(a).unwrap(), ["new/name.py", "old/name.py"]);
    assert_eq!(
        locks.acquire(b, ["old/name.py"]).unwrap().blockers(),
        vec![a]
    );
}

#[test]
fn test_conflicts_is_read_only() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    locks.acquire(a, ["x.py"]).unwrap();
    let cs = locks.conflicts(b, ["x.py", "y.py"]).unwrap();
    assert_eq!(cs.len(), 1);
    assert_eq!(
        (cs[0].path.as_str(), cs[0].held.as_str(), cs[0].holder),
        ("x.py", "x.py", a)
    );
    assert!(locks.held(b).unwrap().is_empty());
    assert!(locks.owned_files(b).unwrap().is_empty());
}
