//! Explicit directory aliases are shorthand for a target selected at capture.
//! Keep native restriction precedence; reject ambiguous spellings instead of
//! translating restrictions or discovering relationships between aliases.

#[cfg(target_os = "macos")]
use std::collections::HashSet;
use std::path::{Component, Path, PathBuf};

use serde_json::{Value, json};

use super::{RELATIVE_WRITE_ROOT, SandboxSettings, is_broad_write_root, normalize_permission_path};

#[cfg(windows)]
mod windows;

pub(super) const CAPTURED_ALIAS: &str = "_console_captured_write_alias";
pub(super) const REFUSED_ALIAS: &str = "_console_refused_write_alias";

#[derive(Clone, Copy, Default)]
pub(in crate::settings) enum RelativeAliasScope {
    #[default]
    AnyDirectory,
    LaunchDirectory,
}

/// Called only for user configuration and CLI grants, before generated cache
/// permissions or client inheritance. Replacements reuse the captured entries.
pub(in crate::settings) fn capture_writable_aliases(
    settings: &mut SandboxSettings,
    roots: Vec<PathBuf>,
    workspace: &Path,
    relative_scope: RelativeAliasScope,
) -> Result<(), String> {
    let mut boundary = None;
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
            if entry["access"] != "write"
                || entry[CAPTURED_ALIAS].is_string()
                || entry[REFUSED_ALIAS] == true
            {
                continue;
            }
            let Some(path) = entry.pointer("/path/path").and_then(Value::as_str) else {
                continue;
            };
            let expanded = crate::console_paths::expand_permission_home(Path::new(path))?;
            let absolute = permission_path(workspace, &expanded)?;
            if !has_alias(&absolute)? {
                let normalized = normalize_permission_path(&absolute);
                if normalized == absolute || !has_alias(&normalized)? {
                    continue;
                }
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
            if relative && is_broad_target(&target)? {
                // Keep the declaration for export and diagnostics. Every
                // session must retain the refusal even if the alias moves.
                entry[REFUSED_ALIAS] = true.into();
                continue;
            }
            if relative && matches!(relative_scope, RelativeAliasScope::LaunchDirectory) {
                if boundary.is_none() {
                    boundary = Some(workspace.canonicalize().map_err(|error| {
                        format!(
                            "cannot resolve launch directory '{}': {error}",
                            workspace.display()
                        )
                    })?);
                }
                let launch_directory = boundary.as_deref().expect("resolved launch directory");
                if !target_within_workspace(&target, launch_directory)? {
                    return Err(format!(
                        "relative writable alias '{path}' resolves outside the launch directory with --no-project-config; grant the absolute target '{}' explicitly",
                        target.display()
                    ));
                }
            }
            entry[CAPTURED_ALIAS] = path.into();
            entry["path"]["path"] = target
                .to_str()
                .ok_or("writable alias target must be UTF-8")?
                .into();
            if relative {
                entry[RELATIVE_WRITE_ROOT] = true.into();
            }
        }
    }
    validate(settings, workspace)
}

