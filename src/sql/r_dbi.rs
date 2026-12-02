use crate::r_bridge::EvaluationOutcome;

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

pub(super) struct Backend(crate::r_bridge::Bridge);

pub(super) enum ManagedStartup {
    Ready(Option<crate::resolver::RDuckdbBuild>),
    Unavailable,
    Interrupted,
}

impl Backend {
    pub(super) fn initialize_source(&self, source: &str) -> Result<bool, String> {
        let outcome = self.0.call1_string(c"initialize_connection", source)?;
        if outcome.as_deref() == Some("interrupted") {
            crate::worker::record_bootstrap_interrupt();
        }
        Ok(outcome.as_deref() == Some("ready"))
    }

    pub(super) fn initialize_managed(&self) -> Result<ManagedStartup, String> {
        let result = crate::r_environment::without_automatic_resolution(|| {
            self.0.call0_strings(c"initialize_managed_connection")
        })?;
        match result.as_slice() {
            [status] if status == "ready" => Ok(ManagedStartup::Ready(None)),
            [status] if status == "unavailable" => Ok(ManagedStartup::Unavailable),
            [status] if status == "interrupted" => Ok(ManagedStartup::Interrupted),
            [library_version, source_id, platform] => {
                Ok(ManagedStartup::Ready(Some(crate::resolver::RDuckdbBuild {
                    library_version: library_version.clone(),
                    source_id: source_id.clone(),
                    platform: platform.clone(),
                })))
            }
            _ => Err("SQL DBI bridge returned an invalid initialization result".into()),
        }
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
