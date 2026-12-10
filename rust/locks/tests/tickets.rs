//! Tickets: registering, closing and re-aiming them, and what an unknown id gets.

mod common;

use common::{ticket, ticket_in, REPO};
use locks::manager::Locks;
use locks::model::{Error, TicketId};

#[test]
fn test_ticket_ids_only_increase() {
    let locks = Locks::new();
    let first = ticket(&locks, &[]);
    let second = ticket(&locks, &[]);
    locks.close_ticket(second).unwrap();
    let third = ticket_in(&locks, "me/other", &[]);
    assert!(second > first && third > second);
}

#[test]
fn test_an_unknown_ticket_id_is_an_error() {
    let locks = Locks::new();
    let stranger: TicketId = 99;
    let unknown = Some(Error::UnknownTicket(stranger));
    assert_eq!(locks.acquire(stranger, ["x.py"]).err(), unknown);
    assert_eq!(locks.may_start(stranger).err(), unknown);
    let no_renames: [(&str, &str); 0] = [];
    assert_eq!(locks.widen(stranger, ["x.py"], no_renames).err(), unknown);
    assert_eq!(locks.narrow(stranger, ["x.py"]).err(), unknown);
    assert_eq!(locks.release(stranger).err(), unknown);
    assert_eq!(locks.held(stranger).err(), unknown);
    assert_eq!(locks.conflicts(stranger, ["x.py"]).err(), unknown);
    assert_eq!(locks.owned_files(stranger).err(), unknown);
    assert_eq!(locks.close_ticket(stranger).err(), unknown);
    assert_eq!(
        locks.set_owned(stranger, Vec::<String>::new()).err(),
        unknown
    );
    assert_eq!(locks.waiting(REPO), Ok(vec![]));
    assert_eq!(locks.sweep(), Ok(0));
    assert_eq!(Error::UnknownTicket(stranger).to_string(), "no ticket 99");
}

#[test]
fn test_paths_may_be_owned_strings_and_are_cleaned_on_the_way_in() {
    let locks = Locks::new();
    let owned = vec![
        "Src/A.py".to_string(),
        "b/../x.py".to_string(),
        "*.md".to_string(),
    ];
    let a = locks.add_ticket(REPO, owned).unwrap();
    assert_eq!(locks.owned_files(a).unwrap(), ["Src/A.py", "x.py"]);
    locks.set_owned(a, vec!["docs/".to_string()]).unwrap();
    assert_eq!(locks.owned_files(a).unwrap(), ["docs/"]);
    let r = locks.acquire(a, vec![format!("Src/a.PY")]).unwrap();
    assert!(r.ok());
    assert_eq!(r.held, ["docs/", "src/a.py"]);
    let renames = vec![("old.py".to_string(), "new.py".to_string())];
    let r = locks.widen(a, Vec::<String>::new(), renames).unwrap();
    assert!(r.ok());
    assert_eq!(r.held, ["docs/", "new.py", "old.py", "src/a.py"]);
}

#[test]
fn test_release_is_safe_twice() {
    let locks = Locks::new();
    let a = ticket(&locks, &[]);
    let b = ticket(&locks, &[]);
    assert!(locks.acquire(a, ["x.py"]).unwrap().ok());
    assert!(!locks.acquire(b, ["x.py"]).unwrap().ok());
    assert_eq!(locks.release(a).unwrap(), 1);
    assert_eq!(locks.release(a).unwrap(), 0);
    assert!(locks.may_start(b).unwrap().ok());
}
