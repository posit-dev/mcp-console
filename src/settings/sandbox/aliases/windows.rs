//! Match the spelling and directory identities the Windows runner will use.

use std::borrow::Cow;
use std::io;
use std::os::windows::ffi::OsStrExt;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::path::{Path, PathBuf};
use std::ptr::{null, null_mut};

use windows_sys::Win32::Foundation::INVALID_HANDLE_VALUE;
use windows_sys::Win32::Storage::FileSystem::{
    CreateFileW, FILE_FLAG_BACKUP_SEMANTICS, FILE_ID_INFO, FILE_SHARE_DELETE, FILE_SHARE_READ,
    FILE_SHARE_WRITE, FileIdInfo, GetFileInformationByHandleEx, OPEN_EXISTING,
};

type Identity = (u64, [u8; 16]);

pub(super) struct Targets(Vec<(PathBuf, Identity)>);

impl Targets {
    pub(super) fn new(targets: &[&Path]) -> Result<Self, String> {
        let mut checked = Vec::with_capacity(targets.len());
        for target in targets {
            let spelling = runner_path(target)?;
            let identity = checked_runner_identity(target, &spelling).map_err(|error| {
                format!(
                    "writable alias target '{}' cannot be represented by the Windows runner: {error}",
                    target.display()
                )
            })?
            .ok_or_else(|| format!("writable alias target '{}' no longer exists", target.display()))?;
            checked.push((spelling.into_owned(), identity));
        }
        Ok(Self(checked))
    }

    pub(super) fn validate_restriction(&self, path: &Path) -> Result<(), String> {
        let spelling = runner_path(path)?;
        // The runner uses lexical containment to protect missing read-only
        // children from creation. Compare existing ancestors by identity to
        // catch other spellings of the directory without requiring the child.
        let unmatched: Vec<_> = self
            .0
            .iter()
            .filter(|(target, _)| !spelling.starts_with(target))
            .collect();
        let declared_paths = path.components().as_path().ancestors();
        let runner_paths = spelling.components().as_path().ancestors();
        for (declared, ancestor) in declared_paths.zip(runner_paths) {
            // An ordinary spelling beneath every target already matches the
            // runner's lexical test. No ancestor attributes are needed.
            if declared == ancestor && unmatched.is_empty() {
                continue;
            }
            let Some(identity) = checked_runner_identity(declared, ancestor).map_err(|error| {
                format!(
                    "restriction '{}' cannot be represented by the Windows runner at '{}': {error}",
                    path.display(),
                    declared.display()
                )
            })?
            else {
                continue;
            };
            if let Some((target, _)) = unmatched
                .iter()
                .find(|(_, target_id)| *target_id == identity)
            {
                return Err(format!(
                    "restriction '{}' must use the captured target path '{}'",
                    path.display(),
                    target.display()
                ));
            }
        }
        Ok(())
    }
}

fn checked_runner_identity(path: &Path, spelling: &Path) -> io::Result<Option<Identity>> {
    let identity = existing_identity(path)?;
    // For a missing path, GetFullPathNameW can still detect a changed name.
    // Check each missing prefix independently so a trailing dot or space
    // cannot be hidden by a later component.
    if path != spelling
        && (identity != existing_identity(spelling)?
            || (identity.is_none() && std::path::absolute(spelling)? != spelling))
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "path changes after removing the Windows namespace prefix",
        ));
    }
    Ok(identity)
}

fn existing_identity(path: &Path) -> io::Result<Option<Identity>> {
    match filesystem_identity(path) {
        Ok(identity) => Ok(Some(identity)),
        Err(error)
            if matches!(
                error.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
            ) =>
        {
            Ok(None)
        }
        Err(error) => Err(error),
    }
}

fn runner_path(path: &Path) -> Result<Cow<'_, Path>, String> {
    // The pinned companion's normalize_windows_device_path removes only
    // drive and UNC namespace prefixes before resolving permissions.
    let text = path
        .to_str()
        .ok_or("Windows permission path must be UTF-8")?;
    if let Some(rest) = text
        .strip_prefix(r"\\?\")
        .or_else(|| text.strip_prefix(r"\\.\"))
    {
        if let Some(unc) = rest.strip_prefix(r"UNC\") {
            return Ok(Cow::Owned(PathBuf::from(format!(r"\\{unc}"))));
        }
        if let [drive, b':', b'\\' | b'/', ..] = rest.as_bytes()
            && drive.is_ascii_alphabetic()
        {
            return Ok(Cow::Borrowed(Path::new(rest)));
        }
    }
    Ok(Cow::Borrowed(path))
}

fn filesystem_identity(path: &Path) -> io::Result<Identity> {
    // Open the exact spelling. Rust's file APIs may add a verbatim prefix
    // for long paths, which would hide the distinction being checked.
    // FileIdInfo can use a zero-access handle, including on ancestors that
    // permit traversal and deny attribute reads.
    let name: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
    // SAFETY: The name is NUL-terminated. A successful handle is owned below.
    let handle = unsafe {
        CreateFileW(
            name.as_ptr(),
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            null(),
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS,
            null_mut(),
        )
    };
    if handle == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: The handle is valid and is closed by its new owner.
    let handle = unsafe { OwnedHandle::from_raw_handle(handle) };
    let mut info = FILE_ID_INFO::default();
    // SAFETY: The output buffer has the size and layout required by FileIdInfo.
    if unsafe {
        GetFileInformationByHandleEx(
            handle.as_raw_handle(),
            FileIdInfo,
            (&mut info as *mut FILE_ID_INFO).cast(),
            size_of::<FILE_ID_INFO>() as u32,
        )
    } == 0
    {
        return Err(io::Error::last_os_error());
    }
    Ok((info.VolumeSerialNumber, info.FileId.Identifier))
}
