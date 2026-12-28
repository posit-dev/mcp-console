mod py_dbapi;
mod r_dbi;

static EXTENSION_DIRECTORY: std::sync::OnceLock<std::ffi::OsString> = std::sync::OnceLock::new();

pub(crate) fn duckdb_extension_directory() -> Result<&'static str, String> {
    EXTENSION_DIRECTORY
        .get()
        .expect("SQL bridge created before managed connection setup")
        .to_str()
        .ok_or_else(|| "DuckDB extension directory is not UTF-8".into())
}

pub(crate) fn managed_duckdb_directory() -> Result<Option<String>, String> {
    let Some(parent) = crate::worker::managed_tempdir() else {
        return Ok(None);
    };
    let directory = std::path::Path::new(parent).join("mcp-console-duckdb");
    // Create the directory using the runner's path, independent of runtime locale.
    match std::fs::create_dir(&directory) {
        Ok(()) => {}
        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists && directory.is_dir() => {}
        Err(error) => {
            return Err(format!(
                "cannot create managed DuckDB storage at {}: {error}",
                directory.display()
            ));
        }
    }
    Ok(Some(
        directory
            .to_str()
            .expect("directory built from a UTF-8 managed tempdir")
            .to_owned(),
    ))
}

thread_local! {
    static R_BACKEND: std::cell::OnceCell<std::rc::Rc<r_dbi::Backend>> = const { std::cell::OnceCell::new() };
}

pub(crate) fn close_r_result() -> Result<(), String> {
    let backend = R_BACKEND.with(|slot| slot.get().cloned());
    if let Some(backend) = backend {
        backend.close_result()?;
    }
    Ok(())
}

pub(crate) fn attach_r() -> Result<(), String> {
    let backend = std::rc::Rc::new(r_dbi::Backend::initialize()?);
    R_BACKEND
        .with(|slot| slot.set(backend))
        .map_err(|_| "R SQL backend already attached".to_string())
}

/// Worker-facing SQL runtime router.
///
/// R DBI connections stay in embedded R, while Python DB-API connections stay
/// in CPython. Rust chooses the active provider for each SQL cell without
/// converting connection objects or result rows between the runtimes.
pub(crate) struct Bridge {
    startup_failure: Option<String>,
}

impl Bridge {
    pub(crate) fn initialize_r_source(&self, source: &str) -> Result<bool, String> {
        self.r_backend()?.initialize_source(source)
    }

    pub(crate) fn new() -> Self {
        // Both providers must open the resolver's cache even if a profile,
        // site hook or earlier cell changes the environment before first use.
        EXTENSION_DIRECTORY
            .set(
                std::env::var_os(crate::local_runtime::DUCKDB_EXTENSION_DIRECTORY)
                    .unwrap_or_default(),
            )
            .expect("one SQL bridge per worker");
        Self {
            startup_failure: None,
        }
    }

    pub(crate) fn withhold_startup(&mut self, message: Option<String>) {
        self.startup_failure = message;
    }

    fn r_backend(&self) -> Result<std::rc::Rc<r_dbi::Backend>, String> {
        crate::worker::ensure_r()?;
        R_BACKEND
            .with(|slot| slot.get().cloned())
            .ok_or("R SQL backend is unavailable".into())
    }

    pub(crate) fn evaluate(&mut self, source: &str) -> Result<(), String> {
        close_r_result()?;
        if let Some(message) = &self.startup_failure {
            crate::worker::record_execution_error(crate::worker_protocol::ExecutionError::new(
                "SQLStartupError",
                message.clone(),
            ));
            crate::worker::emit_output(
                crate::worker_protocol::ConsoleChannel::Diagnostic,
                format!("Error: SQL unavailable: {message}; explicit restart required\n")
                    .as_bytes(),
            );
            return Ok(());
        }
        loop {
            match py_dbapi::dispatch(source)? {
                py_dbapi::Provider::Handled => return Ok(()),
                provider @ (py_dbapi::Provider::Managed | py_dbapi::Provider::R) => {
                    let r_dbi = self.r_backend()?;
                    if matches!(provider, py_dbapi::Provider::Managed) {
                        r_dbi.restore_managed()?;
                    }
                    // Only opening R's managed connection can change the provider
                    // here. It happens once, before any driver sees the statement.
                    if r_dbi.try_evaluate(source)? {
                        return Ok(());
                    }
                }
            }
        }
    }
}

pub(crate) fn install_python_runtime() -> Result<bool, String> {
    py_dbapi::install_runtime()
}
