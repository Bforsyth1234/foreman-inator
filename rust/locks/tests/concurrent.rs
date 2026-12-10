//! Concurrent acquisition, ported from `tests/test_locks.py`: tickets in different
//! threads that share one manager never both hold one path.

mod common;

use std::sync::{Arc, Barrier, Mutex};
use std::thread;

use common::{assert_no_shared_paths, assert_send_sync, ticket};
use locks::manager::Locks;
use locks::model::TicketId;

const THREADS: usize = 8;

/// What ticket ``i`` asks for: everyone wants ``hot.py``; or half want ``src/`` and
/// the rest ``src/f<i>.py``.
fn want(contested: &str, i: usize) -> Vec<String> {
    if contested == "hot.py" {
        vec!["hot.py".to_string(), format!("own{i}.py")]
    } else if i.is_multiple_of(2) {
        vec!["src/".to_string()]
    } else {
        vec![format!("src/f{i}.py")]
    }
}

/// One round: the tickets race for their files, released together by a barrier and
/// sharing one manager. Returns the manager, the ticket ids and each ticket's outcome.
fn race(contested: &str) -> (Arc<Locks>, Vec<TicketId>, Vec<(TicketId, bool)>) {
    let locks = Arc::new(Locks::new());
    let ids: Vec<TicketId> = (0..THREADS).map(|_| ticket(&locks, &[])).collect();
    let barrier = Arc::new(Barrier::new(THREADS));
    let outcomes = Arc::new(Mutex::new(Vec::new()));
    let threads: Vec<_> = ids
        .iter()
        .zip(0..)
        .map(|(&id, i)| {
            let files = want(contested, i);
            let (locks, barrier, outcomes) = (
                Arc::clone(&locks),
                Arc::clone(&barrier),
                Arc::clone(&outcomes),
            );
            thread::spawn(move || {
                barrier.wait();
                let ok = locks.acquire(id, files).unwrap().ok();
                outcomes.lock().unwrap().push((id, ok));
            })
        })
        .collect();
    for t in threads {
        t.join().unwrap();
    }
    let outcomes = outcomes.lock().unwrap().clone();
    (locks, ids, outcomes)
}

#[test]
fn test_concurrent_acquire_one_winner() {
    for contested in ["hot.py", "dir"] {
        for _ in 0..50 {
            let (locks, ids, outcomes) = race(contested);
            assert_eq!(outcomes.len(), ids.len());
            let winners: Vec<TicketId> = outcomes
                .iter()
                .filter(|(_, ok)| *ok)
                .map(|(id, _)| *id)
                .collect();
            assert!(!winners.is_empty());
            assert_no_shared_paths(&locks, &ids);
            if contested == "hot.py" {
                assert_eq!(winners.len(), 1);
                for &id in &ids {
                    let expect = if id == winners[0] { 2 } else { 0 };
                    assert_eq!(locks.held(id).unwrap().len(), expect);
                }
            }
        }
    }
}

#[test]
fn a_manager_can_be_shared_between_threads() {
    assert_send_sync::<Locks>();
}
