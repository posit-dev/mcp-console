mod py_dbapi;
mod r_dbi;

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

#[derive(Default)]
pub(crate) struct Startup {
    pub(crate) installed_r: Option<crate::resolver::RDuckdbBuild>,
    pub(crate) python_fallback: Option<crate::resolver::PythonDuckdbBuild>,
}

impl Bridge {
    pub(crate) fn initialize(&self) -> Result<Startup, String> {
        if crate::worker::r_available() {
            match self.r_backend()?.initialize_managed()? {
                r_dbi::ManagedStartup::Ready(installed_r) => {
                    return Ok(Startup {
                        installed_r,
                        python_fallback: None,
                    });
                }
                r_dbi::ManagedStartup::Interrupted => {
                    crate::worker::record_bootstrap_interrupt();
                    return Ok(Startup::default());
                }
                r_dbi::ManagedStartup::Unavailable => {}
            }
        }
        Ok(Startup {
            installed_r: None,
            python_fallback: crate::python::initialize_managed_sql()?,
        })
    }

    pub(crate) fn initialize_r_source(&self, source: &str) -> Result<bool, String> {
        self.r_backend()?.initialize_source(source)
    }

    pub(crate) fn new() -> Self {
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
        match py_dbapi::dispatch(source)? {
            py_dbapi::Provider::Handled => Ok(()),
            provider @ (py_dbapi::Provider::Managed | py_dbapi::Provider::R) => {
                let r_dbi = self.r_backend()?;
                if matches!(provider, py_dbapi::Provider::Managed) {
                    r_dbi.restore_managed()?;
                }
                r_dbi.evaluate(source)
            }
        }
    }
}

pub(crate) fn install_python_runtime() -> Result<bool, String> {
    py_dbapi::install_runtime()
}
