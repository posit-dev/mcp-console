//! Recording leases distinguish inactive Console data from live or user-owned files.

use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::num::NonZeroU32;
use std::path::Path;
use std::time::{Duration, SystemTime};

const MARKER: &str = ".retention";

const SIGNATURE: &[u8] = b"mcp-console recording\n";

pub(crate) struct Lease {
    file: File,
    cleanup: Option<std::thread::JoinHandle<io::Result<()>>>,
}

impl Lease {
    pub(crate) fn new(directory: &Path) -> io::Result<Self> {
        let mut options = OpenOptions::new();
        options.read(true).write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt as _;
            options.mode(0o600);
        }
        let mut file = options.open(directory.join(MARKER))?;
        file.write_all(SIGNATURE)?;
        // Windows enforces file locks against ordinary reads of live recordings.
        file.lock_shared()?;
        Ok(Self {
            file,
            cleanup: None,
        })
    }

    pub(crate) fn published(&mut self, sessions: std::path::PathBuf, days: Option<NonZeroU32>) {
        // Keep recursive I/O off the bounded recording queue. Finalization
        // joins this one scan so shutdown cannot abandon normal cleanup.
        self.cleanup = days.and_then(|days| {
            match std::thread::Builder::new().spawn(move || prune(&sessions, days)) {
                Ok(handle) => Some(handle),
                Err(error) => {
                    report_error(error);
                    None
                }
            }
        });
    }

    pub(crate) fn finish(self) -> io::Result<()> {
        // Producers and file finalization have settled before the lease expires.
        // An abrupt process exit instead retains the publication timestamp.
        let result = self.file.set_modified(SystemTime::now());
        if let Some(cleanup) = self.cleanup
            && let Err(error) = cleanup
                .join()
                .unwrap_or_else(|_| Err(io::Error::other("cleanup thread panicked")))
        {
            report_error(error);
        }
        result
    }
}

fn report_error(error: io::Error) {
    let _ = writeln!(
        io::stderr().lock(),
        "mcp-console: recording cleanup failed: {error}"
    );
}

fn prune(sessions: &Path, days: NonZeroU32) -> io::Result<()> {
    let age = Duration::from_secs(u64::from(days.get()) * 24 * 60 * 60);
    let mut first_error = None;
    for entry in std::fs::read_dir(sessions)? {
        if let Err(error) = entry.and_then(|entry| prune_one(entry, age)) {
            first_error.get_or_insert(error);
        }
    }
    first_error.map_or(Ok(()), Err)
}

fn prune_one(entry: std::fs::DirEntry, age: Duration) -> io::Result<()> {
    // Legacy recordings lack a lease; do not guess whether an older Console
    // still owns them. Symlinks and unrelated files are never prune targets.
    if !entry.file_type()?.is_dir() {
        return Ok(());
    }
    let directory = entry.path();
    let marker = directory.join(MARKER);
    let metadata = match std::fs::symlink_metadata(&marker) {
        Ok(metadata) if metadata.is_file() => metadata,
        Ok(_) => return Ok(()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error),
    };
    if !metadata
        .modified()?
        .elapsed()
        .is_ok_and(|elapsed| elapsed >= age)
    {
        return Ok(());
    }
    let mut lease = match File::open(marker) {
        Ok(lease) => lease,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error),
    };
    match lease.try_lock() {
        Ok(()) => {}
        Err(std::fs::TryLockError::WouldBlock) => return Ok(()),
        Err(std::fs::TryLockError::Error(error)) => return Err(error),
    }
    if lease.metadata()?.len() != SIGNATURE.len() as u64 {
        return Ok(());
    }
    let mut signature = [0; SIGNATURE.len()];
    lease.read_exact(&mut signature)?;
    if signature != SIGNATURE {
        return Ok(());
    }
    // Finalization may have refreshed the timestamp just before the lock.
    if lease
        .metadata()?
        .modified()?
        .elapsed()
        .is_ok_and(|elapsed| elapsed >= age)
    {
        // Check as late as possible while holding the recording lease.
        match directory.join(".keep").symlink_metadata() {
            Ok(_) => return Ok(()),
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
        match remove_recording(&directory) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
    }
    Ok(())
}

fn remove_recording(directory: &Path) -> io::Result<()> {
    // Keep the marker until deletion succeeds so the next scan can retry.
    for entry in std::fs::read_dir(directory)? {
        let entry = entry?;
        if entry.file_name() == MARKER {
            continue;
        }
        let kind = entry.file_type()?;
        #[cfg(windows)]
        if std::os::windows::fs::FileTypeExt::is_symlink_dir(&kind) {
            std::fs::remove_dir(entry.path())?;
            continue;
        }
        if kind.is_dir() {
            std::fs::remove_dir_all(entry.path())?;
        } else {
            std::fs::remove_file(entry.path())?;
        }
    }
    std::fs::remove_file(directory.join(MARKER))?;
    std::fs::remove_dir(directory)
}
