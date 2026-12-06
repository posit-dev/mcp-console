//! Lower a per-launch filesystem ceiling using the ordinary native runner.

use std::path::{Path, PathBuf};

use crate::settings::SandboxSettings;

use super::Filesystem;

#[derive(Clone, Copy, PartialEq)]
enum Access {
    Deny,
    DenyWrite,
}

impl Access {
    fn field(self) -> &'static str {
        match self {
            Self::Deny => "deny",
            Self::DenyWrite => "deny_write",
        }
    }
}

struct Rule {
    access: Access,
    index: usize,
    path: PathBuf,
}

impl Rule {
    fn error(&self, why: &str) -> String {
        diagnostic(self.access, self.index, why)
    }
}

fn diagnostic(access: Access, index: usize, why: &str) -> String {
    format!(
        "sandbox permission ceiling filesystem.{}[{index}]: {why}",
        access.field()
    )
}

/// Distinguish a missing component from traversal through an existing file,
/// including on platforms that report both as a missing final path.
fn existing_path(path: &Path) -> Result<Option<PathBuf>, &'static str> {
    let mut prefix = PathBuf::new();
    let mut has_alias = false;
    for part in path.components() {
        prefix.push(part);
        #[cfg(windows)]
        if matches!(part, std::path::Component::Prefix(_)) {
            continue;
        }
        let metadata = match std::fs::symlink_metadata(&prefix) {
            Ok(metadata) => metadata,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(e) if e.kind() == std::io::ErrorKind::NotADirectory => {
                return Err("a path component is not a directory");
            }
            Err(_) => return Err("cannot inspect the filesystem path"),
        };
        #[cfg(windows)]
        let linked = {
            use std::os::windows::fs::MetadataExt;
            metadata.file_attributes()
                & windows_sys::Win32::Storage::FileSystem::FILE_ATTRIBUTE_REPARSE_POINT
                != 0
        };
        #[cfg(not(windows))]
        let linked = metadata.is_symlink();
        let metadata = if linked {
            has_alias = true;
            match std::fs::metadata(&prefix) {
                Ok(target) => target,
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
                Err(_) => return Err("cannot resolve the filesystem path"),
            }
        } else {
            metadata
        };
        if prefix != path && !metadata.is_dir() {
            return Err("a path component is not a directory");
        }
        if prefix == path && !(metadata.is_file() || metadata.is_dir()) {
            return Err("the target must be a regular file or directory");
        }
    }
    if has_alias {
        return Err("symbolic links and reparse points are not supported");
    }
    path.canonicalize()
        .map(Some)
        .map_err(|_| "cannot resolve the filesystem path")
}

/// Seatbelt normalizes standard top-level aliases for ordinary path grants.
fn ordinary_path(path: &Path) -> Result<Option<PathBuf>, &'static str> {
    #[cfg(target_os = "macos")]
    for (alias, physical) in [("/tmp", "/private/tmp"), ("/var", "/private/var")] {
        if let Ok(suffix) = path.strip_prefix(alias)
            && !suffix
                .components()
                .any(|c| c == std::path::Component::ParentDir)
            && std::fs::read_link(alias)
                .is_ok_and(|target| Path::new("/").join(target) == Path::new(physical))
        {
            // Keep any user-controlled components in the normal path checks.
            return existing_path(&Path::new(physical).join(suffix));
        }
    }
    existing_path(path)
}

#[cfg(unix)]
fn identity(path: &Path) -> std::io::Result<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;
    let metadata = path.metadata()?;
    Ok((metadata.dev(), metadata.ino()))
}

#[cfg(windows)]
fn identity(path: &Path) -> std::io::Result<same_file::Handle> {
    use std::os::windows::fs::OpenOptionsExt;
    use windows_sys::Win32::Storage::FileSystem::{
        FILE_FLAG_BACKUP_SEMANTICS, FILE_READ_ATTRIBUTES,
    };

    let file = std::fs::File::options()
        .access_mode(FILE_READ_ATTRIBUTES)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS)
        .open(path)?;
    same_file::Handle::from_file(file)
}

