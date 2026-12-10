//! Narrowing, ported from `tests/test_locks.py`.

mod common;

use common::{assert_no_shared_paths, sorted, ticket, widen};
use locks::manager::Locks;

#[test]
fn test_narrow_keeps_only_the_pr_files_and_frees_the_rest() {
    let locks = Locks::new();
    let a = ticket(&locks, &["todo.md", "docs/releasing.md", "pyproject.toml"]);
    let b = ticket(&locks, &["todo.md"]);
    assert!(locks.may_start(a).unwrap().ok());
    assert!(!locks.may_start(b).unwrap().ok());
    let dropped = locks
        .narrow(a, ["docs/releasing.md", "tests/test_packaging.py"])
        .unwrap();
    assert_eq!(sorted(dropped), ["pyproject.toml", "todo.md"]);
    assert_eq!(
        locks.held(a).unwrap(),
        ["docs/releasing.md"],
        "never-held PR files are not taken"
    );
    assert_eq!(
        locks.owned_files(a).unwrap(),
        ["docs/releasing.md", "tests/test_packaging.py"]
    );
    assert!(locks.may_start(b).unwrap().ok());
    assert_no_shared_paths(&locks, &[a, b]);
}

#[test]
fn test_narrow_never_gives_up_a_file_the_pr_changes() {
    let locks = Locks::new();
    let a = ticket(&locks, &["src/", "todo.md"]);
    assert!(locks.may_start(a).unwrap().ok());
    assert_eq!(
        sorted(locks.narrow(a, ["src/app.py"]).unwrap()),
        ["src/", "todo.md"]
    );
    assert_eq!(locks.held(a).unwrap(), ["src/app.py"]);
    let b = ticket(&locks, &["src/app.py"]);
    let r = locks.may_start(b).unwrap();
    assert!(!r.ok() && r.blockers() == vec![a]);
}

#[test]
fn test_narrow_with_no_usable_files_changes_nothing() {
    for files in [vec![], vec!["../escape.py"]] {
        let locks = Locks::new();
        let a = ticket(&locks, &["todo.md"]);
        assert!(locks.may_start(a).unwrap().ok());
        assert!(locks.narrow(a, files.clone()).unwrap().is_empty());
        assert_eq!(locks.held(a).unwrap(), ["todo.md"]);
        assert_eq!(locks.owned_files(a).unwrap(), ["todo.md"]);
    }
}

#[test]
fn test_a_kickback_after_narrowing_widens_again() {
    let locks = Locks::new();
    let a = ticket(&locks, &["todo.md", "a.py"]);
    assert!(locks.may_start(a).unwrap().ok());
    locks.narrow(a, ["a.py"]).unwrap();
    let r = widen(&locks, a, &["a.py", "todo.md"]);
    assert!(r.ok(), "the next attempt edits todo.md after all");
    assert_eq!(sorted(locks.held(a).unwrap()), ["a.py", "todo.md"]);
}
