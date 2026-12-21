use std::ffi::OsString;
use std::path::PathBuf;
use std::sync::atomic::AtomicBool;
use std::sync::{Arc, Mutex, OnceLock};

use super::environment::StartupPackages;
use super::{Environment, PythonEnvironment, WorkerState, platform};
use crate::resolver::preparation::{Mode, Preparation, Snapshot};
use crate::settings::startup::{Language, Startup};

pub(crate) struct BuiltinSettings {
    pub r: crate::settings::R,
    pub python: Option<crate::settings::PythonChoice>,
    pub startup: Option<Startup>,
    pub languages: Option<crate::cell::Languages>,
    pub host_cache: bool,
}

/// The connection retains successful choices, never a session or a live resolver.
pub(crate) struct RuntimeDiscovery {
    installation: Option<crate::local_runtime::RInstallation>,
    python: Option<crate::local_runtime::Python>,
    resolver: Option<Snapshot>,
    packages: Arc<StartupPackages>,
}

pub(crate) struct ClientConfiguration {
    pub(super) runtime: platform::WorkerRuntime,
    pub(super) program: PathBuf,
    pub(super) arguments: Vec<OsString>,
    pub(super) relay: Option<PathBuf>,
    pub(super) no_sandbox: bool,
    pub(super) sandbox_settings: crate::settings::SandboxSettings,
    pub(super) startup_source: Option<crate::settings::startup::Startup>,
    pub(super) startup_permitted: AtomicBool,
    pub(super) resolver_settings: crate::settings::SandboxSettings,
    pub(super) duckdb_extension_directory: Option<PathBuf>,
    pub(super) worker: Mutex<WorkerState>,
    pub(super) environment: Option<Mutex<Environment>>,
    pub(super) startup_packages: Arc<StartupPackages>,
    pub(super) requirements_snapshot: Mutex<serde_json::Value>,
    pub(super) runtime_r_requirements: Vec<String>,
    pub(super) dynamic_resolution: bool,
    /// Immutable admission snapshot; preparation may hold the environment lock.
    pub(super) r_resolution: crate::settings::Resolution,
    pub(super) python_only: bool,
    pub(super) python_preparation: bool,
    pub(super) resolver_preparation: Mutex<Option<crate::resolver::preparation::Preparation>>,
    /// Local built-in workers retain the controller selection across generations.
    pub(super) languages: Option<crate::cell::Languages>,
    /// A default worker may be replaced without discarding user runtime state.
    pub(super) unused_default: AtomicBool,
}

#[derive(Clone)]
pub(super) enum RResolver {
    Discover,
    Pending(BuiltinSetup),
    Configured(crate::resolver::preparation::Preparation),
    Disabled,
}

#[derive(Clone)]
pub(super) struct BuiltinSetup {
    pub(super) bootstrap: crate::resolver::preparation::Preparation,
    pub(super) python_resolver: Option<crate::resolver::execution::PythonConfiguration>,
}

impl ClientConfiguration {
    pub(crate) fn with_resolver_settings(
        mut self,
        settings: crate::settings::SandboxSettings,
    ) -> Result<Self, String> {
        self.duckdb_extension_directory =
            crate::resolver::cache::duckdb_extension_directory(&settings)?;
        self.resolver_settings = settings;
        Ok(self)
    }

    pub(crate) fn new(
        program: PathBuf,
        relay: Option<PathBuf>,
        no_sandbox: bool,
        sandbox_settings: crate::settings::SandboxSettings,
    ) -> Self {
        Self::with_arguments(
            program,
            Vec::new(),
            relay,
            no_sandbox,
            sandbox_settings,
            Environment {
                startup: Default::default(),
                local_runtime: None,
                custom_worker: true,
                duckdb_extensions: Default::default(),
                started_with_installed_r: false,
                duckdb_r_targets: Vec::new(),
                python: None,
                r: None,
                r_resolver: RResolver::Discover,
            },
            Default::default(),
        )
    }

