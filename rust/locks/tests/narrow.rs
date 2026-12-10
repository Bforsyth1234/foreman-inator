//! Narrowing to a published PR's changed files.

mod common;

use std::collections::BTreeSet;

use common::{assert_no_shared_paths, REPO};
use locks::Locks;

fn set(items: &[&str]) -> BTreeSet<String> {
    items.iter().map(|s| s.to_string()).collect()
}

fn held_set(lk: &Locks, id: u64) -> BTreeSet<String> {
    lk.held(id).unwrap().into_iter().collect()
}

#[test]
fn test_narrow_keeps_only_the_pr_files_and_frees_the_rest() {
    let lk = Locks::new();
    let a = lk.add_ticket(REPO, ["todo.md", "docs/releasing.md", "pyproject.toml"]);
    let b = lk.add_ticket(REPO, ["todo.md"]);
    assert!(lk.may_start(a).unwrap().ok());
    assert!(!lk.may_start(b).unwrap().ok());
    let dropped = lk
        .narrow(a, ["docs/releasing.md", "tests/test_packaging.py"])
        .unwrap();
    let dropped: BTreeSet<String> = dropped.into_iter().collect();
    assert_eq!(dropped, set(&["todo.md", "pyproject.toml"]));
    // never-held PR files are not taken
    assert_eq!(held_set(&lk, a), set(&["docs/releasing.md"]));
    assert_eq!(
        lk.owned(a).unwrap(),
        ["docs/releasing.md", "tests/test_packaging.py"]
    );
    assert!(lk.may_start(b).unwrap().ok());
    assert_no_shared_paths(&lk);
}

#[test]
fn test_narrow_never_gives_up_a_file_the_pr_changes() {
    let lk = Locks::new();
    let a = lk.add_ticket(REPO, ["src/", "todo.md"]);
    assert!(lk.may_start(a).unwrap().ok());
    lk.narrow(a, ["src/app.py"]).unwrap();
    let b = lk.add_ticket(REPO, ["src/app.py"]);
    let r = lk.may_start(b).unwrap();
    assert!(!r.ok());
    assert_eq!(r.blockers(), [a]);
}

#[test]
fn test_narrow_with_no_usable_files_changes_nothing() {
    let cases: [&[&str]; 2] = [&[], &["../escape.py"]];
    for files in cases {
        let lk = Locks::new();
        let a = lk.add_ticket(REPO, ["todo.md"]);
        assert!(lk.may_start(a).unwrap().ok());
        assert!(lk.narrow(a, files).unwrap().is_empty());
        assert_eq!(lk.held(a).unwrap(), ["todo.md"]);
    }
}

#[test]
fn test_a_kickback_after_narrowing_widens_again() {
    let lk = Locks::new();
    let a = lk.add_ticket(REPO, ["todo.md", "a.py"]);
    assert!(lk.may_start(a).unwrap().ok());
    lk.narrow(a, ["a.py"]).unwrap();
    // the next attempt edits todo.md after all
    let r = lk.widen(a, ["a.py", "todo.md"], &[]).unwrap();
    assert!(r.ok());
    assert_eq!(held_set(&lk, a), set(&["a.py", "todo.md"]));
}
