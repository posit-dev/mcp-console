use crate::r_bridge::EvaluationOutcome;
use libr::SEXP;

const SQL_BRIDGE_SOURCE: &str = include_str!("bridge.R");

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

#[allow(clippy::result_large_err)]
#[harp::register]
pub extern "C-unwind" fn mcp_console_sql_publish_result(text: SEXP) -> harp::Result<libr::SEXP> {
    if !crate::worker::text_results() {
        return Ok(harp::object::RObject::from(false).sexp);
    }
    let text = String::try_from(harp::object::RObject::view(text))?;
    crate::worker::emit_output(
        crate::worker_protocol::ConsoleChannel::Result,
        text.as_bytes(),
    );
    Ok(harp::object::RObject::from(true).sexp)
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
        let error = match self.0.evaluate_outcome(source)? {
            EvaluationOutcome::Complete => return Ok(()),
            EvaluationOutcome::Error(message) => {
                crate::worker_protocol::ExecutionError::new("SQLError", message)
            }
            EvaluationOutcome::Interrupted => {
                crate::worker_protocol::ExecutionError::new("KeyboardInterrupt", "")
            }
        };
        crate::worker::record_execution_error(error);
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
