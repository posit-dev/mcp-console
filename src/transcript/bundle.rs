//! Bundle writes stay relative to a pinned recording directory, including when
//! submitted code can modify the managed tree. Never reopen an ambient path.
use cap_std::fs::{Dir, DirBuilder, OpenOptions};
use std::fs::File;
use std::io::{self, Read, Seek, Write};
use std::path::{Component, Path, PathBuf};

pub(super) struct Root(pub(super) Dir);

/// Startup images can precede the first note or source. Keep the original
/// bytes in one anonymous file for that worker, under the raw image limits.
/// Reopening the raw paths later could copy files replaced by submitted code.
pub(super) struct PendingImages {
    spool: File,
    entries: Vec<(String, u64)>,
}

impl PendingImages {
    pub(super) fn new() -> Result<Self, String> {
        Ok(Self {
            spool: tempfile::tempfile().map_err(|e| e.to_string())?,
            entries: Vec::new(),
        })
    }

    pub(super) fn append(&mut self, name: String, data: &[u8]) -> Result<(), String> {
        self.spool.write_all(data).map_err(|e| e.to_string())?;
        self.entries.push((name, data.len() as u64));
        Ok(())
    }

    pub(super) fn publish(mut self, root: &Root, session: u64) -> Result<(), String> {
        self.spool.rewind().map_err(|e| e.to_string())?;
        for (name, length) in self.entries {
            root.write_image(session, &name, &mut self.spool, length)?;
        }
        Ok(())
    }
}

pub(super) fn session_path(id: u64) -> PathBuf {
    Path::new("sessions").join(format!("session-{id:03}"))
}

pub(super) fn image_name(id: u64, mime_type: &str) -> String {
    let extension = match mime_type {
        "image/png" => "png",
        "image/jpeg" => "jpg",
        _ => "bin",
    };
    format!("image-{id:06}.{extension}")
}

impl Root {
    pub(super) fn open(path: &Path) -> io::Result<Self> {
        // Pin the recording root at creation. Later bundle writes use
        // the directory capability even if the ambient path changes.
        if !std::fs::symlink_metadata(path)?.file_type().is_dir() {
            return Err(io::Error::other("recording root is not a directory"));
        }
        Dir::open_ambient_dir(path, cap_std::ambient_authority()).map(Self)
    }

    fn directory(&self, relative: &Path) -> io::Result<Dir> {
        let mut directory = self.0.try_clone()?;
        for component in relative.components() {
            let Component::Normal(name) = component else {
                return Err(io::Error::other("bundle paths must be relative components"));
            };
            match directory.symlink_metadata(name) {
                Ok(metadata) if metadata.is_dir() && !metadata.is_symlink() => {}
                Ok(_) => return Err(io::Error::other("bundle directory was replaced")),
                Err(error) if error.kind() == io::ErrorKind::NotFound => {
                    let mut options = DirBuilder::new();
                    #[cfg(unix)]
                    {
                        use cap_std::fs::DirBuilderExt as _;
                        options.mode(0o700);
                    }
                    directory.create_dir_with(name, options.recursive(false))?;
                }
                Err(error) => return Err(error),
            }
            // Even a concurrent replacement cannot make cap-std traverse out
            // of this pinned parent. Windows also pins directory names.
            directory = directory.open_dir(name)?;
        }
        Ok(directory)
    }

    pub(super) fn session(&self, session: u64) -> io::Result<Dir> {
        self.directory(&session_path(session))
    }

    pub(super) fn write_image(
        &self,
        session: u64,
        name: &str,
        data: impl Read,
        length: u64,
    ) -> Result<(), String> {
        let images = session_path(session).join("images");
        let mut file = self
            .directory(&images)
            .and_then(|dir| create_file(&dir, name))
            .map_err(|e| format!("failed to create {}: {e}", images.join(name).display()))?;
        if io::copy(&mut data.take(length), &mut file).map_err(|e| e.to_string())? != length {
            return Err("incomplete image during bundle publication".into());
        }
        file.flush().map_err(|e| e.to_string())?;
        super::files::make_read_only(&file)
    }
}

pub(super) fn create_file(directory: &Dir, name: impl AsRef<Path>) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use cap_std::fs::OpenOptionsExt as _;
        options.mode(0o600);
    }
    directory
        .open_with(name, &options)
        .map(|file| file.into_std())
}

pub(super) fn replace_source(directory: &Dir, bytes: &[u8]) -> Result<(), String> {
    let temporary = ".transcript.qmd.tmp";
    let result = (|| {
        let mut file = create_file(directory, temporary)?;
        file.write_all(bytes)?;
        file.flush()?;
        drop(file);
        directory.rename(temporary, directory, "session.qmd")
    })();
    if result.is_err() {
        let _ = directory.remove_file(temporary);
    }
    result.map_err(|e| e.to_string())
}

/// Advertise the planned host paths without consulting the writer or opening
/// a file. JSON strings preserve native separators, quotes and line breaks.
pub(super) fn notice(directory: &Path, id: u64, session: &str) -> rmcp::model::ContentBlock {
    fn encode(value: impl serde::Serialize) -> String {
        serde_json::to_string(&value)
            .expect("UTF-8 recording location")
            .replace('\u{85}', "\\u0085")
            .replace('\u{2028}', "\\u2028")
            .replace('\u{2029}', "\\u2029")
    }
    let bundle = directory.join(session_path(id));
    let text = format!(
        "Planned session bundle on the Console host: {}\nSource: {}\nReport: {}\nSession: {}\nFiles may still be in progress or unavailable if recording fails. These paths grant no filesystem access.\n",
        encode(&bundle),
        encode(bundle.join("session.qmd")),
        encode(bundle.join("session.md")),
        encode(session),
    );
    let mut meta = rmcp::model::MetaObject::new();
    meta.insert(super::BUNDLE_META.into(), serde_json::Value::Bool(true));
    rmcp::model::ContentBlock::Text(rmcp::model::TextContent::new(text).with_meta(meta))
}
