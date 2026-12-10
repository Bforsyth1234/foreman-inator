//! Waiting and releasing, ported from `tests/test_locks.py`.

mod common;

use common::{assert_no_shared_paths, ticket, ticket_in, waiters, REPO};
use locks::manager::Locks;

#[test]
fn test_overlapping_tickets_second_waits_until_first_releases() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    assert!(locks.acquire(a, ["src/a.py"]).unwrap().ok());
    let r = locks.acquire(b, ["src/a.py", "src/b.py"]).unwrap();
    assert!(!r.ok() && r.blockers() == vec![a]);
    assert!(
        r.held.is_empty(),
        "all or nothing: b.py was not taken either"
    );
    assert_eq!(waiters(&locks, REPO), vec![(b, vec![a])]);
    assert_eq!(
        locks.owned_files(b).unwrap(),
        ["src/a.py", "src/b.py"],
        "the wanted set is remembered"
    );
    assert_eq!(locks.release(a).unwrap(), 1);
    let r = locks.may_start(b).unwrap();
    assert!(
        r.ok(),
        "the queue's check: no files passed, the wanted set is used"
    );
    assert_eq!(r.held, ["src/a.py", "src/b.py"]);
    assert_no_shared_paths(&locks, &[a, b]);
}

#[test]
fn test_stale_locks_of_closed_tickets_are_swept() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let c = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    assert!(locks.acquire(a, ["x.py"]).unwrap().ok());
    assert!(locks.acquire(c, ["y.py"]).unwrap().ok());
    locks.close_ticket(a).unwrap();
    locks.close_ticket(c).unwrap();
    assert_eq!(locks.sweep().unwrap(), 2);
    for id in [a, b, c] {
        assert!(locks.held(id).unwrap().is_empty());
    }
    assert_eq!(locks.sweep().unwrap(), 0);
    let d = ticket(&locks, &[]);
    assert!(locks.acquire(d, ["z.py"]).unwrap().ok());
    locks.close_ticket(d).unwrap();
    assert!(
        locks.acquire(b, ["z.py"]).unwrap().ok(),
        "acquire sweeps the closed ticket's leaked lock on its own"
    );
}

#[test]
fn test_closed_ticket_cannot_acquire() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    locks.close_ticket(a).unwrap();
    let r = common::widen(&locks, a, &["x.py"]);
    assert!(r.closed && !r.ok());
    assert!(r.held.is_empty());
}

#[test]
fn test_other_repos_do_not_block() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket_in(&locks, "me/other", &[]);
    assert!(locks.acquire(a, ["x.py"]).unwrap().ok());
    assert!(locks.acquire(b, ["x.py"]).unwrap().ok());
    assert_eq!(waiters(&locks, REPO), vec![]);
}

#[test]
fn test_case_insensitive() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    assert!(locks.acquire(a, ["Src/Login.PY"]).unwrap().ok());
    assert_eq!(locks.held(a).unwrap(), ["src/login.py"]);
    assert_eq!(
        locks.acquire(b, ["src/login.py"]).unwrap().blockers(),
        vec![a]
    );
}

#[test]
fn test_directory_lock_blocks_files_under_it() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    let c = ticket(&locks, &[]);
    assert!(locks.acquire(a, ["src/auth/"]).unwrap().ok());
    assert!(locks.acquire(a, ["src/auth/login.py"]).unwrap().ok());
    assert!(locks.acquire(b, ["src/authz.py"]).unwrap().ok());
    assert_eq!(
        locks.acquire(c, ["src/auth/x/y.py"]).unwrap().blockers(),
        vec![a]
    );
    assert_eq!(locks.acquire(c, ["src/"]).unwrap().blockers(), vec![a, b]);
    assert_no_shared_paths(&locks, &[a, b, c]);
}

#[test]
fn test_waiting_lists_each_blocked_path_and_the_lock_in_its_way() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    assert!(locks.acquire(a, ["src/"]).unwrap().ok());
    assert!(!locks.acquire(b, ["src/x.py", "y.py"]).unwrap().ok());
    let waiters = locks.waiting(REPO).unwrap();
    assert_eq!(waiters.len(), 1);
    let w = &waiters[0];
    assert_eq!((w.ticket_id, w.blockers.clone()), (b, vec![a]));
    let c = &w.conflicts[0];
    assert_eq!(
        (c.path.as_str(), c.held.as_str(), c.holder),
        ("src/x.py", "src/", a)
    );
    assert_eq!(w.conflicts.len(), 1, "y.py is free: it is not a conflict");
    assert!(locks.waiting("me/other").unwrap().is_empty());
    assert_eq!(locks.held(b).unwrap(), Vec::<String>::new(), "read-only");
}
