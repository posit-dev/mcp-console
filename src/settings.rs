//! Trusted application settings, captured before starting a session or workload.

use std::ffi::OsStr;
use std::path::{Path, PathBuf};

use serde::Deserialize;
use serde_json::{Map, Value};

pub(crate) mod materialize;
mod python;
mod resolution;
mod sandbox;
#[cfg(any(unix, windows))]
pub(crate) use sandbox::capture_filesystem_paths;
pub(crate) use sandbox::{
    PolicyContext, Profile, ProfileSelection, Tempdir, apply_workspace_profile,
    materialize_settings as materialize_sandbox, resolve_writable_root, revalidate_writable_roots,
};
pub(crate) const SANDBOX_MARKER: &str = "MCP_CONSOLE_SANDBOX";
pub(crate) const MANAGED_TEMPDIR_ENVIRONMENT: &str = "MCP_CONSOLE_MANAGED_TEMPDIR";
mod tool;
pub(crate) use python::Managed as ManagedPythonSettings;
pub(crate) use python::PythonChoice;
pub(crate) use resolution::Resolution;
pub(crate) use tool::Tool;
pub(crate) mod startup;

pub const ENVIRONMENT: &str = "MCP_CONSOLE_SANDBOX_SETTINGS";

/// Apply workload environment controls to a child, never the supervisor.
pub fn configure_environment(command: &mut std::process::Command, settings: &SandboxSettings) {
    if settings.get("inherit_environment") == Some(&Value::Bool(false)) {
        command.env_clear();
    }
    if let Some(Value::Object(environment)) = settings.get("environment") {
        command.envs(
            environment
                .iter()
                .map(|(name, value)| (name, value.as_str().expect("captured string environment"))),
        );
    }
}

/// Captured native policy and Console launch metadata. The frontend consumes
/// temporary-storage selection and relative-grant markers before native handoff.
pub type SandboxSettings = Map<String, Value>;

// Retain conditional rules through configuration export. Capture existence once
// when selecting a launch policy, before handing ordinary rules to the runner.
const IF_EXISTS: &str = "_console_if_exists";

pub(crate) fn environment_path(settings: &SandboxSettings, name: &str) -> Option<PathBuf> {
    let inherit = settings.get("inherit_environment") != Some(&Value::Bool(false));
    settings
        .get("environment")
        .and_then(|values| {
            if cfg!(windows) {
                values
                    .as_object()?
                    .iter()
                    .find(|(key, _)| key.eq_ignore_ascii_case(name))
                    .map(|(_, value)| value)
            } else {
                values.get(name)
            }
        })
        .and_then(Value::as_str)
        .map(PathBuf::from)
        .or_else(|| {
            inherit
                .then(|| std::env::var_os(name).map(PathBuf::from))
                .flatten()
        })
        .filter(|path| !path.as_os_str().is_empty())
}

#[derive(Clone)]
pub(crate) enum Cache {
    Managed,
    Host,
    Directory(PathBuf),
}

impl<'de> Deserialize<'de> for Cache {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        match Value::deserialize(deserializer)? {
            Value::String(mode) if matches!(mode.as_str(), "managed" | "console") => {
                Ok(Self::Managed)
            }
            Value::String(mode) if mode == "host" => Ok(Self::Host),
            Value::Object(mut fields) if fields.len() == 1 && fields.contains_key("directory") => {
                PathBuf::deserialize(fields.remove("directory").expect("directory mapping"))
                    .map(Self::Directory)
                    .map_err(serde::de::Error::custom)
            }
            _ => Err(serde::de::Error::custom(
                "expected managed, host, or a directory mapping",
            )),
        }
    }
}

/// Preserve Console's assignments and removals after project environment controls.
pub fn preserve_environment<'a>(
    policy: &mut SandboxSettings,
    values: impl IntoIterator<Item = (&'a OsStr, Option<&'a OsStr>)>,
) -> Result<(), String> {
    let inherit = policy.get("inherit_environment") != Some(&Value::Bool(false));
    if !inherit {
        policy
            .entry("environment")
            .or_insert_with(|| Value::Object(Map::new()));
    }
    if let Some(Value::Object(environment)) = policy.get_mut("environment") {
        for (name, value) in values {
            let name = name
                .to_str()
                .ok_or_else(|| "worker environment name must be UTF-8".to_string())?;
            let key = if cfg!(windows) {
                environment
                    .keys()
                    .find(|key| {
                        // Match the child process's comparison, including
                        // Unicode, when protecting Console-owned names.
                        let mut names = std::process::Command::new("");
                        names.env(key.as_str(), "").env(name, "");
                        names.get_envs().count() == 1
                    })
                    .cloned()
                    .unwrap_or_else(|| name.to_owned())
            } else {
                name.to_owned()
            };
            // Keep invalid native values for execution-host validation, even
            // when Console owns the assignment or removal of a valid value.
            if environment
                .get(&key)
                .is_some_and(|value| !value.is_string())
            {
                continue;
            }
            environment.remove(&key);
            if !inherit && let Some(value) = value {
                let value = value.to_str().ok_or_else(|| {
                    format!("worker environment value for '{name}' must be UTF-8")
                })?;
                environment.insert(name.into(), value.into());
            }
        }
    }
    Ok(())
}

