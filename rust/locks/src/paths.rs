//! The path rules of `locks.py`. A lock key is a normalised, case-folded, repo-relative
//! POSIX path; a key ending in `/` is a directory lock.

use std::collections::BTreeSet;

/// The characters that make a path component a glob.
const GLOB_CHARS: &[char] = &['*', '?', '['];

/// A repo-relative POSIX path (`dir/` for a directory), or [`None`] if it is not one.
///
/// Leading `./` and `/` are stripped and `.` and `..` collapsed. Anything that escapes
/// the repo, points into `.git/`, starts with `~`, has a drive letter or a URL scheme is
/// rejected, as is the repo root itself. A trailing line reference (`:12`, `:12:3`,
/// `#L12`, `#L12-L20`, `#L12-20`) is dropped first.
pub fn normalise(path: &str) -> Option<String> {
    let trimmed = path.trim().replace('\\', "/");
    let p = strip_line_ref(&trimmed);
    if p.is_empty()
        || p.contains('\0')
        || p.contains("://")
        || p.starts_with('~')
        || has_drive_letter(p)
    {
        return None;
    }
    let is_dir = p.ends_with('/');
    let mut parts: Vec<&str> = Vec::new();
    for part in p.split('/') {
        match part {
            "" | "." => {}
            ".." => {
                parts.pop()?;
            }
            _ => parts.push(part),
        }
    }
    if parts
        .first()
        .is_none_or(|first| first.to_lowercase() == ".git")
    {
        return None;
    }
    let mut out = parts.join("/");
    if is_dir {
        out.push('/');
    }
    Some(out)
}

/// The stored lock key: a normalised path, lower-cased (Python case-folds it).
pub fn lock_key(path: &str) -> String {
    path.to_lowercase()
}

/// Is this lock key a directory lock?
pub fn is_dir(key: &str) -> bool {
    key.ends_with('/')
}

/// Do two lock keys cover a common file? Directories cover everything under them:
/// `src/auth/` does not block `src/authz.py`.
pub fn overlaps(a: &str, b: &str) -> bool {
    a == b || (is_dir(a) && b.starts_with(a)) || (is_dir(b) && a.starts_with(b))
}

/// Is ``key`` already inside one of the ticket's own locks?
pub fn covered(key: &str, held: impl IntoIterator<Item = impl AsRef<str>>) -> bool {
    held.into_iter().any(|h| {
        let h = h.as_ref();
        h == key || (is_dir(h) && key.starts_with(h))
    })
}

/// Reduce a glob to the directory before its first wildcard component (`src/**/*.py`
/// becomes `src/`). A path with no wildcard is returned as it is; a glob with no fixed
/// directory (`*.py`) gives [`None`]: no whole-repo locks.
pub fn deglob(path: &str) -> Option<String> {
    if !path.contains(GLOB_CHARS) {
        return Some(path.to_string());
    }
    let slashed = path.replace('\\', "/");
    let mut fixed: Vec<&str> = Vec::new();
    for part in slashed.split('/') {
        if part.contains(GLOB_CHARS) {
            break;
        }
        fixed.push(part);
    }
    let joined = fixed.join("/");
    let stem = joined.trim_matches('/');
    (!stem.is_empty()).then(|| format!("{stem}/"))
}

/// Normalise, de-glob and de-duplicate (case-insensitively, first spelling wins).
pub fn clean_paths(paths: impl IntoIterator<Item = impl AsRef<str>>) -> Vec<String> {
    let mut seen = BTreeSet::new();
    let mut out = Vec::new();
    for raw in paths {
        let Some(path) = deglob(raw.as_ref().trim()).as_deref().and_then(normalise) else {
            continue;
        };
        if seen.insert(lock_key(&path)) {
            out.push(path);
        }
    }
    out
}

/// ``path`` without its trailing line reference, if it has one.
fn strip_line_ref(p: &str) -> &str {
    for (i, _) in p.char_indices() {
        if is_line_ref(&p[i..]) {
            return &p[..i];
        }
    }
    p
}

/// ``:12``, ``:12:3``, ``#L12``, ``#L12-L20`` or ``#L12-20``, and nothing else.
fn is_line_ref(s: &str) -> bool {
    match s.strip_prefix(':') {
        Some(rest) => number_pair(rest, ':'),
        None => s.strip_prefix("#L").is_some_and(line_range),
    }
}

/// Is this ``C:/...``: a drive letter, a colon and a slash?
fn has_drive_letter(p: &str) -> bool {
    let bytes = p.as_bytes();
    bytes.len() > 2 && bytes[0].is_ascii_alphabetic() && &bytes[1..3] == b":/"
}

/// How many ASCII digits ``s`` starts with.
fn digits(s: &str) -> usize {
    s.bytes().take_while(u8::is_ascii_digit).count()
}

/// At least one digit, then optionally ``sep`` and at least one digit, and nothing else.
fn number_pair(s: &str, sep: char) -> bool {
    let n = digits(s);
    n > 0
        && s[n..]
            .strip_prefix(sep)
            .is_none_or(|tail| !tail.is_empty() && digits(tail) == tail.len())
}

/// ``12``, ``12-L20`` or ``12-20``: a line number, then optionally a range end.
fn line_range(s: &str) -> bool {
    let n = digits(s);
    if n == 0 {
        return false;
    }
    match s[n..].strip_prefix('-') {
        None => s.len() == n,
        Some(tail) => {
            let tail = tail.strip_prefix('L').unwrap_or(tail);
            !tail.is_empty() && digits(tail) == tail.len()
        }
    }
}
