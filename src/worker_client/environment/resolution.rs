use super::super::lifecycle::WorkerGeneration;
use super::super::{Client, RResolver};
use super::requirements::RequirementDelta;
use super::state::{Environment, PythonEnvironment};

enum PythonPreparation<'a> {
    StartupDefaults(Vec<String>),
    Live(&'a std::path::Path),
}

#[derive(Clone)]
pub(in crate::worker_client) enum EnvironmentResolutionFailure {
    Host(String),
    Interrupted(String),
    Cancelled(String),
    SharedPrelaunch(String),
    Operation(String),
}

impl EnvironmentResolutionFailure {
    pub(in crate::worker_client) fn into_message(self) -> String {
        match self {
            Self::Host(message)
            | Self::Interrupted(message)
            | Self::Cancelled(message)
            | Self::SharedPrelaunch(message)
            | Self::Operation(message) => message,
        }
    }
}

impl From<EnvironmentResolutionFailure> for super::super::SendFailure {
    fn from(failure: EnvironmentResolutionFailure) -> Self {
        let shared_prelaunch = matches!(failure, EnvironmentResolutionFailure::SharedPrelaunch(_));
        let mut output = Self::from(failure.into_message());
        output.shared_prelaunch = shared_prelaunch;
        output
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
    pub(in crate::worker_client) fn resolve_prestart_environment(
        &self,
        generation: &WorkerGeneration,
        environment: &Environment,
        delta: RequirementDelta,
        launch: super::super::WorkerLaunch,
    ) -> Result<Environment, EnvironmentResolutionFailure> {
        if let Some(error) = self
            .startup_packages()
            .and_then(|packages| packages.retirement_error())
        {
            return Err(EnvironmentResolutionFailure::Operation(error));
        }
        let result = if delta.reset
            && let Some(prepared) = self.startup_packages().and_then(|cache| cache.prepared())
            && prepared.environment.declaration() == prepared.environment.startup_declaration()
        {
            prepared.adopt(self, generation)
        } else if environment.pending_packages().is_some()
            || (environment.startup_base.is_some() && !delta.reset)
        {
            self.startup_packages().expect("startup packages").resolve(
                self,
                generation,
                environment,
                delta,
                launch,
            )
        } else {
            self.resolution(generation)
                .prepare_environment(environment, delta)
        };
        result.inspect_err(|_| self.discard_startup_input(generation))
    }

    fn discard_startup_input(&self, generation: &WorkerGeneration) {
        let mut lifecycle = self.0.lifecycle.lock().expect("worker lifecycle lock");
        if lifecycle.generation.is(generation) {
            lifecycle.startup_stdin.take();
        }
    }

    pub(in crate::worker_client) fn initial_requirement_delta(
        &self,
        generation: &WorkerGeneration,
        environment: &mut Environment,
        requirements: super::Requirements,
        launch: super::super::WorkerLaunch,
    ) -> Result<RequirementDelta, EnvironmentResolutionFailure> {
        use EnvironmentResolutionFailure::Operation;
        let pending = environment.pending_packages().is_some();
        let reset_provider = self.0.python_preparation
            && requirements.action == super::RequirementsAction::Reset
            && environment.startup.native_duckdb.is_none();
        if pending || reset_provider {
            let packages = self.startup_packages().expect("startup packages");
            use crate::settings::Resolution::Fixed;
            let fixed = matches!(environment.r_resolver, RResolver::Pending(_))
                && environment.startup.r_resolution == Fixed
                || environment.manages_python() && environment.startup.python.resolution == Fixed;
            // Add extends the accepted declaration. With optional defaults the
            // request cannot name that declaration until their resolution settles.
            let baseline =
                if fixed || reset_provider || requirements.action == super::RequirementsAction::Add
                {
                    Some(
                        packages
                            .resolve_default(self, generation, launch)
                            .inspect_err(|_| self.discard_startup_input(generation))?,
                    )
                } else {
                    packages.prepared()
                };
            if let Some(baseline) = baseline {
                if pending {
                    *environment = baseline
                        .adopt(self, generation)
                        .inspect_err(|_| self.discard_startup_input(generation))?;
                    self.publish_requirements(environment);
                } else {
                    environment.startup.native_duckdb = baseline.environment.startup.native_duckdb;
                }
            }
        }
        RequirementDelta::calculate(environment, requirements).map_err(Operation)
    }

    pub(super) fn resolution<'a>(&'a self, generation: &'a WorkerGeneration) -> Resolution<'a> {
        Resolution {
            client: self,
            owner: Owner::Session(generation),
        }
    }
}

pub(super) struct Resolution<'a> {
    client: &'a Client,
    owner: Owner<'a>,
}

