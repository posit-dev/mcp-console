mod environment;
mod inspection;
mod probe;
mod requirements;
mod reticulate;
mod startup;

pub(crate) use inspection::{NativePython, explicit_executable, inspect_native};
pub(crate) use requirements::{ActivationFailure, ensure_libpython_compatible};
#[cfg(all(test, unix))]
pub(crate) use requirements::{ActivationInput, activate_managed_environment};
pub(crate) use startup::{finish_initialization, initialize_selected, setup_runtime};

const RUNTIME_SOURCE: &str = include_str!("python/runtime.py");

pub(crate) use library::{install_tool_namespace, runtime_configured};

pub(crate) fn evaluate_priority(source: &str) -> Result<(), String> {
    if !library::runtime_configured()? {
        return Err("initialize Python with a serial evaluation before immediate execution".into());
    }
    library::evaluate_priority(source)
}

/// Import policy installed before shared runtime setup is complete.
pub(crate) enum ImportResolution {
    Implicit,
    Native,
}

#[derive(serde::Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum PreparationOutcome {
    #[serde(deserialize_with = "crate::worker_protocol::deserialize_payload_free")]
    Prepared,
    Failed {
        message: String,
    },
    Rejected {
        message: String,
    },
}

/// Rust-owned Python runtime boundary.
///
/// Every cell enters the same private evaluator through the retained CPython
/// library. The optional reticulate adapter retains R-side discovery and
/// attachment policy; it is absent until R is initialized.
pub(crate) struct Runtime {
    next_evaluation_id: u64,
}

pub(crate) enum SqlProvider {
    R,
    Managed,
    Handled,
}

pub(crate) use platform::configure_worker_environment as configure_native_worker_environment;

pub(crate) use reticulate::with_r_startup_environment;

thread_local! {
    static ADAPTER: std::cell::RefCell<Option<std::rc::Rc<reticulate::Adapter>>> = const { std::cell::RefCell::new(None) };
}
struct LaunchSelection {
    reticulate_python: Option<std::ffi::OsString>,
    python: Option<LaunchPython>,
    automatic_python_resolution: bool,
}

enum LaunchPython {
    Inspected(crate::local_runtime::Python),
    Explicit(Result<std::path::PathBuf, String>),
}

impl LaunchPython {
    fn executable(&self) -> Result<&std::path::Path, String> {
        match self {
            Self::Inspected(python) => Ok(std::path::Path::new(&python.selected.embedding.python)),
            Self::Explicit(path) => path.as_deref().map_err(Clone::clone),
        }
    }

    fn inspect(&self) -> Result<NativePython, String> {
        match self {
            Self::Inspected(python) => Ok((*python.selected).clone()),
            Self::Explicit(_) => crate::worker::inspect_python(self.executable()?),
        }
    }

    fn initialize(&self, hint: Option<std::ffi::OsString>) -> Result<bool, String> {
        let managed = matches!(self, Self::Inspected(python) if python.managed);
        match self.inspect() {
            Ok(selected) => startup::initialize_native(&selected, managed, hint),
            Err(error) => {
                crate::worker::emit_output(
                    crate::worker_protocol::ConsoleChannel::Diagnostic,
                    format!("Error: {error}\n").as_bytes(),
                );
                Ok(false)
            }
        }
    }
}

static SELECTION: std::sync::OnceLock<LaunchSelection> = std::sync::OnceLock::new();

pub(crate) fn attach_r_adapter() -> Result<(), String> {
    if let Some(manifest) = requirements::retained_manifest() {
        unsafe {
            std::env::set_var(
                "MCP_CONSOLE_MANAGED_PYTHON",
                serde_json::to_string(&manifest).map_err(|error| error.to_string())?,
            )
        };
    }
    let adapter = std::rc::Rc::new(reticulate::Adapter::initialize()?);
    ADAPTER.with(|slot| *slot.borrow_mut() = Some(adapter));
    Ok(())
}

fn adapter() -> Option<std::rc::Rc<reticulate::Adapter>> {
    ADAPTER.with(|slot| slot.borrow().clone())
}

pub(crate) fn attach_bridge() -> Result<bool, String> {
    adapter()
        .ok_or("R bridge is unavailable")?
        .ensure_initialized()
}

pub(crate) fn reinstall_services() -> Result<(), String> {
    #[cfg(windows)]
    crate::windows::restore_worker_stdio().map_err(|error| error.to_string())?;
    if library::initialized_selection()?.is_some() && library::services_installed()? {
        library::install_services()?;
    }
    Ok(())
}