fn target_within_workspace(target: &Path, workspace: &Path) -> Result<bool, String> {
    if target.starts_with(workspace) {
        return Ok(true);
    }
    #[cfg(target_os = "macos")]
    {
        Ok(macos_ancestry(target)?
            .existing
            .contains(&required_identity(workspace)?))
    }
    #[cfg(not(target_os = "macos"))]
    Ok(false)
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
    let targets: Vec<_> = entries
        .iter()
        .filter(|entry| entry[CAPTURED_ALIAS].is_string())
        .map(|entry| Path::new(entry["path"]["path"].as_str().expect("captured target")))
        .collect();
    if targets.is_empty() {
        return Ok(());
    }
    // Check targets first so a replaced target cannot be mistaken for an
    // unsupported restriction beneath it.
    for path in &targets {
        if has_alias(path)? || !path.is_dir() {
            return Err(format!(
                "captured writable target '{}' must remain a directory without symlinks; restart Console to capture new grants",
                path.display()
            ));
        }
    }
    #[cfg(windows)]
    let windows_targets = windows::Targets::new(&targets)?;
    #[cfg(target_os = "macos")]
    let macos_targets = {
        let mut roots = macos_write_roots(entries, workspace)?;
        if settings.get("extends").and_then(Value::as_str) == Some(":workspace") {
            let path = permission_path(workspace, Path::new("."))?;
            if !is_broad_write_root(&path)? {
                validate_macos_spelling(&path, &roots, PolicyPath::Workspace)?;
                let workspace_root = macos_spelling(&path)?;
                let location = filesystem_location(&workspace_root)?;
                roots.push((workspace_root, location));
                // Match the pinned runner's workspace metadata restrictions.
                for name in [".git", ".agents", ".codex", ".aws", ".claude"] {
                    let restriction = path.join(name);
                    reject_symlinked_restriction(&restriction, &restriction)?;
                    validate_macos_spelling(&restriction, &roots, PolicyPath::Restriction)?;
                }
                validate_referenced_gitdir(&path.join(".git"), &roots, entries, workspace)?;
            }
        }
        roots
    };
    for entry in entries {
        if !matches!(entry["access"].as_str(), Some("read" | "deny")) {
            continue;
        }
        let path = match entry.pointer("/path/value/kind").and_then(Value::as_str) {
            Some("tmpdir") => {
                return Err(
                    "inherited tmpdir restriction must use a concrete target path when the policy contains a writable alias"
                        .into(),
                );
            }
            #[cfg(unix)]
            Some("slash_tmp") if Path::new("/tmp").is_dir() => "/tmp",
            _ => match entry.pointer("/path/path").and_then(Value::as_str) {
                Some(path) => path,
                None => continue,
            },
        };
        let absolute = permission_path(workspace, Path::new(path))?;
        reject_parent_traversal(&absolute)?;
        reject_symlinked_restriction(&absolute, Path::new(path))?;
        #[cfg(windows)]
        windows_targets.validate_restriction(&absolute)?;
        #[cfg(target_os = "macos")]
        {
            validate_macos_spelling(&absolute, &macos_targets, PolicyPath::Restriction)?;
            if entry["access"] == "read" && absolute.file_name().is_some_and(|name| name == ".git")
            {
                validate_referenced_gitdir(&absolute, &macos_targets, entries, workspace)?;
            }
        }
    }
    Ok(())
}

fn reject_symlinked_restriction(absolute: &Path, declared: &Path) -> Result<(), String> {
    if has_alias(absolute)? {
        return Err(format!(
            "restriction '{}' must use a target path without symlinks when the policy contains a writable alias",
            declared.display()
        ));
    }
    Ok(())
}

pub(super) fn is_broad_target(target: &Path) -> Result<bool, String> {
    #[cfg(target_os = "macos")]
    if let Some(home) = crate::console_paths::home_directory()? {
        let resolved = super::inspect_path_identity(&home).map_err(|error| {
            format!(
                "cannot resolve home directory '{}': {error}",
                home.display()
            )
        })?;
        if macos_ancestry(&resolved)?
            .existing
            .contains(&required_identity(target)?)
        {
            return Ok(true);
        }
    }
    is_broad_write_root(target)
}

#[cfg(target_os = "macos")]
enum PolicyPath {
    Restriction,
    Workspace,
}

#[cfg(target_os = "macos")]
type FilesystemIdentity = (u64, u64);

#[cfg(target_os = "macos")]
mod macos_names;

#[cfg(target_os = "macos")]
struct FilesystemLocation {
    anchor: FilesystemIdentity,
    suffix: PathBuf,
    anchor_case_sensitive: bool,
}

#[cfg(target_os = "macos")]
impl FilesystemLocation {
    fn from_existing_ancestor(path: &Path, ancestor: &Path, anchor: FilesystemIdentity) -> Self {
        let suffix = path
            .strip_prefix(ancestor)
            .expect("path ancestor")
            .to_path_buf();
        let anchor_case_sensitive = if suffix.as_os_str().is_empty() {
            true
        } else {
            let name = std::ffi::CString::new(ancestor.as_os_str().as_encoded_bytes())
                .expect("existing path has no NUL");
            // SAFETY: The existing ancestor path is a valid NUL-terminated string.
            unsafe { libc::pathconf(name.as_ptr(), libc::_PC_CASE_SENSITIVE) > 0 }
        };
        Self {
            anchor,
            suffix,
            anchor_case_sensitive,
        }
    }
}

#[cfg(target_os = "macos")]
type MacosWriteRoot = (PathBuf, FilesystemLocation);