enum Owner<'a> {
    Session(&'a WorkerGeneration),
    Shared(
        &'a super::startup::PackageOperation,
        &'a crate::resolver::preparation::Preparation,
    ),
}

impl<'a> Resolution<'a> {
    pub(super) fn shared(
        client: &'a Client,
        operation: &'a super::startup::PackageOperation,
        host: &'a crate::resolver::preparation::Preparation,
    ) -> Self {
        Self {
            client,
            owner: Owner::Shared(operation, host),
        }
    }

    pub(super) fn call<T>(
        &self,
        run: impl FnOnce(
            &dyn Fn(crate::resolver::ResolverStopHandle) -> Result<(), String>,
        ) -> Result<T, String>,
    ) -> Result<T, EnvironmentResolutionFailure> {
        use EnvironmentResolutionFailure::Operation;
        if let Owner::Session(generation) = self.owner {
            self.client.ensure_startup(generation).map_err(Operation)?;
        }
        let handle = std::cell::RefCell::new(None);
        let refused = std::cell::Cell::new(None);
        let result = run(&|current| {
            handle.replace(Some(current.clone()));
            match self.owner {
                Owner::Session(generation) => self
                    .client
                    .register_resolver_stop_handle(generation, current),
                Owner::Shared(operation, _) => operation.register(current).map_err(|outcome| {
                    // The preparation host retires a refused stage. Its cleanup
                    // cannot change the control already accepted between stages.
                    refused.set(Some(outcome));
                    EnvironmentResolutionFailure::from(outcome).into_message()
                }),
            }
        });
        let handle = handle.into_inner();
        match self.owner {
            Owner::Session(_) => {
                if let Some(handle) = &handle {
                    self.client
                        .clear_resolver_stop_handle(handle)
                        .map_err(Operation)?;
                }
            }
            Owner::Shared(operation, _) => operation.clear(),
        }
        if let Some(outcome) = refused.get() {
            return Err(outcome.into());
        }
        let result = classify_resolver_result(result, handle.as_ref())?;
        if let Owner::Session(generation) = self.owner {
            self.client.ensure_startup(generation).map_err(Operation)?;
        }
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
            let selected = self.resolve_managed_python_host(
                delta
                    .python_candidate
                    .expect("pending Python requires a manifest"),
                resolver,
                None,
                PythonPreparation::StartupDefaults(delta.python_defaults),
            )?;
            let inspected = self.inspect_managed_python(&selected, resolver)?;
            runtime.python = Some(crate::local_runtime::Python {
                selected: Box::new(inspected),
                explicit: None,
                managed: true,
                duckdb_extension_directory: self.client.0.duckdb_extension_directory.clone(),
            });
            let mut extensions = delta.duckdb_extensions;
            let mut defaults = delta.duckdb_defaults;
            if runtime.python_only() && delta.discover_extensions {
                // Only an available provider can supply optional extensions.
                extensions.retain(|extension| !defaults.contains(extension));
                defaults.clear();
                let available = self.call(|started| {
                    crate::resolver::execution::python_duckdb_available(
                        resolver, &selected, started,
                    )
                })?;
                if selected.requirements().clone().normalized()
                    == environment.startup.python.manifest(true).normalized()
                {
                    prepared.startup.native_duckdb.get_or_insert(available);
                }
                if available {
                    defaults.extend(
                        crate::local_runtime::DEFAULT_DUCKDB_EXTENSIONS
                            .iter()
                            .filter(|name| !extensions.contains(**name))
                            .map(|name| (*name).to_owned()),
                    );
                    extensions.extend(defaults.iter().cloned());
                }
            }
            if !extensions.is_empty() {
                prepared.duckdb_extensions = self
                    .resolve_python_duckdb_extensions(
                        &selected,
                        resolver,
                        &extensions.into_iter().collect::<Vec<_>>(),
                        &defaults,
                        Some(runtime),
                    )?
                    .into_iter()
                    .collect();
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
            discover_extensions: _,
            reset: _,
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
        environment.startup_base = None;
        let python_only = environment
            .local_runtime
            .as_ref()
            .is_some_and(crate::local_runtime::Selection::python_only);
        let python_changed = python_candidate.is_some();
        let early_resolver = match &environment.r_resolver {
            RResolver::Pending(setup) => Some(&setup.python_resolver),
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
        let pending_python = if let RResolver::Pending(setup) = &environment.r_resolver {
            let python = setup.python_resolver.clone();
            let resolver = self.call(|started| setup.bootstrap.prepare(started))?;
            let python = if PythonEnvironment::uses_managed(setup.configured_python.as_deref()) {
                Some(python)
            } else {
                environment.python = Some(PythonEnvironment::bare(setup.configured_python.clone()));
                None
            };
            environment.r_resolver = RResolver::Configured(resolver);
            python
        } else {
            None
        };
        if r_changed {
            environment.r = Some(self.resolve_managed_r(
                &environment.r_resolver,
                r_requirements,
                r_defaults,
            )?);
        }
        let duckdb_extensions =
            if !python_only && !duckdb_extensions.is_empty() && (duckdb_changed || r_changed) {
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
                if !resolver.has_uv() {
                    let RResolver::Configured(r_resolver) = &environment.r_resolver else {
                        unreachable!("managed Python bootstrap requires a configured R resolver");
                    };
                    let managed_r = environment
                        .r
                        .as_ref()
                        .expect("managed Python bootstrap has resolved R");
                    resolver.set_resolved_uv(
                        self.call(|started| r_resolver.resolve_uv(managed_r, started))?,
                    );
                }
                self.resolve_managed_python_host(
                    candidate,
                    &resolver,
                    environment.r.as_ref(),
                    PythonPreparation::StartupDefaults(python_defaults),
                )?
            };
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
        let running = match environment
            .local_runtime
            .as_ref()
            .and_then(|runtime| runtime.python.as_ref())
        {
            Some(crate::local_runtime::Python { selected, .. }) => selected.as_ref().clone(),
            // R startup can initialize Python before Console's resolver hook
            // supplies a launch identity. Inspect the accepted executable on
            // its execution host; the worker also checks its actual live
            // library before mutating an adopted interpreter.
            None => self.inspect_managed_python(current, resolver)?,
        };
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
        defaults: Vec<String>,
    ) -> Result<crate::resolver::ManagedR, EnvironmentResolutionFailure> {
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
                            self.client.0.resolver_settings.clone(),
                            self.client.0.no_sandbox,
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
            }
            super::super::RResolver::Configured(configuration) => {
                self.call(|started| configuration.resolve_r(requirements, defaults, started))
            }
            super::super::RResolver::Disabled => {
                return Err(EnvironmentResolutionFailure::Host(
                    crate::local_runtime::RESOLUTION_UNAVAILABLE.into(),
                ));
            }
            super::super::RResolver::Pending(_) => {
                unreachable!("built-in bootstrap must be prepared before R resolution")
            }
        };
        result.map(|managed| {
            retained.retain(|requirement| managed.requirements().contains(requirement));
            managed.with_retained_requirements(retained)
        })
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
            match self.owner {
                Owner::Shared(_, _) => {
                    return Err(EnvironmentResolutionFailure::Interrupted(
                        "worker startup interrupted".into(),
                    ));
                }
                Owner::Session(generation) => self
                    .client
                    .ensure_startup(generation)
                    .map_err(EnvironmentResolutionFailure::Operation)?,
            }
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
            let local = match self.owner {
                Owner::Shared(_, host) => Some(host.clone()),
                Owner::Session(_) => self
                    .client
                    .0
                    .resolver_preparation
                    .lock()
                    .expect("preparation lock")
                    .clone(),
            };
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
