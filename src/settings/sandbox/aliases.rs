//! Explicit directory aliases are shorthand for a target selected at capture.
//! Keep native restriction precedence; reject ambiguous spellings instead of
//! translating restrictions or discovering relationships between aliases.

use std::path::{Component, Path, PathBuf};

use serde_json::{Value, json};

use super::{RELATIVE_WRITE_ROOT, SandboxSettings, is_broad_write_root, normalize_permission_path};

pub(super) const CAPTURED_ALIAS: &str = "_console_captured_write_alias";

/// Called only for user configuration and CLI grants, before generated cache
/// permissions or client inheritance. Replacements reuse the captured entries.
pub(crate) fn capture_writable_aliases(
    settings: &mut SandboxSettings,
    roots: Vec<PathBuf>,
    workspace: &Path,
) -> Result<(), String> {
    if !roots.is_empty() {
        let filesystem = settings
            .entry("filesystem")
            .or_insert_with(|| json!({"kind": "restricted", "entries": []}));
        let entries = filesystem["entries"]
            .as_array_mut()
            .expect("configured filesystem entries");
        for root in roots {
            let path = root
                .to_str()
                .ok_or_else(|| format!("writable root '{}' is not valid UTF-8", root.display()))?;
            entries.push(json!({"path": {"type": "path", "path": path}, "access": "write"}));
        }
    }
    if let Some(entries) = settings
        .get_mut("filesystem")
        .and_then(|filesystem| filesystem.get_mut("entries"))
        .and_then(Value::as_array_mut)
    {
        for entry in entries {
            if entry["access"] != "write" || entry[CAPTURED_ALIAS] == true {
                continue;
            }
            let Some(path) = entry.pointer("/path/path").and_then(Value::as_str) else {
                continue;
            };
            let expanded = crate::console_paths::expand_permission_home(Path::new(path))?;
            let absolute = permission_path(workspace, &expanded)?;
            if !has_alias(&absolute)? && !has_alias(&normalize_permission_path(&absolute))? {
                continue;
            }
            reject_parent_traversal(&absolute)?;
            let target = absolute
                .canonicalize()
                .map_err(|error| format!("cannot resolve writable alias '{path}': {error}"))?;
            if !target.is_dir() {
                return Err(format!(
                    "writable alias '{path}' must name an existing directory"
                ));
            }
            let relative = !expanded.is_absolute();
            if relative && is_broad_write_root(&target)? {
                // Leave the declared path for the existing launch guard and its
                // warning; capture must not turn a relative grant into authority.
                continue;
            }
            entry["path"]["path"] = target
                .to_str()
                .ok_or("writable alias target must be UTF-8")?
                .into();
            entry[CAPTURED_ALIAS] = true.into();
            if relative {
                entry[RELATIVE_WRITE_ROOT] = true.into();
            }
        }
    }
    validate(settings, workspace)
}

/// Validate again after inheritance and before each native launch. A captured
/// pathname is not an inode handle; native setup still requires stable names.
pub(super) fn validate(settings: &SandboxSettings, workspace: &Path) -> Result<(), String> {
    let Some(entries) = settings
        .get("filesystem")
        .and_then(|filesystem| filesystem.get("entries"))
        .and_then(Value::as_array)
    else {
        return Ok(());
    };
    if !entries.iter().any(|entry| entry[CAPTURED_ALIAS] == true) {
        return Ok(());
    }
    // Check targets first so a replaced target cannot be mistaken for an
    // unsupported restriction beneath it.
    for entry in entries.iter().filter(|entry| entry[CAPTURED_ALIAS] == true) {
        let path = Path::new(entry["path"]["path"].as_str().expect("captured target"));
        if has_alias(path)? || !path.is_dir() {
            return Err(format!(
                "captured writable target '{}' must remain a directory without symlinks; restart Console to capture new grants",
                path.display()
            ));
        }
    }
    for entry in entries {
        if !matches!(entry["access"].as_str(), Some("read" | "deny")) {
            continue;
        }
        let Some(path) = entry.pointer("/path/path").and_then(Value::as_str) else {
            continue;
        };
        let absolute = permission_path(workspace, Path::new(path))?;
        reject_parent_traversal(&absolute)?;
        if has_alias(&absolute)? {
            return Err(format!(
                "restriction '{path}' must use a target path without symlinks when the policy contains a writable alias"
            ));
        }
    }
    Ok(())
}

fn reject_parent_traversal(path: &Path) -> Result<(), String> {
    if path.components().any(|part| part == Component::ParentDir) {
        return Err(format!(
            "path '{}' contains parent traversal ('..'); use a direct target path with writable aliases",
            path.display()
        ));
    }
    Ok(())
}

fn permission_path(workspace: &Path, path: &Path) -> Result<PathBuf, String> {
    crate::console_paths::absolute_preserving_parents(workspace, path).map_err(|error| {
        format!(
            "cannot resolve permission path '{}': {error}",
            path.display()
        )
    })
}

fn has_alias(path: &Path) -> Result<bool, String> {
    // lstat("link/") follows the final link. Component paths discard trailing
    // separators and '.' without erasing '..' before it can be rejected.
    let prefixes: Vec<_> = path.components().as_path().ancestors().collect();
    for prefix in prefixes.into_iter().rev() {
        match std::fs::symlink_metadata(prefix) {
            Ok(metadata) if metadata.is_symlink() => {
                // These native macOS aliases already have backend support.
                if cfg!(target_os = "macos")
                    && matches!(prefix.to_str(), Some("/tmp" | "/var" | "/etc"))
                {
                    continue;
                }
                return Ok(true);
            }
            Ok(_) => {}
            Err(error)
                if matches!(
                    error.kind(),
                    std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
                ) => {}
            Err(error) => {
                return Err(format!(
                    "cannot inspect permission path '{}': {error}",
                    prefix.display()
                ));
            }
        }
    }
    Ok(false)
}
