//! Built-in convenience defaults may fail independently of required preparation.

use std::cell::Cell;

use super::process::{ResolverProcess, ResolverStopHandle};

pub(super) enum Failure {
    Unavailable(String),
    Operation(String),
}

impl From<Failure> for String {
    fn from(failure: Failure) -> Self {
        match failure {
            Failure::Unavailable(message) | Failure::Operation(message) => message,
        }
    }
}

/// A failed spawn or confirmed retirement can release an uncontrolled stage for fallback.
pub(super) fn attempt<T>(
    on_started: &dyn Fn(ResolverStopHandle) -> Result<(), String>,
    prepare: impl FnOnce(
        &ResolverProcess,
        &dyn Fn(ResolverStopHandle) -> Result<(), String>,
    ) -> Result<T, String>,
) -> Result<T, Failure> {
    let process = ResolverProcess::new();
    let handle = process.stop_handle();
    let registration_failed = Cell::new(false);
    let result = prepare(&process, &|started| {
        let result = on_started(started);
        registration_failed.set(registration_failed.get() || result.is_err());
        result
    });
    result.map_err(|error| {
        if !registration_failed.get()
            && handle.cleanup_confirmed()
            && handle.control_outcome().is_none()
        {
            Failure::Unavailable(error)
        } else {
            Failure::Operation(error)
        }
    })
}

pub(super) fn resolve<T>(
    label: &str,
    requirements: Vec<String>,
    defaults: Vec<String>,
    mut prepare: impl FnMut(
        Vec<String>,
        &ResolverProcess,
        &dyn Fn(ResolverStopHandle) -> Result<(), String>,
    ) -> Result<T, String>,
    on_started: &dyn Fn(ResolverStopHandle) -> Result<(), String>,
    report: &dyn Fn(String) -> Result<(), String>,
) -> Result<(T, Vec<String>), Failure> {
    let mut prepare = |requirements| {
        attempt(on_started, |process, started| {
            prepare(requirements, process, started)
        })
    };
    match prepare(requirements.clone()) {
        Ok(value) => return Ok((value, requirements)),
        Err(Failure::Unavailable(_)) if !defaults.is_empty() => {}
        Err(error) => return Err(error),
    }
    let mut accepted = requirements
        .into_iter()
        .filter(|requirement| !defaults.contains(requirement))
        .collect::<Vec<_>>();
    let mut value = prepare(accepted.clone())?;
    for requirement in defaults {
        let mut candidate = accepted.clone();
        candidate.push(requirement.clone());
        match prepare(candidate.clone()) {
            Ok(prepared) => {
                value = prepared;
                accepted = candidate;
            }
            Err(Failure::Unavailable(error)) => report(format!(
                "skipping default {label} `{requirement}`: {error}\n"
            ))
            .map_err(Failure::Operation)?,
            Err(error) => return Err(error),
        }
    }
    Ok((value, accepted))
}
