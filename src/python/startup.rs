//! CPython bootstrap operations, independent of the R/reticulate adapter.
//! Interpreter lifetime and setup completion are retained by `library`.

use super::ImportResolution;
use std::path::Path;

#[derive(Clone, Debug, PartialEq, Eq, serde::Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SelectedPython {
    pub(crate) python: String,
    pub(crate) libpython: String,
    pub(crate) python_home: String,
}

pub(crate) fn initialize_selected(configuration: &super::NativePython) -> Result<bool, String> {
    super::library::initialize(configuration, std::env::var_os("RETICULATE_PYTHON"))
}

// Invoked once, after selection validation and before CPython runs any hooks.
// These process-wide changes share the serialized interpreter thread. They
// remain committed with the interpreter even when bridge attachment fails.
pub(super) fn configure_process_environment(selected: &super::NativePython) -> Result<(), String> {
    let executable = Path::new(&selected.embedding.python);
    let directory = executable
        .parent()
        .ok_or("selected Python has no parent directory")?;
    let mut path = vec![directory.to_path_buf()];
    if let Some(inherited) = std::env::var_os("PATH") {
        path.extend(std::env::split_paths(&inherited));
    }
    let path = std::env::join_paths(path).map_err(|error| error.to_string())?;
    // The current process loads the inspected library by absolute path. Linux
    // children also need the selected installation's dependent library paths.
    #[cfg(target_os = "linux")]
    let libraries = {
        let mut libraries = vec![Path::new(&selected.prefix).join("lib")];
        if selected.base_prefix != selected.prefix {
            libraries.push(Path::new(&selected.base_prefix).join("lib"));
        }
        if let Some(inherited) = std::env::var_os("LD_LIBRARY_PATH") {
            libraries.extend(std::env::split_paths(&inherited));
        }
        std::env::join_paths(libraries).map_err(|error| error.to_string())?
    };
    // CPython reads pyvenv.cfg from the preserved program name. Setting the
    // base PythonHome overrides the virtualenv and would require reactivation.
    unsafe {
        std::env::remove_var("PYTHONHOME");
        std::env::remove_var("PYTHONPLATLIBDIR");
        std::env::set_var("PATH", path);
        #[cfg(target_os = "linux")]
        std::env::set_var("LD_LIBRARY_PATH", libraries);
        if selected.prefix != selected.base_prefix {
            std::env::set_var("VIRTUAL_ENV", &selected.prefix);
        } else {
            std::env::remove_var("VIRTUAL_ENV");
        }
        if let Some(path) = std::env::var_os("RETICULATE_PYTHONPATH") {
            std::env::set_var("PYTHONPATH", path);
        }
    }
    Ok(())
}

pub(super) fn install_services(libpython: &Path) -> Result<(), String> {
    // Reticulate calls this after its own stream and input hooks. Reasserting
    // the interrupt handler is intentional when those hooks run again.
    super::library::load(libpython)?;
    super::library::install_services()
}

/// Reticulate publishes its own requirements from the onPyInit hook.
pub(crate) fn setup_runtime(libpython: &Path, managed: bool) -> Result<bool, String> {
    if !install_runtime(libpython, managed)? {
        return Ok(false);
    }
    super::library::mark_runtime_configured()?;
    Ok(true)
}

/// Install the shared evaluator after the selected interpreter is live.
/// Successful steps remain in the process-lifetime library state, so a later
/// call resumes incomplete setup without replacing the interpreter.
fn install_runtime(libpython: &Path, managed: bool) -> Result<bool, String> {
    super::library::load(libpython)?;
    if super::library::runtime_configured()? {
        return Ok(true);
    }
    // The hook may already have installed services. Native callers arrive
    // here directly, and perform the same installation once.
    if !super::library::services_installed()? {
        install_services(libpython)?;
    }
    let site_initialized = super::library::initialize_site()?;
    // Startup customizations precede evaluator defaults. Install the evaluator
    // even after an interrupted hook so it can report the retained exception.
    super::library::install_runtime(super::RUNTIME_SOURCE)?;
    if !site_initialized {
        return Ok(false);
    }
    if !crate::sql::install_python_runtime()? {
        return Ok(false);
    }
    if !crate::worker::r_available() {
        super::library::configure_native_sql()?;
    }
    if !super::library::configure_environment()? {
        return Err("Python environment setup failed; restart required".into());
    }
    if !super::library::configure_module_defaults()? {
        return Ok(false);
    }
    if !super::library::configure_import_resolution(import_policy(managed))? {
        return Ok(false);
    }
    if managed
        && !super::environment::initialize(
            libpython
                .to_str()
                .ok_or("Python library path is not UTF-8")?,
        )?
    {
        return Ok(false);
    }
    Ok(true)
}

fn import_policy(managed: bool) -> ImportResolution {
    if !managed {
        return ImportResolution::Native;
    }
    let selection = super::SELECTION
        .get()
        .expect("runtime capabilities are configured before Python setup");
    if selection.automatic_python_resolution {
        ImportResolution::Implicit
    } else {
        ImportResolution::Native
    }
}

pub(crate) fn finish_initialization() -> Result<(), String> {
    super::library::finish_initialization()
}

/// Initialize a host-selected interpreter without constructing an R adapter.
/// Successful return includes environment, SQL, and import-resolution setup.
pub(super) fn initialize_native(
    configuration: &super::NativePython,
    managed: bool,
    reticulate_python: Option<std::ffi::OsString>,
) -> Result<bool, super::PythonResolutionFailure> {
    let selected = &configuration.embedding;
    super::library::initialize(configuration, reticulate_python)?;
    let result = install_runtime(Path::new(&selected.libpython), managed);
    // An incomplete setup retains its exception for the requesting runtime.
    // Infrastructure failures still have to report it before returning.
    if result.is_err() {
        super::library::display_setup_exception()?;
    }
    let finished = finish_initialization();
    let installed = result?;
    finished?;
    if !installed {
        if managed {
            super::requirements::interrupt_initialization();
        }
        return Ok(false);
    }
    if managed && !super::requirements::initialized() {
        let manifest = super::requirements::declaration()?;
        super::requirements::initialize(configuration, manifest)?;
    }
    // Renewal can be interrupted after installation. Serial and immediate
    // callers must see the runtime as ready only after managed activation.
    super::library::mark_runtime_configured()?;
    Ok(true)
}
