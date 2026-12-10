//! Waiting, releasing and sweeping.

mod common;

use common::{assert_no_shared_paths, ticket, NONE, REPO};
use locks::{LockError, Locks};

#[test]
fn test_overlapping_tickets_second_waits_until_first_releases() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let b = ticket(&lk);
    assert!(lk.acquire(a, ["src/a.py"]).unwrap().ok());
    let r = lk.acquire(b, ["src/a.py", "src/b.py"]).unwrap();
    assert!(!r.ok() && r.blockers() == [a]);
    assert!(r.held.is_empty()); // all or nothing: b.py was not taken either
    let waiters: Vec<u64> = lk
        .waiting(REPO)
        .unwrap()
        .iter()
        .map(|w| w.ticket_id)
        .collect();
    assert_eq!(waiters, [b]);
    assert_eq!(lk.owned(b).unwrap(), ["src/a.py", "src/b.py"]); // remembered
    assert_eq!(lk.release(a).unwrap(), 1);
    let r = lk.may_start(b).unwrap(); // no files passed: uses the wanted set
    assert!(r.ok() && r.held == ["src/a.py", "src/b.py"]);
    assert_no_shared_paths(&lk);
}

#[test]
fn test_released_safe_twice() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let b = ticket(&lk);
    assert!(lk.acquire(a, ["x.py"]).unwrap().ok());
    assert!(!lk.acquire(b, ["x.py"]).unwrap().ok());
    lk.close_ticket(a).unwrap();
    assert_eq!(lk.release(a).unwrap(), 1);
    assert_eq!(lk.release(a).unwrap(), 0);
    assert!(lk.may_start(b).unwrap().ok());
}

#[test]
fn test_stale_locks_of_closed_tickets_are_swept() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let c = ticket(&lk);
    let b = ticket(&lk);
    assert!(lk.acquire(a, ["x.py"]).unwrap().ok());
    assert!(lk.acquire(c, ["y.py"]).unwrap().ok());
    lk.close_ticket(a).unwrap(); // crash: closed, never released
    lk.close_ticket(c).unwrap();
    assert_eq!(lk.sweep(), 2);
    assert!(lk.all_locks().is_empty());
    assert_eq!(lk.sweep(), 0);
    // and acquire sweeps on its own, so a leak never blocks anyone
    let d = ticket(&lk);
    assert!(lk.acquire(d, ["z.py"]).unwrap().ok());
    lk.close_ticket(d).unwrap();
    assert!(lk.acquire(b, ["z.py"]).unwrap().ok());
}

#[test]
fn test_closed_ticket_cannot_acquire() {
    let lk = Locks::new();
    let a = ticket(&lk);
    lk.close_ticket(a).unwrap();
    let r = lk.widen(a, ["x.py"], &[]).unwrap();
    assert!(r.closed && !r.ok() && lk.all_locks().is_empty());
}

#[test]
fn test_other_repos_do_not_block() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let b = lk.add_ticket("me/other", NONE);
    assert!(lk.acquire(a, ["x.py"]).unwrap().ok());
    assert!(lk.acquire(b, ["x.py"]).unwrap().ok());
}

#[test]
fn test_case_insensitive() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let b = ticket(&lk);
    assert!(lk.acquire(a, ["Src/Login.PY"]).unwrap().ok());
    assert_eq!(lk.held(a).unwrap(), ["src/login.py"]);
    assert_eq!(lk.acquire(b, ["src/login.py"]).unwrap().blockers(), [a]);
}

#[test]
fn test_directory_lock_blocks_files_under_it() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let b = ticket(&lk);
    let c = ticket(&lk);
    assert!(lk.acquire(a, ["src/auth/"]).unwrap().ok());
    assert!(lk.acquire(a, ["src/auth/login.py"]).unwrap().ok()); // inside its own lock
    assert!(lk.acquire(b, ["src/authz.py"]).unwrap().ok());
    assert_eq!(lk.acquire(c, ["src/auth/x/y.py"]).unwrap().blockers(), [a]);
    assert_eq!(lk.acquire(c, ["src/"]).unwrap().blockers(), [a, b]);
    assert_no_shared_paths(&lk);
}

#[test]
fn test_unknown_ticket_is_an_error() {
    let lk = Locks::new();
    let a = ticket(&lk);
    assert_eq!(
        lk.acquire(a + 1, ["x.py"]),
        Err(LockError::UnknownTicket(a + 1))
    );
    assert_eq!(lk.release(99), Err(LockError::UnknownTicket(99)));
    assert_eq!(lk.held(99), Err(LockError::UnknownTicket(99)));
    assert_eq!(lk.narrow(99, ["x.py"]), Err(LockError::UnknownTicket(99)));
    assert_eq!(lk.close_ticket(99), Err(LockError::UnknownTicket(99)));
    assert!(ticket(&lk) > a); // ids only increase
}