fn ensure_initialized() -> Result<bool, String> {
    if library::runtime_configured()? {
        return Ok(true);
    }
    let selection = SELECTION
        .get()
        .ok_or("Python capability is not configured")?;
    let materialized = requirements::materialized();
    // An existing R runtime can have failed native startup. Check its status
    // before Python selection enters R, even with a selected interpreter.
    if crate::worker::r_initialized() || (materialized.is_none() && selection.python.is_none()) {
        crate::worker::ensure_r()?;
        let adapter = adapter().ok_or("R selection adapter is unavailable")?;
        match adapter.select_for_python(crate::worker::bootstrapping())? {
            reticulate::Selection::Selected(selected) => {
                return startup::initialize_native(
                    &selected,
                    adapter.managed,
                    std::env::var_os("RETICULATE_PYTHON"),
                );
            }
            // Optional discovery can complete without selecting an interpreter.
            reticulate::Selection::NoInterpreter => return Ok(true),
            reticulate::Selection::Incomplete => return Ok(false),
            reticulate::Selection::AdapterUnavailable => {}
        }
    }
    if let Some(candidate) = materialized {
        return startup::initialize_native(
            &candidate.selected,
            true,
            selection.reticulate_python.clone(),
        );
    }
    if let Some(python) = &selection.python {
        return python.initialize(selection.reticulate_python.clone());
    }
    // With no Python selection, optional bootstrap leaves bare R usable.
    if crate::worker::bootstrapping() {
        return Ok(true);
    }
    crate::worker::emit_output(
        crate::worker_protocol::ConsoleChannel::Diagnostic,
        b"Error: No Python interpreter was selected and reticulate is unavailable.\n",
    );
    Ok(false)
}

fn initialize_for_evaluation() -> Result<bool, String> {
    let ready = ensure_initialized()?;
    if !ready {
        crate::worker::record_execution_error(crate::worker_protocol::ExecutionError::new(
            "PythonInitializationError",
            "Python initialization did not complete",
        ));
    }
    Ok(ready)
}

impl Runtime {
    pub(crate) fn new(selection: crate::local_runtime::WorkerSelection) -> Result<Self, String> {
        let runtime = Self {
            next_evaluation_id: 1,
        };
        if !selection.enabled.python {
            return Ok(runtime);
        }
        requirements::configure()?;
        // Capture the explicit interpreter before native R startup can change
        // RETICULATE_PYTHON, PATH, or the working directory. Inspect it on use.
        let reticulate_python = std::env::var_os("RETICULATE_PYTHON");
        let python = selection.python.map(LaunchPython::Inspected).or_else(|| {
            reticulate_python
                .as_deref()
                .filter(|value| !value.is_empty() && *value != "managed")
                .map(|value| LaunchPython::Explicit(explicit_executable(value)))
        });
        SELECTION
            .set(LaunchSelection {
                reticulate_python,
                python,
                automatic_python_resolution: selection.automatic_python_resolution,
            })
            .map_err(|_| "runtime capabilities already configured")?;
        Ok(runtime)
    }

    pub(crate) fn evaluate(&mut self, source: &str) -> Result<(), String> {
        let filename = format!("<mcp-console:python:e{}>", self.next_evaluation_id);
        self.next_evaluation_id += 1;
        if !initialize_for_evaluation()? {
            return Ok(());
        }
        evaluate_embedded(source, &filename)
    }

    pub(crate) fn prepare(&self, packages: Vec<String>) -> Result<PreparationOutcome, String> {
        requirements::prepare(packages)
    }
}

pub(crate) fn resolve_managed_import(
    resolution: crate::worker_protocol::PythonImportResolution,
) -> Result<String, String> {
    requirements::resolve_import(resolution)
}

pub(crate) fn evaluate_embedded(source: &str, filename: &str) -> Result<(), String> {
    #[cfg(windows)]
    crate::windows::restore_worker_stdio().map_err(|error| error.to_string())?;
    library::evaluate(source, filename)
}

pub(crate) fn install_sql_runtime(source: &str) -> Result<bool, String> {
    library::install_sql_runtime(source)
}

pub(crate) fn dispatch_sql(source: &str) -> Result<SqlProvider, String> {
    if !crate::worker::r_available() && !initialize_for_evaluation()? {
        return Ok(SqlProvider::Handled);
    }
    library::dispatch_sql(source)
}

pub(crate) fn use_r_sql() -> Result<(), String> {
    library::use_r_sql()
}

pub(crate) fn r_sql_connection_selected() -> Result<bool, String> {
    library::r_sql_connection_selected()
}

pub(crate) fn initialize_sql_source(source: &str) -> Result<bool, String> {
    if !ensure_initialized()? {
        return Err("Python initialization is incomplete".into());
    }
    library::initialize_sql_source(source)
}