/// The native runner may bind two configured spellings independently. A
/// different spelling of an overlapping grant cannot be treated as disjoint.
fn contains(parent: &Path, child: &Path) -> Result<bool, &'static str> {
    if child.starts_with(parent) {
        return Ok(true);
    }
    let parent = identity(parent).map_err(|_| "cannot inspect path identity")?;
    for ancestor in child.ancestors() {
        if identity(ancestor).map_err(|_| "cannot inspect path identity")? == parent {
            return Err("overlapping filesystem aliases are not supported");
        }
    }
    Ok(false)
}

pub(super) fn apply(settings: &mut SandboxSettings, filesystem: &Filesystem) -> Result<(), String> {
    let mut rules = Vec::new();
    for (access, paths) in [
        (Access::Deny, &filesystem.deny),
        (Access::DenyWrite, &filesystem.deny_write),
    ] {
        for (index, path) in paths.iter().enumerate() {
            if let Some(path) =
                existing_path(Path::new(path)).map_err(|why| diagnostic(access, index, why))?
            {
                rules.push(Rule {
                    access,
                    index,
                    path,
                });
            }
        }
    }
    let Some(first) = rules.first() else {
        return Ok(());
    };
    if settings
        .get("filesystem")
        .and_then(|fs| fs.get("kind"))
        .and_then(|k| k.as_str())
        != Some("restricted")
    {
        return Err(first.error("a restricted native filesystem policy is required"));
    }
    if let Some(private) = settings.get("lifecycle").and_then(|l| l.get("private_tmp")) {
        let parent = private
            .get("parent")
            .and_then(|p| p.as_str())
            .map_or_else(std::env::temp_dir, PathBuf::from);
        let parent = parent
            .canonicalize()
            .map_err(|_| first.error("cannot resolve the required private storage parent"))?;
        // The runner creates a fresh directory directly beneath this parent.
        // A separate, already-existing child therefore cannot contain it.
        for rule in &rules {
            if contains(&rule.path, &parent).map_err(|why| rule.error(why))? {
                return Err(rule.error("the target contains required private storage"));
            }
        }
    }
    lower(settings, &rules)
}

