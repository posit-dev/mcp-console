mod py_dbapi;
mod r_dbi;

use crate::worker::{emit_output, record_execution_error};
use crate::worker_protocol::{ConsoleChannel, ExecutionError};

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
    // Only workers launched with installed R libraries have a choice of
    // default. Startup source can defer that choice until the first reset.
    static DEFAULT_PENDING: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    // Either provider can run a callback that selects a connection, including
    // before the Python adapter exists. Only explicit selections advance this.
    static SELECTION_EPOCH: std::cell::Cell<u64> = const { std::cell::Cell::new(0) };
}

fn selection_changed() {
    SELECTION_EPOCH.set(SELECTION_EPOCH.get() + 1);
}

pub(crate) fn select_python_connection() -> Result<(), String> {
    close_r_result()?;
    selection_changed();
    Ok(())
}

fn close_r_result() -> Result<(), String> {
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

#[derive(PartialEq, Eq)]
pub(crate) enum ManagedStartup {
    Ready,
    Reselected,
    Unavailable,
    Interrupted,
}

fn r_backend() -> Result<std::rc::Rc<r_dbi::Backend>, String> {
    crate::worker::ensure_r()?;
    R_BACKEND
        .with(|slot| slot.get().cloned())
        .ok_or("R SQL backend is unavailable".into())
}

// Setup can reenter the native helpers. Claim the choice before entering
// either interpreter and keep it pending until a catalog actually opens.
fn initialize_default() -> Result<ManagedStartup, String> {
    if !crate::worker::r_available() {
        return crate::python::initialize_managed_sql();
    }
    let pending = DEFAULT_PENDING.replace(false);
    let selection = SELECTION_EPOCH.get();
    let mut outcome = r_backend().and_then(|backend| backend.initialize_managed());
    if pending
        && selection == SELECTION_EPOCH.get()
        && matches!(outcome, Ok(ManagedStartup::Unavailable))
    {
        outcome = crate::python::initialize_managed_sql();
    }
    DEFAULT_PENDING.set(pending && !matches!(outcome, Ok(ManagedStartup::Ready)));
    match outcome? {
        ManagedStartup::Ready | ManagedStartup::Unavailable
            if selection != SELECTION_EPOCH.get() =>
        {
            Ok(ManagedStartup::Reselected)
        }
        outcome => Ok(outcome),
    }
}

pub(crate) fn resolve_default() -> Result<ManagedStartup, String> {
    if !DEFAULT_PENDING.get() {
        return Ok(ManagedStartup::Ready);
    }
    // Warmup is optional. A caller requesting the default needs a working
    // provider or a diagnostic, never a second open in the same request.
    match initialize_default()? {
        ManagedStartup::Unavailable => Err("Could not open DuckDB in R or Python".into()),
        outcome => Ok(outcome),
    }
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
    pub(crate) fn initialize(&self) -> Result<(), String> {
        if initialize_default()? == ManagedStartup::Interrupted {
            emit_output(ConsoleChannel::Diagnostic, b"KeyboardInterrupt\n");
            crate::worker::record_bootstrap_interrupt();
        }
        Ok(())
    }

    pub(crate) fn initialize_r_source(&self, source: &str) -> Result<bool, String> {
        r_backend()?.initialize_source(source)
    }

    pub(crate) fn new() -> Self {
        // A prepared R library owns its catalog's extension installs.
        DEFAULT_PENDING.set(
            crate::worker::r_available() && std::env::var_os("MCP_CONSOLE_R_LIBRARY").is_none(),
        );
        Self {
            startup_failure: None,
        }
    }

    pub(crate) fn withhold_startup(&mut self, message: Option<String>) {
        self.startup_failure = message;
    }

    pub(crate) fn evaluate(&mut self, source: &str) -> Result<(), String> {
        close_r_result()?;
        if let Some(message) = &self.startup_failure {
            record_execution_error(ExecutionError::new("SQLStartupError", message.clone()));
            emit_output(
                ConsoleChannel::Diagnostic,
                format!("Error: SQL unavailable: {message}; explicit restart required\n")
                    .as_bytes(),
            );
            return Ok(());
        }
        if DEFAULT_PENDING.get() && crate::python::sql_unselected_before_python()? {
            match resolve_default() {
                Ok(ManagedStartup::Interrupted) => {
                    record_execution_error(ExecutionError::new("KeyboardInterrupt", ""));
                    emit_output(ConsoleChannel::Diagnostic, b"KeyboardInterrupt\n");
                    return Ok(());
                }
                Err(message) => {
                    emit_output(
                        ConsoleChannel::Diagnostic,
                        format!("Error: {message}\n").as_bytes(),
                    );
                    record_execution_error(ExecutionError::new("SQLStartupError", message));
                    return Ok(());
                }
                Ok(_) => {}
            }
        }
        match py_dbapi::dispatch(source)? {
            py_dbapi::Provider::Handled => Ok(()),
            provider @ (py_dbapi::Provider::Managed | py_dbapi::Provider::R) => {
                let r_dbi = r_backend()?;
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
