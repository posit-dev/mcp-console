//! Explain reductions to explicit filesystem requests. Native policy still owns enforcement.

use std::cmp::Reverse;
use std::path::{Path, PathBuf};

use serde_json::Value;

use super::Filesystem;
use crate::settings::sandbox::{
    inspect_path_identity, is_broad_write_root, normalize_permission_path,
};
use crate::settings::{SandboxSettings, host_temp_directories};

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Access {
    Read,
    Write,
    Deny,
}

/// Compare the configured name and the identity of its existing prefix. A
/// missing tail remains part of the path; absent siblings are distinct.
struct Names(Vec<PathBuf>);

impl Names {
    fn new(path: &Path) -> Self {
        let logical = normalize_permission_path(path);
        let resolved = inspect_path_identity(&logical)
            .ok()
            .filter(|p| p != &logical);
        Self(std::iter::once(logical).chain(resolved).collect())
    }

    fn distance_below(&self, parent: &Self) -> Option<usize> {
        self.0
            .iter()
            .filter_map(|path| {
                path.ancestors()
                    .position(|ancestor| parent.0.iter().any(|p| same_path(p, ancestor)))
            })
            .min()
    }
}

#[cfg(not(windows))]
fn same_path(left: &Path, right: &Path) -> bool {
    left == right
}

#[cfg(windows)]
fn same_path(left: &Path, right: &Path) -> bool {
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::Foundation::TRUE;
    use windows_sys::Win32::Globalization::{CSTR_EQUAL, CompareStringOrdinal};
    let left: Vec<_> = left.as_os_str().encode_wide().collect();
    let right: Vec<_> = right.as_os_str().encode_wide().collect();
    unsafe {
        CompareStringOrdinal(
            left.as_ptr(),
            left.len() as i32,
            right.as_ptr(),
            right.len() as i32,
            TRUE,
        ) == CSTR_EQUAL
    }
}

struct Rule {
    field: String,
    path: Names,
    access: Access,
}

pub(super) fn narrowed_fields(
    request: &Value,
    roots: &[PathBuf],
    workspace: &Path,
    ceiling: &Filesystem,
    settings: &SandboxSettings,
) -> Vec<String> {
    if ceiling.is_empty() {
        return Vec::new();
    }
    let mut rules = Vec::new();
    let mut add = |raw: &Path, access: Access, field: String| {
        let Ok(expanded) = crate::console_paths::expand_home(raw) else {
            return;
        };
        let path = workspace.join(&expanded);
        if access == Access::Write
            && !expanded.is_absolute()
            && is_broad_write_root(&path).unwrap_or(true)
        {
            return;
        }
        rules.push(Rule {
            field,
            access,
            path: Names::new(&path),
        });
    };
    for (field, access) in [
        ("read_only", Access::Read),
        ("read_write", Access::Write),
        ("deny", Access::Deny),
    ] {
        for (index, value) in request["filesystem"][field]
            .as_array()
            .into_iter()
            .flatten()
            .enumerate()
        {
            if let Some(path) = value.as_str() {
                add(
                    Path::new(path),
                    access,
                    format!("filesystem.{field}[{index}]"),
                );
            }
        }
    }
    for (index, path) in roots.iter().enumerate() {
        add(path, Access::Write, format!("--writable-root[{index}]"));
    }
    if request["profile"] == "workspace" && !is_broad_write_root(workspace).unwrap_or(true) {
        add(workspace, Access::Write, "profile".into());
        for name in [".git", ".agents", ".codex", ".aws", ".claude"] {
            add(&workspace.join(name), Access::Read, String::new());
        }
    }
    if request["tempdir"] == "read_write" {
        for path in host_temp_directories(settings).0 {
            add(&workspace.join(path), Access::Write, "tempdir".into());
        }
    }
    if rules.is_empty() && request.pointer("/tempdir/managed/parent").is_none() {
        return Vec::new();
    }
    let caps: Vec<_> = ceiling
        .deny
        .iter()
        .map(|p| (Names::new(Path::new(p)), Access::Deny))
        .chain(
            ceiling
                .deny_write
                .iter()
                .map(|p| (Names::new(Path::new(p)), Access::Read)),
        )
        .collect();
    let mut fields = Vec::new();
    for rule in &rules {
        if rule.field.is_empty() || rule.access == Access::Deny || fields.contains(&rule.field) {
            continue;
        }
        let narrowed = caps.iter().any(|(cap, ceiling_access)| {
            if *ceiling_access == Access::Read && rule.access == Access::Read {
                return false;
            }
            let overlap = if rule.path.distance_below(cap).is_some() {
                &rule.path
            } else if cap.distance_below(&rule.path).is_some() {
                cap
            } else {
                return false;
            };
            // The more specific ordinary entry wins, then deny, write, read
            // at equal paths. A narrower explicit reopening has its own field.
            let effective = rules
                .iter()
                .filter_map(|other| {
                    overlap
                        .distance_below(&other.path)
                        .map(|depth| (depth, Reverse(other.access)))
                })
                .min()
                .map(|(_, Reverse(access))| access);
            matches!(effective, Some(Access::Write))
                || (rule.access == Access::Read && effective == Some(Access::Read))
        });
        if narrowed {
            fields.push(rule.field.clone());
        }
    }
    if let Some(parent) = request
        .pointer("/tempdir/managed/parent")
        .and_then(Value::as_str)
        && let Ok(parent) = crate::console_paths::expand_home(Path::new(parent))
        && {
            let parent = Names::new(&parent);
            caps.iter()
                .any(|(cap, _)| parent.distance_below(cap).is_some())
        }
    {
        fields.push("tempdir.managed.parent".into());
    }
    fields
}
