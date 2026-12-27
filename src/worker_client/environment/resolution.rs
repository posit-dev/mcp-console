use super::super::lifecycle::WorkerGeneration;
use super::super::{Client, RResolver, ResolverOwner};
use super::requirements::RequirementDelta;
use super::state::{Environment, PythonEnvironment};

use crate::resolver::preparation::RLibraryFallback;

enum PythonPreparation<'a> {
    StartupDefaults(Vec<String>),
    Live(&'a std::path::Path),
}

#[derive(Clone)]
pub(in crate::worker_client) enum EnvironmentResolutionFailure {
    Host(String),
    Interrupted(String),
    Cancelled(String),
    Operation(String),
}

impl EnvironmentResolutionFailure {
    pub(in crate::worker_client) fn into_message(self) -> String {
        match self {
            Self::Host(message)
            | Self::Interrupted(message)
            | Self::Cancelled(message)
            | Self::Operation(message) => message,
        }
    }
}

fn classify_resolver_result<T>(
    result: Result<T, String>,
    handle: Option<&crate::resolver::ResolverStopHandle>,
) -> Result<T, EnvironmentResolutionFailure> {
    result.map_err(|message| {
        if handle.is_some_and(|handle| !handle.cleanup_confirmed()) {
            EnvironmentResolutionFailure::Operation(message)
        } else {
            match handle
                .and_then(|handle| handle.terminal_report())
                .and_then(|report| report.control)
            {
                Some(crate::resolver::ResolverControlOutcome::Interrupted) => {
                    EnvironmentResolutionFailure::Interrupted(message)
                }
                Some(crate::resolver::ResolverControlOutcome::Cancelled) => {
                    EnvironmentResolutionFailure::Cancelled(message)
                }
                None => EnvironmentResolutionFailure::Host(message),
            }
        }
    })
}

impl Client {
    // Compare explicit requirements with the accepted baseline. Best-effort
    // startup can omit packages and extensions from the configured defaults.
    pub(in crate::worker_client) fn initial_requirement_delta(
        &self,
        generation: &WorkerGeneration,
        environment: &mut Environment,
        requirements: super::Requirements,
    ) -> Result<RequirementDelta, EnvironmentResolutionFailure> {
        use EnvironmentResolutionFailure::Operation;
        if matches!(environment.python, Some(PythonEnvironment::Pending(_))) {
            let baseline =
                RequirementDelta::calculate(environment, Default::default()).map_err(Operation)?;
            *environment = self.resolve_prestart_environment(generation, environment, baseline)?;
            self.publish_requirements(environment);
        }
        RequirementDelta::calculate(environment, requirements).map_err(Operation)
    }

    pub(super) fn resolution<'a>(
        &'a self,
        generation: &'a WorkerGeneration,
        owner: ResolverOwner,
    ) -> Resolution<'a> {
        Resolution {
            client: self,
            generation,
            owner,
        }
    }
}

pub(super) struct Resolution<'a> {
    client: &'a Client,
    generation: &'a WorkerGeneration,
    owner: ResolverOwner,
}

