//! Whole-cache resets require exclusive ownership of the dependency directory.
//!
//! Interpreters and libraries retain absolute paths into this directory even
//! while a session is idle. Each consumer therefore holds a shared lease until
//! its runtime retires; a due reset is postponed when another consumer exists.

use std::fs::{File, OpenOptions, TryLockError};
use std::io;
use std::num::NonZeroU32;
use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, SystemTime};

pub(crate) fn lease(root: &Path, days: Option<NonZeroU32>) -> Result<Arc<File>, String> {
    acquire(root, days).map(Arc::new).map_err(|error| {
        format!(
            "cannot maintain Console cache '{}': {error}",
            root.display()
        )
    })
}

fn acquire(root: &Path, days: Option<NonZeroU32>) -> io::Result<File> {
    std::fs::create_dir_all(root)?;
    // The marker is outside resolver-writable dependencies. Never replace it:
    // all consumers must continue locking the same filesystem object.
    let marker = root.join(".cache-retention");
    match marker.symlink_metadata() {
        Ok(metadata) if !metadata.is_file() => {
            return Err(io::Error::other(
                "cache retention marker must be a regular file",
            ));
        }
        Ok(_) => {}
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error),
    }
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(marker)?;
    let dependencies = root.join("dependencies");
    // Even a disabled consumer must lock the root that owns its storage.
    match dependencies.symlink_metadata() {
        Ok(metadata) if !metadata.is_dir() => {
            return Err(io::Error::other(
                "managed dependencies must be a directory, not a symlink or file",
            ));
        }
        Ok(_) => {}
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error),
    }
    let mut retired = None;
    // Creating the marker starts the first interval, including when adopting
    // caches created before retention existed. Disabled consumers still lease.
    if let Some(days) = days {
        match file.try_lock() {
            Ok(()) => {
                let now = SystemTime::now();
                let interval = Duration::from_secs(u64::from(days.get()) * 86_400);
                if now
                    .duration_since(file.metadata()?.modified()?)
                    .is_ok_and(|age| age >= interval)
                {
                    // Detach the whole tree before deleting anything. Failure to
                    // reclaim a package must not leave a partially reset cache.
                    if dependencies.try_exists()? {
                        let trash = tempfile::Builder::new()
                            .prefix(".expired-")
                            .tempdir_in(root)?;
                        std::fs::rename(&dependencies, trash.path().join("dependencies"))?;
                        retired = Some(trash);
                    }
                    file.set_modified(now)?;
                }
                // Unlock before requesting a different lock mode: converting
                // an existing lock has platform-dependent behavior. No cache
                // paths have escaped yet, so another reset in this gap is safe.
                file.unlock()?;
            }
            Err(TryLockError::WouldBlock) => {}
            Err(TryLockError::Error(error)) => return Err(error),
        }
    }
    file.lock_shared()?;
    if let Some(trash) = retired {
        let path = trash.path().to_owned();
        if let Err(error) = trash.close() {
            use std::io::Write as _;
            let _ = writeln!(
                io::stderr().lock(),
                "mcp-console: cannot remove expired cache '{}': {error}",
                path.display()
            );
        }
    }
    Ok(file)
}
