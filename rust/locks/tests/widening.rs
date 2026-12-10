//! Widening after an attempt, renames and the read-only conflict check.

mod common;

use std::collections::BTreeSet;

use common::{assert_no_shared_paths, ticket, NONE, REPO};
use locks::Locks;

#[test]
fn test_diff_touching_a_locked_file_pauses_the_ticket() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let b = ticket(&lk);
    // predict_files("Fix `src/a.py`", "") and ("Fix `src/b.py`", "")
    assert!(lk.acquire(a, ["src/a.py"]).unwrap().ok());
    assert!(lk.acquire(b, ["src/b.py"]).unwrap().ok());
    let diff = ["src/b.py", "src/a.py", "tests/test_b.py"];
    assert_eq!(lk.conflicts(b, diff).unwrap()[0].holder, a); // read-only check
    assert_eq!(lk.held(b).unwrap(), ["src/b.py"]);
    let r = lk.widen(b, diff, &[]).unwrap();
    assert!(!r.ok());
    assert_eq!(r.blockers(), [a]);
    let paths: Vec<&str> = r.conflicts.iter().map(|c| c.path.as_str()).collect();
    assert_eq!(paths, ["src/a.py"]);
    assert_eq!(r.held, ["src/b.py"]); // nothing new taken; keeps what it had
    assert_eq!(lk.held(a).unwrap(), ["src/a.py"]); // the earlier holder wins
    let waiters: Vec<(u64, Vec<u64>)> = lk
        .waiting(REPO)
        .unwrap()
        .into_iter()
        .map(|w| (w.ticket_id, w.blockers))
        .collect();
    assert_eq!(waiters, [(b, vec![a])]);
    assert_no_shared_paths(&lk);
    lk.release(a).unwrap();
    let r = lk.may_start(b).unwrap();
    let held: BTreeSet<&str> = r.held.iter().map(String::as_str).collect();
    assert!(r.ok());
    assert_eq!(
        held,
        BTreeSet::from(["src/a.py", "src/b.py", "tests/test_b.py"])
    );
}

#[test]
fn test_two_unpredicted_tickets_first_to_widen_wins() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let b = ticket(&lk);
    // nothing predicted, nothing held
    assert!(lk.may_start(a).unwrap().ok() && lk.may_start(b).unwrap().ok());
    assert!(lk.widen(b, ["app.py"], &[]).unwrap().ok());
    let r = lk.widen(a, ["app.py", "util.py"], &[]).unwrap();
    assert!(r.blockers() == [b] && r.held.is_empty());
    assert_no_shared_paths(&lk);
}

#[test]
fn test_renames_lock_both_paths() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let b = ticket(&lk);
    let r = lk
        .widen(a, NONE, &[("old/name.py", "new/name.py")])
        .unwrap();
    assert!(r.ok());
    assert_eq!(lk.held(a).unwrap(), ["new/name.py", "old/name.py"]);
    assert_eq!(lk.acquire(b, ["old/name.py"]).unwrap().blockers(), [a]);
}

#[test]
fn test_conflicts_is_read_only() {
    let lk = Locks::new();
    let a = ticket(&lk);
    let b = ticket(&lk);
    lk.acquire(a, ["x.py"]).unwrap();
    assert!(!lk.conflicts(b, ["x.py", "y.py"]).unwrap().is_empty());
    assert!(lk.held(b).unwrap().is_empty() && lk.owned(b).unwrap().is_empty());
}
