//! The path rules, ported from the normalisation tests of `tests/test_locks.py`.

use locks::paths::{clean_paths, covered, deglob, is_dir, lock_key, normalise, overlaps};

#[test]
fn test_normalise() {
    let cases = [
        ("src/a.py", Some("src/a.py")),
        ("./src/a.py", Some("src/a.py")),
        ("/src/a.py", Some("src/a.py")),
        ("././src//a.py", Some("src/a.py")),
        ("src/x/../a.py", Some("src/a.py")),
        ("src\\win\\a.py", Some("src/win/a.py")),
        ("src/a.py:42", Some("src/a.py")),
        ("src/a.py:42:7", Some("src/a.py")),
        ("src/a.py#L10-L20", Some("src/a.py")),
        ("src/auth/", Some("src/auth/")),
        ("./src/auth/./", Some("src/auth/")),
        ("../etc/passwd", None),
        ("src/../../x.py", None),
        (".git/config", None),
        ("~/secrets.toml", None),
        ("C:/x/a.py", None),
        ("https://example.com/a.py", None),
        ("", None),
        (".", None),
        ("/", None),
    ];
    for (raw, want) in cases {
        assert_eq!(normalise(raw).as_deref(), want, "normalise({raw:?})");
    }
}

#[test]
fn test_line_references_are_stripped_by_hand() {
    for suffix in [":12", ":12:3", "#L12", "#L12-L20", "#L12-20"] {
        assert_eq!(
            normalise(&format!("src/a.py{suffix}")).as_deref(),
            Some("src/a.py"),
            "suffix {suffix}"
        );
    }
    assert_eq!(normalise("src/a.py:12 ").as_deref(), Some("src/a.py"));
    assert_eq!(normalise("src/a.py:v12").as_deref(), Some("src/a.py:v12"));
    assert_eq!(normalise(".GIT/config"), None);
    assert_eq!(normalise("a/.."), None);
    assert_eq!(normalise("src/a.py\0").map(|_| ()), None);
}

#[test]
fn test_clean_paths_dedupes_case_insensitively_and_reduces_globs() {
    let got = clean_paths([
        "Src/A.py",
        "src/a.py",
        "./src/a.py",
        "src/**/*.py",
        "*.md",
        "lib/*",
    ]);
    assert_eq!(got, ["Src/A.py", "src/", "lib/"]);
}

#[test]
fn test_overlaps_directory_rule() {
    assert!(overlaps("src/auth/", "src/auth/login.py"));
    assert!(overlaps("src/auth/login.py", "src/auth/"));
    assert!(overlaps("src/", "src/auth/"));
    assert!(!overlaps("src/auth/", "src/authz.py"));
    assert!(!overlaps("src/a.py", "src/a.pyi"));
}

#[test]
fn test_deglob_reduces_a_glob_to_its_fixed_directory() {
    assert_eq!(deglob("src/a.py").as_deref(), Some("src/a.py"));
    assert_eq!(deglob("src/**/*.py").as_deref(), Some("src/"));
    assert_eq!(deglob("src\\**\\*.py").as_deref(), Some("src/"));
    assert_eq!(deglob("docs/guide?.md").as_deref(), Some("docs/"));
    assert_eq!(deglob("/*.py"), None);
    assert_eq!(deglob("*.md"), None);
    assert_eq!(deglob("[a-z]/x.py"), None);
    assert_eq!(deglob("**/x.py"), None);
}

#[test]
fn test_lock_key_is_dir_and_covered() {
    assert_eq!(lock_key("Src/A.py"), "src/a.py");
    assert!(is_dir("src/"));
    assert!(!is_dir("src"));
    assert!(covered("src/a.py", ["src/"]));
    assert!(covered("src/a.py", ["src/a.py"]));
    assert!(!covered("src/", ["src/a.py"]));
    assert!(!covered("src/authz.py", ["src/auth/"]));
    assert!(!covered("src/a.py", Vec::<String>::new()));
}