#[cfg(target_os = "macos")]
fn macos_write_roots(entries: &[Value], workspace: &Path) -> Result<Vec<MacosWriteRoot>, String> {
    let mut roots = Vec::new();
    for entry in entries {
        if entry["access"] != "write" || entry[REFUSED_ALIAS] == true {
            continue;
        }
        let declared = entry.pointer("/path/path").and_then(Value::as_str);
        let path = match entry.pointer("/path/value/kind").and_then(Value::as_str) {
            Some("slash_tmp") if Path::new("/tmp").is_dir() => PathBuf::from("/tmp"),
            Some("tmpdir") => {
                let Some(tmpdir) = std::env::var_os("TMPDIR").filter(|value| !value.is_empty())
                else {
                    continue;
                };
                tmpdir.into()
            }
            _ => {
                let Some(path) = declared else {
                    continue;
                };
                PathBuf::from(path)
            }
        };
        let expanded = crate::console_paths::expand_permission_home(&path)?;
        let absolute = permission_path(workspace, &expanded)?;
        if declared.is_some()
            && (!expanded.is_absolute() || entry[RELATIVE_WRITE_ROOT] == true)
            && is_broad_write_root(&absolute)?
        {
            continue;
        }
        let spelling = macos_spelling(&normalize_permission_path(&absolute))?;
        let location = filesystem_location(&spelling)?;
        // Seatbelt can enforce a grant for a missing path even with the inherited
        // skip marker. Include that spelling in the restriction checks.
        roots.push((spelling, location));
    }
    Ok(roots)
}

#[cfg(target_os = "macos")]
fn validate_referenced_gitdir(
    dot_git: &Path,
    roots: &[MacosWriteRoot],
    entries: &[Value],
    workspace: &Path,
) -> Result<(), String> {
    // The pinned runner adds the directory referenced by a readable .git file
    // as a carveout. Check that same path when an alias grant could overlap it.
    if !dot_git.is_file() {
        return Ok(());
    }
    let spelling = macos_spelling(dot_git)?;
    if roots.iter().any(|(root, _)| *root == spelling) {
        // The companion derives a gitdir carveout only if the read entry
        // survives path precedence. An equal write wins unless that path is denied.
        let mut denied = false;
        for path in entries
            .iter()
            .filter(|entry| entry["access"] == "deny")
            .filter_map(|entry| entry.pointer("/path/path").and_then(Value::as_str))
        {
            let path = permission_path(workspace, Path::new(path))?;
            if macos_spelling(&normalize_permission_path(&path))? == spelling {
                denied = true;
                break;
            }
        }
        if !denied {
            return Ok(());
        }
    }
    let Ok(contents) = std::fs::read_to_string(dot_git) else {
        return Ok(());
    };
    let Some((prefix, gitdir)) = contents.trim().split_once(':') else {
        return Ok(());
    };
    if prefix.trim() != "gitdir" || gitdir.trim().is_empty() {
        return Ok(());
    }
    let gitdir = crate::console_paths::expand_home(Path::new(gitdir.trim()))?;
    let base = dot_git.parent().expect("absolute Git pointer path");
    let gitdir = normalize_permission_path(&base.join(gitdir));
    if gitdir.exists() {
        validate_macos_spelling(&gitdir, roots, PolicyPath::Restriction)?;
        let resolved = gitdir.canonicalize().map_err(|error| {
            format!(
                "cannot resolve Git metadata '{}': {error}",
                gitdir.display()
            )
        })?;
        if resolved != gitdir {
            validate_macos_spelling(&resolved, roots, PolicyPath::Restriction)?;
        }
    }
    Ok(())
}

#[cfg(target_os = "macos")]
fn validate_macos_spelling(
    path: &Path,
    roots: &[MacosWriteRoot],
    kind: PolicyPath,
) -> Result<(), String> {
    // Seatbelt selects carveouts by pathname after resolving system aliases.
    let spelling = macos_spelling(path)?;
    let mut unmatched = roots
        .iter()
        .filter(|(target, _)| {
            !spelling.starts_with(target)
                && !(matches!(kind, PolicyPath::Workspace) && target.starts_with(&spelling))
        })
        .peekable();
    if unmatched.peek().is_none() {
        return Ok(());
    }
    let ancestors = macos_ancestry(&spelling)?;
    match kind {
        PolicyPath::Restriction => {
            if let Some((target, _)) = unmatched.find(|(_, location)| ancestors.contains(location))
            {
                return Err(format!(
                    "restriction '{}' must use the writable target path '{}'",
                    path.display(),
                    target.display()
                ));
            }
        }
        PolicyPath::Workspace => {
            let workspace = required_identity(&spelling)?;
            for (target, location) in unmatched {
                if ancestors.contains(location)
                    || macos_ancestry(target)?.existing.contains(&workspace)
                {
                    return Err(format!(
                        "writable target '{}' must use the workspace spelling '{}' with the workspace profile",
                        target.display(),
                        path.display()
                    ));
                }
            }
        }
    }
    Ok(())
}

#[cfg(target_os = "macos")]
fn required_identity(path: &Path) -> Result<FilesystemIdentity, String> {
    filesystem_identity(path)?.ok_or_else(|| format!("cannot find directory '{}'", path.display()))
}