/// Recognize native unit variants for application additions and descriptions.
/// This does not validate or transform policy values sent to the runner.
pub fn native_variant_name(value: &Value) -> Option<&str> {
    match value {
        Value::String(name) => Some(name),
        Value::Object(object) if object.len() == 1 => object
            .iter()
            .next()
            .and_then(|(name, value)| value.is_null().then_some(name.as_str())),
        _ => None,
    }
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Project {
    tool: Tool,
    #[serde(deserialize_with = "sandbox::mapping")]
    sessions: Sessions,
    startup: Option<startup::Startup>,
    cache: Option<Cache>,
    python: Option<python::Python>,
    #[serde(deserialize_with = "r_settings")]
    r: Option<R>,
    #[serde(deserialize_with = "sandbox::optional_mapping")]
    sql: Option<Sql>,
    languages: Option<Vec<crate::cell::Language>>,
    #[serde(default = "inherit_by_default")]
    inherit_environment: bool,
    #[serde(deserialize_with = "environment")]
    environment: std::collections::BTreeMap<String, String>,
    #[serde(deserialize_with = "sandbox::optional_mapping")]
    sandbox: Option<sandbox::Sandbox>,
    #[serde(deserialize_with = "sandbox::mapping")]
    resolver: Resolver,
}

#[derive(Clone, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct Sessions {
    pub max: Option<std::num::NonZeroUsize>,
}

#[derive(Clone, Default, serde::Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct R {
    #[serde(deserialize_with = "sandbox::supplied", skip_serializing)]
    pub enabled: Option<bool>,
    // Workers receive the accepted installation; only the controller selects a launcher.
    #[serde(skip_serializing)]
    pub executable: Option<PathBuf>,
    #[serde(deserialize_with = "sandbox::supplied", skip_serializing)]
    pub packages: Option<Vec<String>>,
    #[serde(skip_serializing)]
    pub resolution: Resolution,
    pub vanilla: bool,
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Sql {
    #[serde(deserialize_with = "sandbox::supplied")]
    enabled: Option<bool>,
}

fn r_settings<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<Option<R>, D::Error> {
    let value = Value::deserialize(deserializer)?;
    if value.is_null() {
        return Ok(None);
    }
    sandbox::mapping(value)
        .map(Some)
        .map_err(serde::de::Error::custom)
}

