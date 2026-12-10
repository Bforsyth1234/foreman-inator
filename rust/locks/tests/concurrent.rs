//! Two tickets can never both hold one path, across real threads.

mod common;

use std::collections::BTreeSet;
use std::sync::{Arc, Barrier};
use std::thread;

use common::{assert_no_shared_paths, ticket};
use locks::Locks;

fn want(contested: &str, i: usize) -> Vec<String> {
    if contested == "hot.py" {
        return vec!["hot.py".into(), format!("own{i}.py")];
    }
    if i.is_multiple_of(2) {
        vec!["src/".into()]
    } else {
        vec![format!("src/f{i}.py")]
    }
}

/// 8 threads released together, sharing one `Locks`; returns each ticket's `ok()`.
fn run(contested: &'static str) -> (Arc<Locks>, Vec<(u64, bool)>) {
    let lk = Arc::new(Locks::new());
    let ids: Vec<u64> = (0..8).map(|_| ticket(&lk)).collect();
    let barrier = Arc::new(Barrier::new(ids.len()));
    let handles: Vec<_> = ids
        .iter()
        .enumerate()
        .map(|(i, &tid)| {
            let (lk, barrier) = (Arc::clone(&lk), Arc::clone(&barrier));
            thread::spawn(move || {
                barrier.wait();
                (tid, lk.acquire(tid, want(contested, i)).unwrap().ok())
            })
        })
        .collect();
    let results = handles.into_iter().map(|h| h.join().unwrap()).collect();
    (lk, results)
}

#[test]
fn test_concurrent_acquire_one_winner_hot_py() {
    for _ in 0..50 {
        let (lk, results) = run("hot.py");
        assert_eq!(results.len(), 8);
        assert_no_shared_paths(&lk);
        let winners: Vec<u64> = results.iter().filter(|r| r.1).map(|r| r.0).collect();
        assert_eq!(winners.len(), 1, "{results:?}");
        let holders: BTreeSet<u64> = lk.all_locks().into_iter().map(|r| r.2).collect();
        assert_eq!(holders, BTreeSet::from([winners[0]]));
    }
}

#[test]
fn test_concurrent_acquire_one_winner_dir() {
    for _ in 0..50 {
        let (lk, results) = run("dir");
        assert_eq!(results.len(), 8);
        assert!(results.iter().any(|r| r.1));
        assert_no_shared_paths(&lk);
    }
}

#[test]
fn test_locks_is_send_and_sync() {
    fn check<T: Send + Sync>() {}
    check::<Locks>();
}
