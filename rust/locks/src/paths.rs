//! Path rules: normalisation, lock keys, the directory rule, globs.

use std::collections::HashSet;

const GLOB_CHARS: [char; 3] = ['*', '?', '['];

fn has_glob(s: &str) -> bool {
    s.contains(GLOB_CHARS)
}

/// The length of the run of ASCII digits that ends `s`.
fn trailing_digits(s: &str) -> usize {
    s.bytes().rev().take_while(u8::is_ascii_digit).count()
}

/// The start of a trailing line reference (`:12`, `:12:3`, `#L12`, `#L12-L20`,
/// `#L12-20`), as the Python regex `(?::\d+(?::\d+)?|#L\d+(?:-L?\d+)?)$` finds it.
fn line_ref_start(p: &str) -> Option<usize> {
    let n = trailing_digits(p);
    if n == 0 {
        return None;
    }
    let head = &p[..p.len() - n];
    if let Some(before) = head.strip_suffix(':') {
        // `:N`, or `:M:N` when another `:digits` comes first (leftmost match wins).
        let m = trailing_digits(before);
        if m > 0 && before[..before.len() - m].ends_with(':') {
            return Some(before.len() - m - 1);
        }
        return Some(before.len());
    }
    if let Some(before) = head.strip_suffix("#L") {
        return Some(before.len());
    }
    let dash = head.strip_suffix("-L").or_else(|| head.strip_suffix('-'))?;
    let m = trailing_digits(dash);
    if m == 0 {
        return None;
    }
    let start = dash[..dash.len() - m].strip_suffix("#L")?;
    Some(start.len())
}

fn strip_line_ref(p: &str) -> &str {
    match line_ref_start(p) {
        Some(i) => &p[..i],
        None => p,
    }
}

fn has_drive_letter(p: &str) -> bool {
    let b = p.as_bytes();
    b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && b[2] == b'/'
}

/// A repo-relative POSIX path (`dir/` for a directory), or `None` if it is not one.
pub fn normalise(path: &str) -> Option<String> {
    let replaced = path.trim().replace('\\', "/");
    let p = strip_line_ref(&replaced);
    if p.is_empty()
        || p.contains('\0')
        || p.contains("://")
        || p.starts_with('~')
        || has_drive_letter(p)
    {
        return None;
    }
    let dir = p.ends_with('/');
    let mut parts: Vec<&str> = Vec::new();
    for part in p.split('/') {
        match part {
            "" | "." => {}
            ".." => {
                parts.pop()?; // escapes the repo
            }
            _ => parts.push(part),
        }
    }
    let first = parts.first()?;
    if first.to_lowercase() == ".git" {
        return None;
    }
    let mut out = parts.join("/");
    if dir {
        out.push('/');
    }
    Some(out)
}

/// The stored lock key: a normalised path, lowercased.
pub fn lock_key(path: &str) -> String {
    path.to_lowercase()
}

/// Is this lock key a directory lock?
pub fn is_dir(key: &str) -> bool {
    key.ends_with('/')
}

/// Do two lock keys cover a common file? Directories cover everything under them.
pub fn overlaps(a: &str, b: &str) -> bool {
    a == b || (is_dir(a) && b.starts_with(a)) || (is_dir(b) && a.starts_with(b))
}

/// Is `key` already inside one of `held`?
pub fn covered<S: AsRef<str>>(key: &str, held: &[S]) -> bool {
    held.iter().any(|h| {
        let h = h.as_ref();
        h == key || (is_dir(h) && key.starts_with(h))
    })
}

/// Reduce a glob to the directory before its first wildcard component.
pub fn deglob(path: &str) -> Option<String> {
    if !has_glob(path) {
        return Some(path.to_string());
    }
    let replaced = path.replace('\\', "/");
    let fixed: Vec<&str> = replaced
        .split('/')
        .take_while(|part| !has_glob(part))
        .collect();
    let stem = fixed.join("/");
    let stem = stem.trim_matches('/');
    if stem.is_empty() {
        None
    } else {
        Some(format!("{stem}/"))
    }
}

/// Normalise, de-glob and de-duplicate (case-insensitively, first spelling wins).
pub fn clean_paths<I, S>(paths: I) -> Vec<String>
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for raw in paths {
        let Some(g) = deglob(raw.as_ref().trim()) else {
            continue;
        };
        if g.is_empty() {
            continue;
        }
        if let Some(n) = normalise(&g) {
            if seen.insert(lock_key(&n)) {
                out.push(n);
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn line_refs() {
        assert_eq!(strip_line_ref("a.py:12"), "a.py");
        assert_eq!(strip_line_ref("a.py:12:3"), "a.py");
        assert_eq!(strip_line_ref("a.py:1:2:3"), "a.py:1");
        assert_eq!(strip_line_ref("a.py#L12"), "a.py");
        assert_eq!(strip_line_ref("a.py#L12-L20"), "a.py");
        assert_eq!(strip_line_ref("a.py#L12-20"), "a.py");
        assert_eq!(strip_line_ref("a.py#L1:2"), "a.py#L1");
        assert_eq!(strip_line_ref("a.py-12"), "a.py-12");
        assert_eq!(strip_line_ref("v12"), "v12");
    }
}