impl Resolution<'_> {
    pub(super) fn call<T>(
        &self,
        run: impl FnOnce(
            &dyn Fn(crate::resolver::ResolverStopHandle) -> Result<(), String>,
        ) -> Result<T, String>,
    ) -> Result<T, EnvironmentResolutionFailure> {
        use EnvironmentResolutionFailure::Operation;
        self.client
            .ensure_startup(self.generation)
            .map_err(Operation)?;
        let handle = std::cell::RefCell::new(None);
        let result = run(&|current| {
            handle.replace(Some(current.clone()));
            self.client
                .register_resolver_stop_handle(self.generation, self.owner, current)
        });
        let handle = handle.into_inner();
        self.client
            .clear_resolver_stop_handle(self.generation)
            .map_err(Operation)?;
        let result = classify_resolver_result(result, handle.as_ref())?;
        self.client
            .ensure_startup(self.generation)
            .map_err(Operation)?;
        Ok(result)
    }

    pub(super) fn prepare_environment(
        &self,
        environment: &Environment,
        delta: RequirementDelta,
    ) -> Result<Environment, EnvironmentResolutionFailure> {
        if let Some(PythonEnvironment::Pending(resolver)) = &environment.python {
            let mut prepared = environment.clone();
            let runtime = prepared.local_runtime.as_mut().expect("built-in runtime");
            let manifest = prepared.startup.python.manifest(runtime.python_sql());
            let defaults = if prepared.startup.python.packages.is_none() {
                manifest.packages.clone()
            } else {
                Vec::new()
            };
            let selected = self.resolve_managed_python_host(
                manifest,
                resolver,
                None,
                PythonPreparation::StartupDefaults(defaults),
            )?;
            let inspected = self.inspect_managed_python(&selected, resolver)?;
            runtime.python = Some(crate::local_runtime::Python {
                selected: Box::new(inspected),
                explicit: None,
                managed: true,
                duckdb_extension_directory: self.client.0.duckdb_extension_directory.clone(),
            });
            if runtime.python_sql()
                && let Some(extensions) = self.call(|started| {
                    runtime.prepare_default_duckdb_extensions(&selected, resolver, started)
                })?
            {
                prepared.startup.native_duckdb = crate::local_runtime::DEFAULT_DUCKDB_EXTENSIONS
                    .iter()
                    .map(|extension| (*extension).into())
                    .collect();
                prepared.duckdb_extensions = extensions;
            }
            prepared.python = Some(PythonEnvironment::Managed {
                selected,
                resolver: resolver.clone(),
            });
            return Ok(prepared);
        }
        let RequirementDelta {
            duckdb_extensions,
            duckdb_changed,
            python_additions: _,
            restart_required: _,
            python_candidate,
            r_requirements,
            r_changed,
            r_defaults,
            python_defaults,
            duckdb_defaults,
        } = delta;
        let mut environment = environment.clone();
        let python_only = environment
            .local_runtime
            .as_ref()
            .is_some_and(crate::local_runtime::Selection::python_only);
        let python_changed = python_candidate.is_some();
        let early_resolver = match &environment.r_resolver {
            RResolver::Pending(setup) => setup.python_resolver.as_ref(),
            _ => match environment.python.as_ref() {
                Some(PythonEnvironment::Managed { resolver, .. }) => Some(resolver),
                _ => None,
            },
        };
        let early_python = match (&python_candidate, early_resolver) {
            (Some(candidate), Some(resolver)) if resolver.has_uv() => {
                Some(self.resolve_managed_python_host(
                    candidate.clone(),
                    resolver,
                    None,
                    PythonPreparation::StartupDefaults(python_defaults.clone()),
                )?)
            }
            _ => None,
        };
        // A package explicitly requested at startup (including a built-in default)
        // must be prepared before the cell can run. Only initial defaults may
        // use installed R in an ordinary session. Installation warmup needs
        // the managed library itself to populate the cache.
        let pending = matches!(environment.r_resolver, RResolver::Pending(_));
        let fallback = if pending
            && !crate::warmup::trusted_preparation()
            && r_requirements
                .iter()
                .all(|package| r_defaults.contains(package))
            && duckdb_extensions
                .iter()
                .all(|extension| duckdb_defaults.contains(extension))
        {
            RLibraryFallback::UseInstalled {
                require_tooling: environment.startup.r_resolution.requires_r_tooling(),
            }
        } else {
            RLibraryFallback::RequireManaged
        };
        let pending_python = environment.configure_r_resolver();
        // After fallback, even an empty R declaration needs a managed library
        // to prepare the replacement worker's extensions.
        let prepare_r = r_changed
            || (!duckdb_extensions.is_empty()
                && environment.r.is_none()
                && matches!(environment.r_resolver, RResolver::Configured(_)));
        if prepare_r {
            environment.r = self.prepare_r_library(
                &environment.r_resolver,
                r_requirements,
                r_defaults,
                fallback,
            )?;
        }
        let duckdb_extensions = if pending && environment.r.is_none() {
            // A startup fallback has no managed library to prepare optional extensions.
            Default::default()
        } else if !python_only && !duckdb_extensions.is_empty() && (duckdb_changed || prepare_r) {
            self.resolve_duckdb_extensions(
                environment.r.as_slice(),
                &duckdb_extensions.iter().cloned().collect::<Vec<_>>(),
                &duckdb_defaults,
            )?
            .into_iter()
            .collect()
        } else {
            duckdb_extensions
        };
        if let Some(candidate) = python_candidate {
            let mut resolver = match pending_python {
                Some(resolver) => resolver,
                None => environment
                    .python
                    .as_ref()
                    .ok_or_else(|| {
                        EnvironmentResolutionFailure::Operation(
                            "managed Python environment is unavailable".to_string(),
                        )
                    })?
                    .managed_parts()
                    .map_err(EnvironmentResolutionFailure::Operation)?
                    .1
                    .clone(),
            };
            let selected = if let Some(selected) = early_python {
                selected
            } else {
                self.resolve_managed_python_host(
                    candidate,
                    &resolver,
                    environment.r.as_ref(),
                    PythonPreparation::StartupDefaults(python_defaults),
                )?
            };
            resolver.set_resolved_uv();
            if !environment.custom_worker {
                let inspected = self.inspect_managed_python(&selected, &resolver)?;
                let runtime = environment
                    .local_runtime
                    .as_mut()
                    .expect("built-in environment retains runtime capabilities");
                if let Some(python) = &mut runtime.python {
                    *python.selected = inspected;
                } else {
                    runtime.python = Some(crate::local_runtime::Python {
                        selected: Box::new(inspected),
                        explicit: None,
                        managed: true,
                        duckdb_extension_directory: None,
                    });
                }
            }
            environment.python = Some(PythonEnvironment::Managed { selected, resolver });
        }
        let duckdb_extensions =
            if python_only && !duckdb_extensions.is_empty() && (duckdb_changed || python_changed) {
                self.resolve_python_duckdb_extensions_for_environment(
                    &environment,
                    &duckdb_extensions.iter().cloned().collect::<Vec<_>>(),
                    &duckdb_defaults,
                )?
                .into_iter()
                .collect()
            } else {
                duckdb_extensions
            };
        environment.duckdb_extensions = duckdb_extensions;
        Ok(environment)
    }

    /// Reuse the inspection committed with this generation's managed selection.
    pub(super) fn current_managed_python(
        &self,
        environment: &Environment,
        current: &crate::resolver::ManagedPython,
        resolver: &crate::resolver::execution::PythonConfiguration,
    ) -> Result<crate::python::NativePython, EnvironmentResolutionFailure> {
        match environment
            .local_runtime
            .as_ref()
            .and_then(|runtime| runtime.python.as_ref())
        {
            Some(python) => Ok((*python.selected).clone()),
            // R startup can initialize Python before Console's resolver hook
            // supplies a launch identity. Inspect the accepted executable on
            // its execution host; the worker also checks its actual live
            // library before mutating an adopted interpreter.
            None => self.inspect_managed_python(current, resolver),
        }
    }

    /// Resolve and inspect the complete candidate while the accepted running
    /// environment remains locked. The executable path is resolver input only;
    /// it never becomes a user declaration.
    pub(super) fn resolve_live_native_python(
        &self,
        environment: &Environment,
        requirements: crate::worker_protocol::PythonRequirementManifest,
        extensions: &std::collections::BTreeSet<String>,
    ) -> Result<
        (crate::resolver::ManagedPython, crate::python::NativePython),
        EnvironmentResolutionFailure,
    > {
        let (current, resolver) = environment
            .python
            .as_ref()
            .ok_or_else(|| {
                EnvironmentResolutionFailure::Operation(
                    "managed Python environment is unavailable".into(),
                )
            })?
            .managed_parts()
            .map_err(EnvironmentResolutionFailure::Operation)?;
        let running = self.current_managed_python(environment, current, resolver)?;
        let candidate = self.resolve_managed_python_host(
            requirements,
            resolver,
            environment.r.as_ref(),
            PythonPreparation::Live(current.python()),
        )?;
        let inspected = self.inspect_managed_python(&candidate, resolver)?;
        crate::python::ensure_libpython_compatible(
            &inspected.embedding.libpython,
            &running.embedding.libpython,
        )
        .map_err(|error| EnvironmentResolutionFailure::Host(error.to_string()))?;

        if !extensions.is_empty()
            && environment
                .local_runtime
                .as_ref()
                .and_then(|runtime| runtime.duckdb_extension_directory())
                .is_some()
        {
            self.resolve_python_duckdb_extensions(
                &candidate,
                resolver,
                &extensions.iter().cloned().collect::<Vec<_>>(),
                &[],
                environment.local_runtime.as_ref(),
            )?;
        }
        Ok((candidate, inspected))
    }

    pub(super) fn inspect_managed_python(
        &self,
        candidate: &crate::resolver::ManagedPython,
        resolver: &crate::resolver::execution::PythonConfiguration,
    ) -> Result<crate::python::NativePython, EnvironmentResolutionFailure> {
        self.call(|started| {
            crate::resolver::execution::inspect_native(resolver, candidate.python(), started)
        })
    }

    pub(super) fn resolve_managed_r(
        &self,
        resolver: &RResolver,
        requirements: Vec<String>,
    ) -> Result<crate::resolver::ManagedR, EnvironmentResolutionFailure> {
        self.prepare_r_library(
            resolver,
            requirements,
            Vec::new(),
            RLibraryFallback::RequireManaged,
        )
        .map(|r| r.expect("required R preparation returns a managed library"))
    }

    fn prepare_r_library(
        &self,
        resolver: &RResolver,
        requirements: Vec<String>,
        mut defaults: Vec<String>,
        fallback: RLibraryFallback,
    ) -> Result<Option<crate::resolver::ManagedR>, EnvironmentResolutionFailure> {
        // The startup declaration distinguishes explicit requests from defaults.
        // A managed library must still provide every runtime package.
        defaults.retain(|package| !self.client.0.runtime_r_requirements.contains(package));
        let mut retained = requirements.clone();
        let requirements = requirements
            .into_iter()
            .chain(self.client.0.runtime_r_requirements.iter().cloned())
            .collect::<std::collections::BTreeSet<_>>()
            .into_iter()
            .collect();
        let result = match resolver {
            super::super::RResolver::Discover => {
                let existing = self
                    .client
                    .0
                    .resolver_preparation
                    .lock()
                    .expect("preparation lock")
                    .clone();
                let preparation = if let Some(existing) = existing {
                    existing
                } else {
                    let (preparation, _) = self.call(|started| {
                        crate::resolver::preparation::Preparation::open_local(
                            crate::resolver::preparation::Mode::Custom,
                            crate::resolver::preparation::Launch {
                                settings: &self.client.0.resolver_settings,
                                no_sandbox: self.client.0.no_sandbox,
                                enabled: crate::cell::Languages::all(),
                            },
                            std::env::var_os("RETICULATE_PYTHON").as_deref(),
                            None,
                            self.client.diagnostics(),
                            started,
                        )
                    })?;
                    *self
                        .client
                        .0
                        .resolver_preparation
                        .lock()
                        .expect("preparation lock") = Some(preparation.clone());
                    preparation
                };
                self.call(|started| {
                    preparation.call(
                        crate::resolver::preparation::Operation::ResolveRStandalone {
                            requirements,
                        },
                        started,
                    )
                })
                .map(Some)
            }
            super::super::RResolver::Configured(configuration) => self
                .call(|started| configuration.resolve_r(requirements, defaults, fallback, started)),
            super::super::RResolver::Disabled => {
                return Err(EnvironmentResolutionFailure::Host(
                    crate::local_runtime::RESOLUTION_UNAVAILABLE.into(),
                ));
            }
            super::super::RResolver::Pending(_) => {
                unreachable!("built-in bootstrap must be prepared before R resolution")
            }
        };
        Ok(result?.map(|managed| {
            retained.retain(|requirement| managed.requirements().contains(requirement));
            managed.with_retained_requirements(retained)
        }))
    }

    fn resolve_managed_python_host(
        &self,
        requirements: crate::worker_protocol::PythonRequirementManifest,
        resolver: &crate::resolver::execution::PythonConfiguration,
        managed_r: Option<&crate::resolver::ManagedR>,
        preparation: PythonPreparation<'_>,
    ) -> Result<crate::resolver::ManagedPython, EnvironmentResolutionFailure> {
        let (defaults, selected_python) = match preparation {
            PythonPreparation::StartupDefaults(defaults) => (defaults, None),
            PythonPreparation::Live(selected) => (Vec::new(), Some(selected)),
        };
        let resolved = self.call(|started| {
            crate::resolver::execution::resolve_python_manifest(
                requirements,
                defaults,
                resolver,
                managed_r,
                selected_python,
                started,
            )
        });
        // Before Python is selected, a startup interrupt withholds the cell.
        // The child process used to choose its interpreter may vary by host.
        if let Err(EnvironmentResolutionFailure::Interrupted(_)) = &resolved {
            self.client
                .ensure_startup(self.generation)
                .map_err(EnvironmentResolutionFailure::Operation)?;
        }
        resolved
    }

    pub(super) fn resolve_duckdb_extensions(
        &self,
        managed_r: &[crate::resolver::ManagedR],
        extensions: &[String],
        defaults: &[String],
    ) -> Result<Vec<String>, EnvironmentResolutionFailure> {
        if managed_r.is_empty() {
            return Err(EnvironmentResolutionFailure::Operation(
                "DuckDB extension preparation requires a managed R environment".to_string(),
            ));
        }
        // Startup has one target; live changes require every retained R library.
        let mut accepted = extensions.to_vec();
        for managed_r in managed_r {
            let local = self
                .client
                .0
                .resolver_preparation
                .lock()
                .expect("preparation lock")
                .clone();
            accepted = self.call(|started| {
                crate::resolver::execution::resolve_duckdb_extensions(
                    local.as_ref(),
                    managed_r,
                    extensions,
                    defaults,
                    started,
                )
            })?;
        }
        Ok(accepted)
    }

    pub(super) fn resolve_python_duckdb_extensions_for_environment(
        &self,
        environment: &Environment,
        extensions: &[String],
        defaults: &[String],
    ) -> Result<Vec<String>, EnvironmentResolutionFailure> {
        let (selected, resolver) = environment
            .python
            .as_ref()
            .ok_or_else(|| {
                EnvironmentResolutionFailure::Operation(
                    "managed Python environment is unavailable".to_string(),
                )
            })?
            .managed_parts()
            .map_err(EnvironmentResolutionFailure::Operation)?;
        self.resolve_python_duckdb_extensions(
            selected,
            resolver,
            extensions,
            defaults,
            environment.local_runtime.as_ref(),
        )
    }

    fn resolve_python_duckdb_extensions(
        &self,
        selected: &crate::resolver::ManagedPython,
        resolver: &crate::resolver::execution::PythonConfiguration,
        extensions: &[String],
        defaults: &[String],
        runtime: Option<&crate::local_runtime::Selection>,
    ) -> Result<Vec<String>, EnvironmentResolutionFailure> {
        let extension_directory = runtime
            .and_then(crate::local_runtime::Selection::duckdb_extension_directory)
            .ok_or_else(|| {
                EnvironmentResolutionFailure::Operation(
                    "DuckDB extension preparation requires an absolute HOME at server startup"
                        .to_string(),
                )
            })?;
        self.call(|started| {
            crate::resolver::execution::resolve_python_duckdb_extensions(
                resolver,
                selected,
                extensions,
                defaults,
                extension_directory,
                started,
            )
        })
    }
}