fn lower(settings: &mut SandboxSettings, rules: &[Rule]) -> Result<(), String> {
    use serde_json::{Value, json};
    let first = &rules[0];
    if !matches!(
        settings.get("extends").and_then(Value::as_str),
        None | Some(":read-only")
    ) {
        return Err(
            first.error("the native sandbox requires an explicit read-only filesystem baseline")
        );
    }
    let entries = settings
        .get_mut("filesystem")
        .and_then(|f| f.get_mut("entries"))
        .and_then(Value::as_array_mut)
        .ok_or_else(|| {
            first.error("the native sandbox requires a materialized filesystem policy")
        })?;
    #[cfg(unix)]
    for rule in rules {
        if rule.path.parent().is_none()
            || ["/dev", "/proc", "/sys", "/run"]
                .iter()
                .any(|root| rule.path.starts_with(root) || Path::new(root).starts_with(&rule.path))
        {
            return Err(rule.error("the native sandbox cannot apply this rule to a system mount"));
        }
    }
    #[cfg(windows)]
    for rule in rules {
        use std::path::{Component, Prefix};
        if !matches!(rule.path.components().next(), Some(Component::Prefix(p)) if matches!(p.kind(), Prefix::VerbatimDisk(_)))
            || rule.path.parent().and_then(Path::parent).is_none()
        {
            return Err(
                rule.error("the native sandbox requires a path beneath a local volume directory")
            );
        }
    }

    let mut retained = Vec::new();
    let mut root_read = false;
    let mut read_paths = Vec::new();
    let mut removed_writes = Vec::new();
    for entry in entries.iter() {
        let access = entry["access"].as_str();
        if access == Some("read")
            && entry["path"]["type"] == "special"
            && entry["path"]["value"]["kind"] == "root"
        {
            root_read = true;
            retained.push(entry.clone());
            continue;
        }
        let raw = entry["path"]["path"]
            .as_str()
            .filter(|_| entry["path"]["type"] == "path")
            .ok_or_else(|| {
                first.error("the native sandbox requires literal ordinary filesystem entries")
            })?;
        let path = ordinary_path(Path::new(raw))
            .map_err(|_| {
                first.error(
                    "the native sandbox requires ordinary filesystem entries without aliases",
                )
            })?
            .ok_or_else(|| {
                first.error("the native sandbox requires existing ordinary filesystem entries")
            })?;
        let mut covered_write = None;
        let mut fully_denied = false;
        let mut writable_ancestor = None;
        for rule in rules {
            let covers = contains(&path, &rule.path).map_err(|why| rule.error(why))?;
            let within = contains(&rule.path, &path).map_err(|why| rule.error(why))?;
            if within || covers {
                match access {
                    Some("write") if within => {
                        covered_write = Some(rule);
                        fully_denied |= rule.access == Access::Deny;
                    }
                    Some("write") => {
                        writable_ancestor.get_or_insert(rule);
                    }
                    Some("read") if rule.access == Access::Deny && within => {
                        return Err(rule.error(
                            "the native sandbox cannot preserve an overlapping ordinary read grant",
                        ));
                    }
                    Some("deny" | "none") => {
                        return Err(rule.error(
                            "the native sandbox cannot preserve an overlapping ordinary deny",
                        ));
                    }
                    Some("read") => {}
                    _ => {
                        return Err(rule.error(
                            "the native sandbox requires literal ordinary filesystem entries",
                        ));
                    }
                }
            }
        }
        if let Some(rule) = covered_write {
            // A full deny also removes reads. For deny_write, dropping
            // the write grant must leave its ordinary read access intact.
            if !fully_denied {
                removed_writes.push((rule, path));
            }
        } else if let Some(rule) = writable_ancestor {
            return Err(
                rule.error("the native sandbox cannot enforce this rule below a writable ancestor")
            );
        } else {
            if access == Some("read") {
                read_paths.push(path);
            }
            retained.push(entry.clone());
        }
    }
    if !root_read {
        for (rule, path) in removed_writes {
            if !read_paths.iter().any(|read| path.starts_with(read)) {
                return Err(rule.error(
                    "removing this write grant requires an ordinary read grant covering it",
                ));
            }
        }
    }
    let mut full: Vec<_> = rules
        .iter()
        .filter(|r| r.access == Access::Deny)
        .map(|r| &r.path)
        .collect();
    full.sort();
    let mut last: Option<&Path> = None;
    for path in full {
        if !last.is_some_and(|ancestor| path.starts_with(ancestor)) {
            retained.push(json!({"path": {"type": "path", "path": path}, "access": "deny"}));
            last = Some(path);
        }
    }
    *entries = retained;
    #[cfg(target_os = "macos")]
    {
        use std::fmt::Write as _;
        const STANDARD: &str = include_str!("../../sandbox/policy_extensions.sbpl");
        if let Some(extension) = settings.get("macos_seatbelt_profile_extension")
            && extension.as_str() != Some(STANDARD)
        {
            return Err(first.error("a custom Seatbelt extension is not supported"));
        }
        // The runner places app and platform rules after its ordinary path
        // grants. Finish the known extension with the same subtree restrictions.
        // The read-only baseline already supplies native descriptor restrictions.
        let mut policy = String::new();
        for rule in rules {
            let path = rule
                .path
                .to_str()
                .filter(|p| !p.chars().any(|c| c.is_control() || c == '"' || c == '\\'))
                .ok_or_else(|| {
                    rule.error("the target cannot be represented as a Seatbelt literal")
                })?;
            let operations = match rule.access {
                Access::Deny => "file-read* file-write*",
                Access::DenyWrite => "file-write*",
            };
            writeln!(policy, r#"(deny {operations} (subpath "{path}"))"#).unwrap();
        }
        super::append_seatbelt(settings, &policy)?;
    }
    Ok(())
}