    pub(crate) fn builtin(
        no_sandbox: bool,
        sandbox_settings: crate::settings::SandboxSettings,
        settings: BuiltinSettings,
        resolver_settings: crate::settings::SandboxSettings,
        discovery_cache: &OnceLock<RuntimeDiscovery>,
        diagnostics: crate::process_output::Diagnostics,
        on_started: &dyn Fn(crate::resolver::ResolverStopHandle) -> Result<(), String>,
    ) -> Result<Self, String> {
        let duckdb_extension_directory =
            crate::resolver::cache::duckdb_extension_directory(&resolver_settings)?;
        let BuiltinSettings {
            r: r_settings,
            python,
            startup: startup_source,
            languages: visibility,
            host_cache,
        } = settings;
        let host_extension_override = host_cache
            && crate::settings::environment_path(
                &resolver_settings,
                crate::local_runtime::DUCKDB_EXTENSION_DIRECTORY,
            )
            .is_some();
        let python_configured = python.is_some();
        let mut startup = super::environment::StartupRequirements {
            r: r_settings.packages.clone(),
            r_resolution: r_settings.resolution,
            python: python
                .as_ref()
                .map(|python| python.managed.clone())
                .unwrap_or_default(),
            ..Default::default()
        };
        let explicit_managed = python
            .as_ref()
            .is_some_and(|python| python.executable.is_none());
        let configured_python = python
            .map(|python| {
                python
                    .executable
                    .map(PathBuf::into_os_string)
                    .unwrap_or_else(|| "managed".into())
            })
            .or_else(|| std::env::var_os("RETICULATE_PYTHON"));
        let existing_python = configured_python
            .clone()
            .filter(|value| !value.is_empty() && value != "managed");
        let python_requested = python_configured
            || existing_python.is_some()
            || startup_source
                .as_ref()
                .is_some_and(|source| matches!(source.language, Language::Python));
        // Only a public R-only session with R available can skip Python preparation.
        let skip_python = r_settings.enabled
            && !python_requested
            && visibility.is_some_and(crate::cell::Languages::is_r_only);
        let mut languages = crate::cell::Languages::from_environment()?;
        if skip_python {
            languages.r = true;
            languages.python = false;
        }
        let manage_python = existing_python.is_none() && !skip_python;
        let bare_python = existing_python
            .clone()
            .map_or(PythonEnvironment::Ambient, PythonEnvironment::UserSelected);
        let program = std::env::current_exe()
            .map_err(|error| format!("failed to locate the R worker executable: {error}"))?;
        // Windows discovery executes inside the same boundary as preparation;
        // runtime write/network grants must not widen resolver permissions.
        let inspection_settings = if cfg!(windows) {
            &resolver_settings
        } else {
            &sandbox_settings
        };
        let configure = |startup, runtime, python, r_resolver, preparation, packages| {
            let mut configuration = Self::with_arguments(
                program,
                vec![
                    OsString::from("worker"),
                    OsString::from("--bootstrap-runtimes"),
                ],
                None,
                no_sandbox,
                sandbox_settings.clone(),
                Environment {
                    startup,
                    local_runtime: Some(runtime),
                    custom_worker: false,
                    duckdb_extensions: Default::default(),
                    started_with_installed_r: false,
                    duckdb_r_targets: Vec::new(),
                    python,
                    r: None,
                    r_resolver,
                },
                packages,
            );
            // Preinstalled providers keep DuckDB's native extension location
            // unless the user explicitly selected a host directory. Resolver
            // defaults belong to providers that can prepare extensions.
            if configuration.dynamic_resolution
                || configuration.python_preparation
                || host_extension_override
            {
                configuration.duckdb_extension_directory = duckdb_extension_directory;
            }
            configuration.resolver_settings = resolver_settings.clone();
            configuration.resolver_preparation = Mutex::new(preparation);
            configuration.startup_source = startup_source;
            configuration.languages = Some(languages);
            configuration
        };

        // A cold start owns its whole attempt, even if another session publishes
        // a result while this one is probing the host.
        let cached = discovery_cache.get();
        let packages = cached
            .map(|entry| entry.packages.clone())
            .unwrap_or_default();
        let inspect_python = |explicit: OsString| -> Result<crate::local_runtime::Python, String> {
            let selected = Preparation::inspect(
                crate::resolver::preparation::Operation::InspectPython {
                    executable: crate::python::explicit_executable(&explicit)?,
                },
                inspection_settings.clone(),
                no_sandbox,
                diagnostics.clone(),
                on_started,
            )?;
            Ok(crate::local_runtime::Python {
                selected: Box::new(selected),
                explicit: Some(explicit),
                managed: false,
                duckdb_extension_directory: None,
            })
        };
        // With no R or managed packages, the one-shot inspection is the whole
        // discovery. It confirms cleanup before publishing a reusable selection.
        if !r_settings.enabled
            && let Some(explicit) = existing_python.as_ref()
        {
            let python = if let Some(cached) = cached {
                cached.python.clone()
            } else {
                let python = Some(inspect_python(explicit.clone())?);
                let _ = discovery_cache.set(RuntimeDiscovery {
                    installation: None,
                    python: python.clone(),
                    resolver: None,
                    packages: packages.clone(),
                });
                python
            };
            let runtime = crate::local_runtime::Selection {
                r_settings,
                python,
                ..Default::default()
            };
            return Ok(configure(
                startup,
                runtime,
                Some(bare_python),
                RResolver::Disabled,
                None,
                packages,
            ));
        }
        let prepare_r = r_settings.resolution.prepares_startup();
        let mut fresh = None;
        let (preparation, discovery, installation) = if let Some(cached) = cached {
            let resolver = cached.resolver.as_ref().expect("runtime with preparation");
            let preparation = Preparation::resume_local(
                resolver,
                resolver_settings.clone(),
                no_sandbox,
                configured_python.as_deref(),
                diagnostics.clone(),
                on_started,
            )?;
            (
                preparation,
                resolver.discovery.clone(),
                cached.installation.clone(),
            )
        } else {
            let installation = r_settings
                .executable
                .as_ref()
                .map(|executable| {
                    Preparation::inspect::<crate::local_runtime::RInstallation>(
                        crate::resolver::preparation::Operation::InspectR {
                            executable: executable.clone(),
                        },
                        inspection_settings.clone(),
                        no_sandbox,
                        diagnostics.clone(),
                        on_started,
                    )
                })
                .transpose()?;
            let (preparation, snapshot) = Preparation::open_local(
                if !r_settings.enabled {
                    Mode::PythonOnly
                } else if !prepare_r {
                    if skip_python {
                        Mode::InstalledR
                    } else {
                        Mode::AutoInstalledR
                    }
                } else if skip_python {
                    Mode::ROnly
                } else {
                    Mode::Auto
                },
                resolver_settings.clone(),
                no_sandbox,
                configured_python.as_deref(),
                installation.clone(),
                diagnostics.clone(),
                on_started,
            )?;
            let discovery = snapshot.discovery.clone();
            fresh = Some(snapshot);
            (preparation, discovery, installation)
        };
        if discovery.selections.r_home.is_some()
            && !discovery.managed
            && r_settings.resolution.requires_r_tooling()
        {
            let error = format!(
                "r.resolution={} requires R startup preparation support",
                r_settings.resolution.name()
            );
            preparation
                .close()
                .map_err(|cleanup| format!("{error}; {cleanup}"))?;
            return Err(error);
        }
        if startup
            .r
            .as_ref()
            .is_some_and(|packages| !packages.is_empty())
            && (discovery.selections.r_home.is_none() || !discovery.managed)
        {
            let error =
                "r.packages: requested startup packages require R and R preparation support";
            preparation
                .close()
                .map_err(|cleanup| format!("{error}; {cleanup}"))?;
            return Err(error.into());
        }
        #[cfg(any(unix, windows))]
        let r_home = {
            #[cfg(unix)]
            {
                use std::os::unix::ffi::OsStringExt;
                if discovery.selections.r_home.is_some() {
                    Some(PathBuf::from(OsString::from_vec(
                        discovery
                            .local_r_home_bytes
                            .ok_or("local R discovery has no R home")?,
                    )))
                } else {
                    None
                }
            }
            #[cfg(windows)]
            {
                discovery.selections.r_home.clone().map(PathBuf::from)
            }
        };
        let python_only = r_home.is_none();
        let python_resolver = crate::resolver::execution::PythonConfiguration {
            preparation: preparation.clone(),
            has_uv: discovery
                .local_has_uv
                .ok_or("local runtime discovery has no uv result")?,
        };
        // Standalone Python needs uv at discovery. Package materialization
        // and interpreter inspection then belong to retryable preparation.
        let standalone = python_only
            || (!prepare_r && manage_python && (explicit_managed || python_resolver.has_uv()));
        let (python, r_resolver) = if standalone && manage_python {
            if !python_resolver.has_uv() {
                let error = "Python sessions without R require `uv` on PATH; set python in .agents/console/config.yaml to use an existing environment";
                preparation
                    .close()
                    .map_err(|cleanup| format!("{error}; {cleanup}"))?;
                return Err(error.into());
            }
            if python_only && startup.python.packages.is_none() {
                startup.native_duckdb = crate::local_runtime::DEFAULT_DUCKDB_EXTENSIONS
                    .iter()
                    .map(|extension| (*extension).into())
                    .collect();
            }
            (
                Some(PythonEnvironment::Pending(python_resolver)),
                RResolver::Disabled,
            )
        } else if !standalone && explicit_managed && !discovery.managed {
            let error = crate::local_runtime::RESOLUTION_UNAVAILABLE;
            preparation
                .close()
                .map_err(|cleanup| format!("{error}; {cleanup}"))?;
            return Err(error.into());
        } else if !standalone && discovery.managed && prepare_r {
            (
                (!manage_python).then_some(bare_python),
                RResolver::Pending(BuiltinSetup {
                    bootstrap: preparation.clone(),
                    python_resolver: manage_python.then_some(python_resolver),
                }),
            )
        } else {
            (Some(bare_python), RResolver::Disabled)
        };
        let mut runtime = crate::local_runtime::Selection {
            r_home,
            installation,
            r_settings,
            python: None,
            automatic_python_resolution: startup.python.resolution.permits_implicit_additions(),
        };
        // R-capable Unix workers capture the launch path in Runtime::new,
        // then inspect it under worker policy at first use. Python-only
        // discovery and Windows resolver-policy inspection remain shared.
        if let Some(cached) = cached {
            runtime.python = cached.python.clone();
        } else if (python_only || (cfg!(windows) && !skip_python))
            && !matches!(python, Some(PythonEnvironment::Pending(_)))
        {
            let explicit = existing_python.or_else(|| {
                (!python_configured && cfg!(windows) && matches!(r_resolver, RResolver::Disabled))
                    .then(|| {
                        crate::resolver::find_path_entry("python").map(PathBuf::into_os_string)
                    })
                    .flatten()
            });
            if let Some(explicit) = explicit {
                let inspected =
                    inspect_python(explicit).map_err(|error| match preparation.close() {
                        Ok(()) => error,
                        Err(cleanup) => format!("{error}; {cleanup}"),
                    })?;
                runtime.python = Some(inspected);
            }
        }
        // Publish only after all inspections have succeeded. Concurrent cold
        // starts finish independently. The first success supplies later sessions.
        // An overlapping discovery can select different runtimes. Only sessions
        // that resume the same discovery can reuse its prepared packages.
        if let Some(resolver) = fresh {
            let _ = discovery_cache.set(RuntimeDiscovery {
                installation: runtime.installation.clone(),
                python: runtime.python.clone(),
                resolver: Some(resolver),
                packages: packages.clone(),
            });
        }
        Ok(configure(
            startup,
            runtime,
            python,
            r_resolver,
            Some(preparation),
            packages,
        ))
    }