pub(crate) fn take_sql_restore_request() -> Result<bool, String> {
    library::take_sql_restore_request()
}

pub(crate) fn has_selected_sql_connection() -> Result<bool, String> {
    library::has_selected_sql_connection()
}

pub(crate) fn prepare_process_exit() -> Result<(), String> {
    library::prepare_process_exit()
}

#[cfg(test)]
mod tests {
    use super::PreparationOutcome;

    #[test]
    fn python_preparation_outcome_rejects_unknown_fields() {
        assert!(serde_json::from_str::<PreparationOutcome>(r#"{"kind":"prepared"}"#).is_ok());
        assert!(
            serde_json::from_str::<PreparationOutcome>(
                r#"{"kind":"prepared","checkpoint":{"packages":[]}}"#
            )
            .is_err()
        );
    }
}

mod library;

mod platform {
    use std::ffi::{CStr, CString};
    use std::fs;
    use std::io;
    #[cfg(unix)]
    use std::os::unix::fs::symlink;
    use std::path::{Path, PathBuf};
    use std::sync::OnceLock;

    static MATPLOTLIB_DIRECTORY: OnceLock<PathBuf> = OnceLock::new();
    static INHERITED_MATPLOTLIB_DIRECTORY: OnceLock<PathBuf> = OnceLock::new();

    pub(crate) fn configure_worker_environment(
        temporary_directory: Option<&Path>,
        enabled: crate::cell::Languages,
    ) -> io::Result<()> {
        // These defaults also apply to R and its subprocesses.
        set_environment(c"COLUMNS", c"200", true)?;
        set_environment(c"UV_OFFLINE", c"1", true)?;
        if enabled.python {
            configure_matplotlib(temporary_directory)?;
        }
        if let Some(directory) = temporary_directory {
            let cache = path_cstring(&directory.join("cache"))
                .expect("temporary directory should not contain NUL");
            set_environment(c"XDG_CACHE_HOME", &cache, true)?;
        }
        Ok(())
    }

    fn configure_matplotlib(temporary_directory: Option<&Path>) -> io::Result<()> {
        set_environment(c"MPLBACKEND", c"agg", false)?;
        // Unmanaged modes retain the libraries' normal cache selection; no
        // fixed shared subdirectory may masquerade as Console-owned scratch.
        let Some(temporary_directory) = temporary_directory else {
            return Ok(());
        };
        let matplotlib_cache_directory = std::env::var_os("MCP_CONSOLE_MATPLOTLIB_CACHE")
            .map(std::path::absolute)
            .transpose()?
            .or_else(matplotlib_cache_directory);
        let matplotlib_config_directory =
            inherited_matplotlib_directory("XDG_CONFIG_HOME", ".config");
        // Preserve the selected host configuration before redirecting all
        // Matplotlib writes to the worker's private directory.
        if let Some(config) = inherited_matplotlibrc(matplotlib_config_directory.as_deref()) {
            let config = path_cstring(&config)
                .expect("Matplotlib configuration path should not contain NUL");
            set_environment(c"MATPLOTLIBRC", &config, true)?;
        }
        let matplotlib_directory = temporary_directory.join("matplotlib");
        MATPLOTLIB_DIRECTORY
            .set(matplotlib_directory.clone())
            .map_err(|_| io::Error::other("Matplotlib directory is already configured"))?;
        if let Some(cache) = matplotlib_cache_directory {
            let _ = INHERITED_MATPLOTLIB_DIRECTORY.set(cache);
        }
        link_matplotlib_caches();

        let directory = path_cstring(&matplotlib_directory)
            .expect("temporary directory should not contain NUL");
        set_environment(c"MPLCONFIGDIR", &directory, true)
    }

    pub(crate) fn link_matplotlib_caches() {
        let (Some(cache_directory), Some(directory)) = (
            INHERITED_MATPLOTLIB_DIRECTORY.get(),
            MATPLOTLIB_DIRECTORY.get(),
        ) else {
            return;
        };
        let Ok(caches) = fs::read_dir(cache_directory) else {
            return;
        };
        if fs::create_dir_all(directory).is_err() {
            return;
        }
        for cache in caches.flatten() {
            let name = cache.file_name();
            let Some(name) = name.to_str() else {
                continue;
            };
            if !name.starts_with("fontlist-v")
                || !name.ends_with(".json")
                || !cache.file_type().is_ok_and(|file_type| file_type.is_file())
            {
                continue;
            }
            let link = directory.join(name);
            if fs::symlink_metadata(&link).is_err() {
                #[cfg(unix)]
                let _ = symlink(cache.path(), link);
                #[cfg(windows)]
                let _ = fs::copy(cache.path(), link);
            }
        }
    }

    fn inherited_matplotlibrc(config_directory: Option<&Path>) -> Option<PathBuf> {
        if let Some(config) = std::env::var_os("MATPLOTLIBRC").filter(|path| !path.is_empty()) {
            let config = PathBuf::from(config);
            if let Some(config) =
                regular_file(&config).or_else(|| regular_file(&config.join("matplotlibrc")))
            {
                return Some(config);
            }
        }

        regular_file(&config_directory?.join("matplotlibrc"))
    }

    pub(crate) fn matplotlib_cache_directory() -> Option<PathBuf> {
        inherited_matplotlib_directory("XDG_CACHE_HOME", ".cache")
    }

    fn inherited_matplotlib_directory(xdg_variable: &str, xdg_default: &str) -> Option<PathBuf> {
        let directory = match std::env::var_os("MPLCONFIGDIR") {
            Some(directory) if !directory.is_empty() => PathBuf::from(directory),
            Some(_) | None if cfg!(target_os = "linux") => {
                let root = std::env::var_os(xdg_variable)
                    .filter(|path| !path.is_empty())
                    .map(PathBuf::from)
                    .or_else(|| {
                        std::env::var_os("HOME")
                            .filter(|home| !home.is_empty())
                            .map(|home| PathBuf::from(home).join(xdg_default))
                    })?;
                root.join("matplotlib")
            }
            Some(_) | None => {
                PathBuf::from(std::env::var_os("HOME").filter(|home| !home.is_empty())?)
                    .join(".matplotlib")
            }
        };
        if directory.is_absolute() {
            Some(directory)
        } else {
            Some(std::env::current_dir().ok()?.join(directory))
        }
    }

    fn regular_file(path: &Path) -> Option<PathBuf> {
        let path = path.canonicalize().ok()?;
        path.is_file().then_some(path)
    }

    fn path_cstring(path: &Path) -> Result<CString, std::ffi::NulError> {
        #[cfg(unix)]
        {
            use std::os::unix::ffi::OsStrExt;
            CString::new(path.as_os_str().as_bytes())
        }
        #[cfg(windows)]
        {
            CString::new(path.to_string_lossy().as_bytes())
        }
    }

    #[cfg(unix)]
    pub(super) fn set_environment(name: &CStr, value: &CStr, overwrite: bool) -> io::Result<()> {
        if unsafe { libc::setenv(name.as_ptr(), value.as_ptr(), overwrite.into()) } != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }
    #[cfg(windows)]
    pub(super) fn set_environment(name: &CStr, value: &CStr, overwrite: bool) -> io::Result<()> {
        let name = name.to_str().map_err(io::Error::other)?;
        if overwrite || std::env::var_os(name).is_none() {
            let value = value.to_str().map_err(io::Error::other)?;
            synchronize_crt_environment(name, std::ffi::OsStr::new(value))?;
        }
        Ok(())
    }

    #[cfg(windows)]
    pub(super) fn synchronize_crt_environment(
        name: &str,
        value: &std::ffi::OsStr,
    ) -> io::Result<()> {
        use libloading::os::windows::Library;
        use std::os::windows::ffi::OsStrExt;

        let name_wide = std::ffi::OsStr::new(name)
            .encode_wide()
            .chain([0])
            .collect::<Vec<_>>();
        let value_wide = value.encode_wide().chain([0]).collect::<Vec<_>>();
        // Both setters update the Win32 environment too. Console links its
        // CRT statically; R and CPython can retain another loaded CRT's copy.
        // Update that copy even after native R startup, when restoring hints
        // such as RETICULATE_PYTHON before attaching the managed bridge.
        let status = unsafe { libc::wputenv_s(name_wide.as_ptr(), value_wide.as_ptr()) };
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status));
        }
        let Ok(runtime) = Library::open_already_loaded("ucrtbase.dll") else {
            return Ok(()); // No loaded shared CRT has an environment copy to update.
        };
        // SAFETY: The symbol uses the same CRT signature as libc::wputenv_s.
        // The library and both terminated strings live through the call.
        let status = unsafe {
            let putenv = runtime
                .get::<unsafe extern "C" fn(*const u16, *const u16) -> libc::c_int>(b"_wputenv_s\0")
                .map_err(io::Error::other)?;
            putenv(name_wide.as_ptr(), value_wide.as_ptr())
        };
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status));
        }
        Ok(())
    }
}

pub(crate) use platform::{link_matplotlib_caches, matplotlib_cache_directory};
