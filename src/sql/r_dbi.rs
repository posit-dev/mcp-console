use crate::r_bridge::EvaluationOutcome;

const SQL_BRIDGE_SOURCE: &str = include_str!("bridge.R");

#[allow(clippy::result_large_err)]
#[harp::register]
pub extern "C-unwind" fn mcp_console_duckdb_extension_directory() -> harp::Result<libr::SEXP> {
    let directory =
        super::duckdb_extension_directory().map_err(|error| harp::anyhow!("{error}"))?;
    Ok(harp::object::RObject::from(directory).sexp)
}

#[allow(clippy::result_large_err)]
#[harp::register]
pub extern "C-unwind" fn mcp_console_managed_duckdb_directory() -> harp::Result<libr::SEXP> {
    use harp::object::RObject;
    let directory = super::managed_duckdb_directory().map_err(|error| harp::anyhow!("{error}"))?;
    Ok(directory
        .as_deref()
        .map_or_else(RObject::null, RObject::from)
        .sexp)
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

    pub(super) fn initialize() -> Result<Self, String> {
        crate::r_bridge::Bridge::initialize(SQL_BRIDGE_SOURCE, "SQL").map(Self)
    }

    pub(super) fn try_evaluate(&self, source: &str) -> Result<bool, String> {
        match self.0.evaluate_outcome(source)? {
            EvaluationOutcome::Complete => {}
            EvaluationOutcome::NotHandled => return Ok(false),
            EvaluationOutcome::Error(message) => crate::worker::record_execution_error(
                crate::worker_protocol::ExecutionError::new("SQLError", message),
            ),
            EvaluationOutcome::Interrupted => crate::worker::record_execution_error(
                crate::worker_protocol::ExecutionError::new("KeyboardInterrupt", ""),
            ),
        }
        Ok(true)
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