    fn with_arguments(
        program: PathBuf,
        arguments: Vec<OsString>,
        relay: Option<PathBuf>,
        no_sandbox: bool,
        sandbox_settings: crate::settings::SandboxSettings,
        environment: Environment,
        startup_packages: Arc<StartupPackages>,
    ) -> Self {
        let dynamic_resolution = !matches!(environment.r_resolver, RResolver::Disabled);
        let python_only = environment
            .local_runtime
            .as_ref()
            .is_some_and(crate::local_runtime::Selection::python_only);
        let python_preparation = matches!(environment.python, Some(PythonEnvironment::Pending(_)));
        Self {
            runtime: platform::WorkerRuntime,
            program,
            arguments,
            relay,
            no_sandbox,
            sandbox_settings,
            startup_source: None,
            startup_permitted: AtomicBool::new(true),
            resolver_settings: Default::default(),
            duckdb_extension_directory: None,
            worker: Mutex::new(WorkerState::Initial),
            requirements_snapshot: Mutex::new(environment.inspection()),
            runtime_r_requirements: environment
                .runtime_r_requirements()
                .iter()
                .map(|s| (*s).into())
                .collect(),
            r_resolution: environment.startup.r_resolution,
            environment: Some(Mutex::new(environment)),
            startup_packages,
            dynamic_resolution,
            python_only,
            python_preparation,
            resolver_preparation: Mutex::new(None),
            languages: None,
            unused_default: AtomicBool::new(false),
        }
    }

    pub(crate) fn python_only(&self) -> bool {
        self.python_only
    }

    pub(crate) fn python_preparation(&self) -> bool {
        self.python_preparation
    }

    pub(crate) fn startup_declaration(&self) -> super::Declaration {
        self.environment
            .as_ref()
            .expect("captured environment")
            .lock()
            .expect("environment lock")
            .startup_declaration()
    }

    pub(crate) fn dynamic_resolution(&self) -> bool {
        self.dynamic_resolution
    }
}