#[cfg(target_os = "macos")]
fn macos_spelling(path: &Path) -> Result<PathBuf, String> {
    let normalized = ["/tmp", "/var", "/etc"]
        .iter()
        .find_map(|alias| path.strip_prefix(alias).ok().map(|rest| (alias, rest)))
        .map(|(alias, rest)| Path::new(alias).canonicalize().map(|base| base.join(rest)))
        .transpose()
        .map_err(|error| {
            format!(
                "cannot resolve permission path '{}': {error}",
                path.display()
            )
        })?;
    Ok(normalized.unwrap_or_else(|| path.to_path_buf()))
}

#[cfg(target_os = "macos")]
fn filesystem_location(path: &Path) -> Result<FilesystemLocation, String> {
    for ancestor in path.ancestors() {
        if let Some(anchor) = filesystem_identity(ancestor)? {
            return Ok(FilesystemLocation::from_existing_ancestor(
                path, ancestor, anchor,
            ));
        }
    }
    Err(format!("cannot find an ancestor of '{}'", path.display()))
}

#[cfg(target_os = "macos")]
#[derive(Default)]
struct MacosAncestry {
    existing: HashSet<FilesystemIdentity>,
    missing: Option<FilesystemLocation>,
}

#[cfg(target_os = "macos")]
impl MacosAncestry {
    fn contains(&self, location: &FilesystemLocation) -> bool {
        if location.suffix.as_os_str().is_empty() {
            self.existing.contains(&location.anchor)
        } else {
            // Missing components have no identity to compare. Account for the
            // volume's case sensitivity and macOS Unicode normalization.
            self.missing.as_ref().is_some_and(|missing| {
                let mut restricted = missing.suffix.components();
                missing.anchor == location.anchor
                    && location.suffix.components().all(|writable| {
                        restricted.next().is_some_and(|restricted| {
                            let writable = writable.as_os_str().as_encoded_bytes();
                            let restricted = restricted.as_os_str().as_encoded_bytes();
                            if writable.is_ascii() && restricted.is_ascii() {
                                writable == restricted
                                    || (!location.anchor_case_sensitive
                                        && writable.eq_ignore_ascii_case(restricted))
                            } else {
                                macos_names::could_match(
                                    writable,
                                    restricted,
                                    location.anchor_case_sensitive,
                                )
                            }
                        })
                    })
            })
        }
    }
}

#[cfg(target_os = "macos")]
fn macos_ancestry(path: &Path) -> Result<MacosAncestry, String> {
    let mut ancestry = MacosAncestry::default();
    let mut checked_alternate = false;
    for ancestor in path.ancestors() {
        let Some(current) = filesystem_identity(ancestor)? else {
            continue;
        };
        if ancestry.existing.is_empty() && ancestor != path {
            ancestry.missing = Some(FilesystemLocation::from_existing_ancestor(
                path, ancestor, current,
            ));
        }
        ancestry.existing.insert(current);
        // A firmlink can skip ancestors such as the Data-volume root. Walk
        // the alternate spelling only after identifying the same directory.
        if !checked_alternate {
            let alternate = alternate_data_volume_path(ancestor);
            if filesystem_identity(&alternate)? == Some(current) {
                checked_alternate = true;
                for parent in alternate.ancestors().skip(1) {
                    ancestry.existing.extend(filesystem_identity(parent)?);
                }
            }
        }
    }
    Ok(ancestry)
}

#[cfg(target_os = "macos")]
fn alternate_data_volume_path(path: &Path) -> PathBuf {
    const DATA_VOLUME: &str = "/System/Volumes/Data";
    if let Some(prefix) = path.ancestors().find(|ancestor| {
        ancestor
            .as_os_str()
            .as_encoded_bytes()
            .eq_ignore_ascii_case(DATA_VOLUME.as_bytes())
    }) {
        return Path::new("/").join(path.strip_prefix(prefix).expect("Data volume ancestor"));
    }
    Path::new(DATA_VOLUME).join(path.strip_prefix("/").expect("absolute macOS path"))
}

#[cfg(target_os = "macos")]
fn filesystem_identity(path: &Path) -> Result<Option<FilesystemIdentity>, String> {
    use std::os::unix::fs::MetadataExt;

    match std::fs::metadata(path) {
        Ok(metadata) => Ok(Some((metadata.dev(), metadata.ino()))),
        Err(error)
            if matches!(
                error.kind(),
                std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
            ) =>
        {
            Ok(None)
        }
        Err(error) => Err(format!("cannot inspect '{}': {error}", path.display())),
    }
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
