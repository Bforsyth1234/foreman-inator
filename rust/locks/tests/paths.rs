//! Path rules: `test_normalise`, `test_clean_paths_...`, `test_overlaps_directory_rule`.

use locks::{clean_paths, covered, deglob, normalise, overlaps};

#[test]
fn test_normalise() {
    let cases: [(&str, Option<&str>); 20] = [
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
fn test_normalise_more_line_refs() {
    assert_eq!(normalise("src/a.py#L12").as_deref(), Some("src/a.py"));
    assert_eq!(normalise("src/a.py#L12-20").as_deref(), Some("src/a.py"));
    assert_eq!(normalise(" src/a.py:12 ").as_deref(), Some("src/a.py"));
    assert_eq!(normalise("src/v1.2").as_deref(), Some("src/v1.2"));
    assert_eq!(normalise(".GIT/config"), None);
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
fn test_deglob() {
    assert_eq!(deglob("src/a.py").as_deref(), Some("src/a.py"));
    assert_eq!(deglob("src/**/*.py").as_deref(), Some("src/"));
    assert_eq!(deglob("src\\x\\*.py").as_deref(), Some("src/x/"));
    assert_eq!(deglob("*.py"), None);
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
fn test_covered() {
    assert!(covered("src/a.py", &["src/"]));
    assert!(covered("src/a.py", &["src/a.py"]));
    assert!(!covered("src/", &["src/a.py"]));
    assert!(!covered("x.py", &[] as &[&str]));
}
