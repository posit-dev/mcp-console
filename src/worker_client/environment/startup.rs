//! Share only complete startup results within one successful runtime discovery.
//! Each session keeps its own resolver, worker, and accepted requirements.

use std::collections::{BTreeSet, HashMap};
use std::sync::{Arc, Mutex};

use super::super::lifecycle::WorkerGeneration;
use super::super::{Client, RResolver, ResolverOwner};
use super::resolution::EnvironmentResolutionFailure;
use super::{Declaration, Environment, PythonEnvironment, RequirementDelta};
use crate::resolver::{ManagedPython, ManagedR};

#[derive(Default)]
pub(in crate::worker_client) struct StartupPackages {
    completed: Mutex<HashMap<StartupRequest, Arc<PreparedPackages>>>,
}

// Explicitly requiring a default changes the resolver's failure policy even
// when the normalized list of packages is unchanged.
#[derive(PartialEq, Eq, Hash)]
struct StartupRequest {
    declaration: Declaration,
    r_defaults: Vec<String>,
    python_defaults: Vec<String>,
    duckdb_defaults: Vec<String>,
}

struct PreparedPackages {
    r: Option<ManagedR>,
    python: Option<ManagedPython>,
    runtime_python: Option<crate::local_runtime::Python>,
    duckdb_extensions: BTreeSet<String>,
    native_duckdb: BTreeSet<String>,
}

impl Client {
    pub(in crate::worker_client) fn resolve_prestart_environment(
        &self,
        generation: &WorkerGeneration,
        environment: &Environment,
        delta: RequirementDelta,
    ) -> Result<Environment, EnvironmentResolutionFailure> {
        let resolution = self.resolution(generation, ResolverOwner::Preparation);
        let Some(resolver) = environment.pending_packages() else {
            return resolution.prepare_environment(environment, delta);
        };

        let packages = &self.0.startup_packages.completed;
        let key = delta.startup_request();
        let cached = packages
            .lock()
            .expect("startup package lock")
            .get(&key)
            .cloned();
        if let Some(packages) = cached {
            self.ensure_startup(generation)
                .map_err(EnvironmentResolutionFailure::Operation)?;
            // A previous attempt in this session may have failed to retire.
            #[cfg(any(unix, windows))]
            resolver
                .check_ready()
                .map_err(EnvironmentResolutionFailure::Host)?;
            return Ok(packages.apply(environment));
        }

        // Overlapping misses run independently. An error or a skipped default
        // must leave the next session free to prepare the whole declaration.
        let prepared = resolution.prepare_environment(environment, delta)?;
        let complete = if matches!(environment.python, Some(PythonEnvironment::Pending(_))) {
            // Standalone Python discovers its default extensions during preparation.
            prepared.declaration() == prepared.startup_declaration()
        } else {
            // Installed libraries can match an empty declaration even when
            // preparation failed. Only share a managed R library.
            prepared.r.is_some() && prepared.declaration() == key.declaration
        };
        if complete {
            let result = Arc::new(PreparedPackages::capture(&prepared));
            packages
                .lock()
                .expect("startup package lock")
                .entry(key)
                .or_insert(result);
        }
        Ok(prepared)
    }
}

impl RequirementDelta {
    fn startup_request(&self) -> StartupRequest {
        let python = self.python_candidate.clone().unwrap_or_default();
        StartupRequest {
            declaration: Declaration {
                r: self.r_requirements.clone(),
                python: python.packages,
                python_version: python.python_version,
                exclude_newer: python.exclude_newer,
                duckdb: self.duckdb_extensions.iter().cloned().collect(),
            },
            r_defaults: self.r_defaults.clone(),
            python_defaults: self.python_defaults.clone(),
            duckdb_defaults: self.duckdb_defaults.clone(),
        }
    }
}

impl Environment {
    pub(super) fn configure_r_resolver(
        &mut self,
    ) -> Option<crate::resolver::execution::PythonConfiguration> {
        let RResolver::Pending(setup) = &self.r_resolver else {
            return None;
        };
        let python = setup.python_resolver.clone();
        self.r_resolver = RResolver::Configured(setup.bootstrap.clone());
        python
    }
}

impl PreparedPackages {
    fn capture(environment: &Environment) -> Self {
        Self {
            r: environment.r.clone(),
            python: environment
                .python
                .as_ref()
                .and_then(PythonEnvironment::managed)
                .cloned(),
            runtime_python: environment
                .local_runtime
                .as_ref()
                .expect("built-in runtime")
                .python
                .clone(),
            duckdb_extensions: environment.duckdb_extensions.clone(),
            native_duckdb: environment.startup.native_duckdb.clone(),
        }
    }

    fn apply(&self, environment: &Environment) -> Environment {
        let mut prepared = environment.clone();
        let python = prepared.configure_r_resolver();
        if let Some(selected) = &self.python {
            let resolver = match &environment.python {
                Some(PythonEnvironment::Pending(resolver)) => resolver.clone(),
                _ => python.expect("managed Python resolver"),
            };
            prepared.python = Some(PythonEnvironment::Managed {
                selected: selected.clone(),
                resolver,
            });
        }
        prepared.r = self.r.clone();
        prepared
            .local_runtime
            .as_mut()
            .expect("built-in runtime")
            .python = self.runtime_python.clone();
        prepared.duckdb_extensions = self.duckdb_extensions.clone();
        prepared.startup.native_duckdb = self.native_duckdb.clone();
        prepared
    }
}
