use crate::r_bridge::EvaluationOutcome;

const SQL_BRIDGE_SOURCE: &str = include_str!("bridge.R");

#[allow(clippy::result_large_err)]
#[harp::register]
pub extern "C-unwind" fn mcp_console_managed_duckdb_directory() -> harp::Result<libr::SEXP> {
    use harp::object::RObject;
    let Some(parent) = crate::worker::managed_tempdir() else {
        return Ok(RObject::null().sexp);
    };
    let directory = std::path::Path::new(parent).join("mcp-console-duckdb");
    // Create the filesystem path without translating it through R's locale.
    match std::fs::create_dir(&directory) {
        Ok(()) => {}
        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists && directory.is_dir() => {}
        Err(error) => {
            return Err(harp::anyhow!(
                "cannot create managed DuckDB storage at {}: {error}",
                directory.display()
            ));
        }
    }
    let directory = directory
        .to_str()
        .expect("directory built from a UTF-8 managed tempdir");
    Ok(RObject::from(directory).sexp)
}

pub(super) struct Backend(crate::r_bridge::Bridge);

impl Backend {
    pub(super) fn initialize_source(&self, source: &str) -> Result<bool, String> {
        let outcome = self.0.call1_string(c"initialize_connection", source)?;
        if outcome.as_deref() == Some("interrupted") {
            crate::worker::record_bootstrap_interrupt();
        }
        Ok(outcome.as_deref() == Some("ready"))
    }

    pub(super) fn initialize_managed(&self) -> Result<(), String> {
        let outcome = crate::r_environment::without_automatic_resolution(|| {
            self.0.call0_integer(c"initialize_managed_connection")
        })?;
        if outcome == -1 {
            crate::worker::record_bootstrap_interrupt();
        }
        Ok(())
    }

    pub(super) fn initialize() -> Result<Self, String> {
        crate::r_bridge::Bridge::initialize(SQL_BRIDGE_SOURCE, "SQL").map(Self)
    }

    pub(super) fn evaluate(&self, source: &str) -> Result<(), String> {
        match self.0.evaluate_outcome(source)? {
            EvaluationOutcome::Complete => {}
            EvaluationOutcome::Error(message) => crate::worker::record_execution_error(
                crate::worker_protocol::ExecutionError::new("SQLError", message),
            ),
            EvaluationOutcome::Interrupted => crate::worker::record_execution_error(
                crate::worker_protocol::ExecutionError::new("KeyboardInterrupt", ""),
            ),
        }
        Ok(())
    }

    pub(super) fn close_result(&self) -> Result<(), String> {
        self.0.call0_integer(c"close_last_result").map(|_| ())
    }

    pub(super) fn restore_managed(&self) -> Result<(), String> {
        match self.0.call0_integer(c"restore_managed_connection")? {
            1 => Ok(()),
            _ => Err("SQL DBI bridge did not restore managed DuckDB".to_string()),
        }
    }
}