fn inherit_by_default() -> bool {
    true
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Resolver {
    #[serde(deserialize_with = "sandbox::supplied")]
    inherit_environment: Option<bool>,
    #[serde(deserialize_with = "environment")]
    environment: std::collections::BTreeMap<String, String>,
    #[serde(deserialize_with = "sandbox::optional_mapping")]
    sandbox: Option<sandbox::Sandbox>,
}

fn environment<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<std::collections::BTreeMap<String, String>, D::Error> {
    use serde::de::Error as _;
    let values: std::collections::BTreeMap<String, Value> = sandbox::mapping(deserializer)?;
    values
        .into_iter()
        .map(|(name, value)| {
            let value = value.as_str().ok_or_else(|| {
                D::Error::custom(format!("{name}: environment values must be strings"))
            })?;
            Ok((name, value.to_owned()))
        })
        .collect()
}

#[derive(Default)]
pub(crate) struct Captured {
    pub enabled: crate::cell::Languages,
    pub profile: Option<ProfileSelection>,
    pub network_explicit: bool,
    pub preserve_tool_overrides: bool,
    pub tool: Tool,
    pub sessions: Sessions,
    pub startup: Option<startup::Startup>,
    pub cache: Option<Cache>,
    pub python: Option<PythonChoice>,
    pub r: Option<R>,
    pub languages: Option<crate::cell::Languages>,
    pub policy: SandboxSettings,
    pub resolver: SandboxSettings,
    pub sandbox_requested: bool,
    pub resolver_sandbox_requested: bool,
}

pub fn discover(
    directory: &Path,
    overrides: &crate::cli::ConfigOverrides,
) -> Result<Captured, String> {
    read(directory, overrides).map(|(captured, _)| captured)
}

pub(crate) fn read(
    directory: &Path,
    overrides: &crate::cli::ConfigOverrides,
) -> Result<(Captured, Value), String> {
    if let Some(path) = overrides
        .optional_config_file
        .iter()
        .find(|path| !overrides.config_file.contains(path))
    {
        return Err(format!(
            "--optional-config-file '{}' must also be selected with --config-file",
            path.display()
        ));
    }
    let mut paths = overrides.config_file.clone();
    let required_files: Vec<_> = paths
        .iter()
        .filter(|path| !overrides.optional_config_file.contains(path))
        .cloned()
        .collect();
    // Select sources before resolving or inspecting them. Explicit selection and
    // global exclusions must not resolve Console home for configuration discovery.
    if !paths.is_empty() {
        if overrides.no_config || overrides.no_global_config || overrides.no_project_config {
            return Err("--config-file cannot be combined with --no-config, --no-global-config, or --no-project-config".into());
        }
    } else if !overrides.no_config {
        if !overrides.no_global_config
            && let Some(home) = crate::console_paths::home_console_directory()?
        {
            paths.push(home.join("config.yaml"));
        }
        if !overrides.no_project_config {
            paths.push(PathBuf::from(".agents/console/config.yaml"));
        }
    }
    let crate::config::Loaded { value, paths } = crate::config::load(
        directory,
        &paths,
        &overrides.default_values,
        &overrides.values,
        &required_files,
    )?;
    let files = paths
        .iter()
        .map(|path| path.display().to_string())
        .collect::<Vec<_>>()
        .join(", ");
    let name = match (paths.len(), overrides.values.is_empty()) {
        (0, true) => "configuration".into(),
        (0, false) => "configuration with CLI overrides".into(),
        (1, true) => files,
        (_, true) => format!("configuration from {files}"),
        (_, false) => format!("configuration from {files} with CLI overrides"),
    };
    capture(directory, value, name)
}

pub fn from_configuration_environment(
    directory: &Path,
    name: &str,
    overrides: &crate::cli::ConfigOverrides,
) -> Result<Captured, String> {
    let value =
        crate::config::load_environment(name, &overrides.default_values, &overrides.values)?;
    let mut source = format!("configuration environment '{name}'");
    if !overrides.values.is_empty() {
        source.push_str(" with CLI overrides");
    }
    capture(directory, Some(value), source).map(|(captured, _)| captured)
}

pub(crate) fn capture(
    directory: &Path,
    value: Option<Value>,
    name: String,
) -> Result<(Captured, Value), String> {
    let mut value = value.unwrap_or_else(|| serde_json::json!({}));
    let mut project: Project =
        serde_path_to_error::deserialize(value.clone()).map_err(|error| {
            format!("{name}: {error}; see docs/CONFIGURATION.md for the public format")
        })?;
    let enabled = crate::cell::Languages {
        r: project.r.as_ref().and_then(|r| r.enabled).unwrap_or(true),
        python: project
            .python
            .as_ref()
            .and_then(|python| python.enabled)
            .unwrap_or(true),
        sql: project
            .sql
            .as_ref()
            .and_then(|sql| sql.enabled)
            .unwrap_or(true),
    };
    if !enabled.r && !enabled.python {
        return Err(format!(
            "{name}: at least one of R or Python must be enabled"
        ));
    }
    if let Some(Cache::Directory(path)) = &mut project.cache {
        if path.as_os_str().is_empty() {
            return Err(format!("{name}: cache.directory must not be empty"));
        }
        let expanded = crate::console_paths::expand_home(path)
            .map_err(|error| format!("{name}: cache.directory: {error}"))?;
        *path = std::path::absolute(directory.join(expanded))
            .map_err(|error| format!("{name}: cannot locate cache.directory: {error}"))?;
    }
    if let Some(packages) = project.r.as_ref().and_then(|r| r.packages.as_ref()) {
        if !enabled.r && !packages.is_empty() {
            return Err(format!(
                "{name}: nonempty r.packages requires r.enabled=true"
            ));
        }
        crate::worker_client::validate_r_requirements(packages)
            .map_err(|error| format!("{name}: r.packages: {error}"))?;
        if !packages.is_empty() && project.r.as_ref().unwrap().resolution == Resolution::Disabled {
            return Err(format!(
                "{name}: r.packages must be empty under r.resolution=disabled; use fixed to prepare configured packages"
            ));
        }
    }
    if let Some(r) = &mut project.r
        && let Some(path) = &mut r.executable
    {
        if !enabled.r {
            return Err(format!("{name}: r.executable requires r.enabled=true"));
        }
        if path.as_os_str().is_empty() {
            return Err(format!(
                "{name}: r.executable must name an R executable or launcher"
            ));
        }
        *path = crate::console_paths::expand_home(path)
            .map_err(|error| format!("{name}: r.executable: {error}"))?;
        *path = std::path::absolute(&*path)
            .map_err(|error| format!("{name}: cannot locate r.executable: {error}"))?;
    }
    if let Some(startup) = &project.startup {
        if !enabled.sql {
            return Err(format!(
                "{name}: startup selects a SQL connection and requires sql.enabled=true"
            ));
        }
        match startup.language {
            startup::Language::R if !enabled.r => {
                return Err(format!("{name}: R startup source requires r.enabled=true"));
            }
            startup::Language::Python if !enabled.python => {
                return Err(format!(
                    "{name}: Python startup source requires python.enabled=true"
                ));
            }
            _ => {}
        }
        startup
            .validate()
            .map_err(|error| format!("{name}: {error}"))?;
    }
    let languages = project
        .languages
        .map(|selected| {
            if selected.is_empty() {
                return Err(format!(
                    "{name}: languages must contain at least one of r, python, or sql"
                ));
            }
            let mut languages = crate::cell::Languages::default();
            for language in selected {
                match language {
                    crate::cell::Language::R => languages.r = true,
                    crate::cell::Language::Python => languages.python = true,
                    crate::cell::Language::Sql => languages.sql = true,
                }
            }
            Ok(languages)
        })
        .transpose()?;
    project
        .tool
        .validate(languages, enabled)
        .map_err(|error| format!("{name}: {error}"))?;
    let sandbox_requested = project.sandbox.is_some();
    let profile = project
        .sandbox
        .as_ref()
        .and_then(|sandbox| sandbox.profile.clone());
    let network_explicit = value.pointer("/sandbox/network").is_some();
    let resolver_sandbox_requested = project.resolver.sandbox.is_some();
    let mut policy = project
        .sandbox
        .unwrap_or_default()
        .compile(false)
        .map_err(|error| format!("{name}: {error}"))?;
    let mut resolver = project
        .resolver
        .sandbox
        .unwrap_or_default()
        .compile(true)
        .map_err(|error| format!("{name}: {error}"))?;
    let mut resolver_environment = project.environment.clone();
    resolver_environment.extend(project.resolver.environment);
    for (scope, settings, inherit, environment) in [
        (
            "environment",
            &mut policy,
            project.inherit_environment,
            project.environment,
        ),
        (
            "resolver.environment",
            &mut resolver,
            project
                .resolver
                .inherit_environment
                .unwrap_or(project.inherit_environment),
            resolver_environment,
        ),
    ] {
        if cfg!(windows) {
            // Use Command's native key comparison, including Unicode, so
            // validation and the eventual child environment agree.
            let mut names = std::process::Command::new("");
            for (index, key) in environment.keys().enumerate() {
                names.env(key, "");
                if names.get_envs().count() != index + 1 {
                    return Err(format!(
                        "{name}: {scope}: case-insensitive environment names must be unique on Windows; duplicate {key:?}"
                    ));
                }
            }
        }
        if !inherit {
            settings.insert("inherit_environment".into(), false.into());
        }
        if !environment.is_empty() {
            settings.insert(
                "environment".into(),
                serde_json::to_value(environment).expect("string environment"),
            );
        }
    }
    let python = project
        .python
        .map(python::Python::capture)
        .transpose()?
        .and_then(|(choice, configuration)| {
            value["python"] = configuration;
            choice
        });
    Ok((
        Captured {
            enabled,
            profile,
            network_explicit,
            preserve_tool_overrides: false,
            tool: project.tool,
            sessions: project.sessions,
            r: project.r,
            startup: project.startup,
            cache: project.cache,
            languages,
            python,
            policy,
            resolver,
            sandbox_requested,
            resolver_sandbox_requested,
        },
        value,
    ))
}

pub fn from_environment(name: &str) -> Result<SandboxSettings, String> {
    let value = std::env::var(name)
        .map_err(|error| format!("cannot read sandbox settings environment '{name}': {error}"))?;
    serde_json::from_str(&value)
        .map_err(|error| format!("invalid sandbox settings environment '{name}': {error}"))
}
