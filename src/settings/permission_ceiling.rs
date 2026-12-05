//! Capture the trusted authority's sandbox permission ceiling once at launch.
//! Ordinary configuration chooses permissions within it for each workload.

mod network;

use std::path::{Component, Path};
use std::process::Command;

use serde::{Deserialize, Serialize};
use serde_json::Value;

use super::SandboxSettings;

const SOURCE_ENVIRONMENT: &str = "_console_permission_ceiling_environment";

pub(crate) enum Source<'a> {
    File(&'a Path),
    Environment(&'a str),
}

pub(crate) struct Captured {
    environment: Option<String>,
    policy: Option<Value>,
}

#[derive(Default, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
struct PermissionCeiling {
    #[serde(
        deserialize_with = "super::sandbox::mapping",
        skip_serializing_if = "Filesystem::is_empty"
    )]
    filesystem: Filesystem,
    #[serde(
        deserialize_with = "super::sandbox::mapping",
        skip_serializing_if = "Network::is_empty"
    )]
    network: Network,
}

#[derive(Default, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
struct Filesystem {
    deny: Vec<String>,
}

impl Filesystem {
    fn is_empty(&self) -> bool {
        self.deny.is_empty()
    }
}

#[derive(Default, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
struct Network {
    #[serde(
        deserialize_with = "super::sandbox::mapping",
        skip_serializing_if = "Domains::is_empty"
    )]
    domains: Domains,
    deny_local_binding: bool,
}

impl Network {
    fn is_empty(&self) -> bool {
        self.domains.is_empty() && !self.deny_local_binding
    }
}

#[derive(Default, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
struct Domains {
    #[serde(skip_serializing_if = "Option::is_none")]
    allow_only: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    deny: Vec<String>,
}

impl Domains {
    fn is_empty(&self) -> bool {
        self.allow_only.is_none() && self.deny.is_empty()
    }
}

impl Captured {
    pub(crate) fn read(source: Source<'_>) -> Result<Self, String> {
        let (document, label, environment) = match source {
            Source::File(path) => {
                let label = format!("sandbox permission ceiling file '{}'", path.display());
                let path = crate::console_paths::expand_home(path)
                    .map_err(|error| format!("cannot resolve {label}: {error}"))?;
                let read_error = |error: std::io::Error| {
                    if error.kind() == std::io::ErrorKind::NotFound {
                        format!("{label} was not found")
                    } else {
                        format!("cannot read {label}: {error}")
                    }
                };
                if !std::fs::metadata(&path).map_err(read_error)?.is_file() {
                    return Err(format!("{label} must be a regular file"));
                }
                let document = std::fs::read_to_string(path).map_err(read_error)?;
                (document, label, None)
            }
            Source::Environment(name) => {
                if name.is_empty() || name.contains(['=', '\0']) {
                    return Err("--sandbox-permission-ceiling-env requires a valid environment variable name".into());
                }
                // Console recreates its own transport variables at every launch.
                let prefix: String = name.chars().take("MCP_CONSOLE_".len()).collect();
                if same_environment_name(&prefix, "MCP_CONSOLE_") {
                    return Err("--sandbox-permission-ceiling-env cannot use the reserved MCP_CONSOLE_ namespace".into());
                }
                let label = format!("sandbox permission ceiling environment variable '{name}'");
                let document = std::env::var(name)
                    .map_err(|_| format!("{label} is missing or is not valid UTF-8"))?;
                (document, label, Some(name.to_owned()))
            }
        };
        // Parser errors may quote a private path or hostname from the document.
        let value = crate::config::parse_document(&document)
            .map_err(|_| format!("{label}: expected one YAML or JSON mapping"))?;
        let mut ceiling: PermissionCeiling = serde_json::from_value(value).map_err(|_| {
            format!("{label}: invalid fields or types; expected filesystem.deny, network.domains.allow_only, network.domains.deny, or network.deny_local_binding")
        })?;
        for (index, path) in ceiling.filesystem.deny.iter_mut().enumerate() {
            if path.is_empty()
                || path.contains('\0')
                || Path::new(path).components().any(|component| {
                    matches!(component, Component::Normal(value)
                        if value.to_string_lossy().contains(['*', '?', '[', ']', '{', '}']))
                })
            {
                return Err(format!(
                    "sandbox permission ceiling filesystem.deny[{index}]: expected a nonempty literal path without wildcards"
                ));
            }
            let expanded = crate::console_paths::expand_home(Path::new(path)).map_err(|_| {
                format!("sandbox permission ceiling filesystem.deny[{index}]: cannot expand home directory")
            })?;
            *path = std::path::absolute(expanded)
                .map_err(|_| {
                    format!(
                        "sandbox permission ceiling filesystem.deny[{index}]: cannot resolve path"
                    )
                })?
                .into_os_string()
                .into_string()
                .map_err(|_| {
                    format!(
                        "sandbox permission ceiling filesystem.deny[{index}]: path must be UTF-8"
                    )
                })?;
        }
        for (access, domains) in [
            (
                "allow_only",
                ceiling
                    .network
                    .domains
                    .allow_only
                    .as_deref()
                    .unwrap_or_default(),
            ),
            ("deny", ceiling.network.domains.deny.as_slice()),
        ] {
            for (index, domain) in domains.iter().enumerate() {
                crate::settings::sandbox::validate_domain(domain).map_err(|message| {
                    format!(
                        "sandbox permission ceiling network.domains.{access}[{index}]: {message}"
                    )
                })?;
            }
        }
        let restrictive = !ceiling.filesystem.is_empty() || !ceiling.network.is_empty();
        if restrictive && crate::warmup::trusted_preparation() {
            return Err(
                "a sandbox permission ceiling cannot be combined with trusted installation warmup"
                    .into(),
            );
        }
        Ok(Self {
            environment,
            policy: restrictive
                .then(|| serde_json::to_value(ceiling).expect("permission ceiling serializes")),
        })
    }

    pub(crate) fn apply(&self, settings: &mut SandboxSettings) {
        if let Some(policy) = &self.policy {
            settings.insert("permission_ceiling".into(), policy.clone());
        }
        if let Some(name) = &self.environment {
            settings.insert(SOURCE_ENVIRONMENT.into(), name.as_str().into());
            scrub_environment(settings, name);
        }
    }
}

pub(crate) fn require_enforcement(
    settings: &SandboxSettings,
    no_sandbox: bool,
) -> Result<(), String> {
    if settings.contains_key("permission_ceiling") {
        if no_sandbox {
            return Err("a sandbox permission ceiling requires sandboxing; --no-sandbox and inherited full access are unavailable".into());
        }
        if crate::warmup::trusted_preparation() {
            return Err(
                "a sandbox permission ceiling cannot be combined with trusted installation warmup"
                    .into(),
            );
        }
    }
    Ok(())
}

pub(crate) fn remove_source_environment(command: &mut Command, settings: &SandboxSettings) {
    if let Some(name) = source_environment(settings) {
        command.env_remove(name);
    }
}

pub(crate) fn source_environment(settings: &SandboxSettings) -> Option<&str> {
    settings.get(SOURCE_ENVIRONMENT).and_then(Value::as_str)
}

/// Produce the runner's resolved network policy and final native restrictions.
/// The runner never receives a file path or a source environment variable name.
pub(crate) fn prepare_runner(
    command: &mut Command,
    settings: &mut SandboxSettings,
) -> Result<(), String> {
    if let Some(Value::String(name)) = settings.remove(SOURCE_ENVIRONMENT) {
        command.env_remove(&name);
        scrub_environment(settings, &name);
    }
    if let Some(mut ceiling) = settings.remove("permission_ceiling") {
        network::resolve(settings, &ceiling)?;
        // Lower only active restrictions into the native runner's wire format.
        if let Some(network) = ceiling.get_mut("network").and_then(Value::as_object_mut) {
            if network.remove("deny_local_binding") == Some(Value::Bool(true)) {
                network.insert("allow_local_binding".into(), false.into());
            }
            if let Some(domains) = network.get_mut("domains").and_then(Value::as_object_mut)
                && let Some(allowed) = domains.remove("allow_only")
            {
                domains.insert("allow".into(), allowed);
            }
        }
        settings.insert("limits".into(), ceiling);
    }
    Ok(())
}

fn scrub_environment(settings: &mut SandboxSettings, name: &str) {
    if let Some(Value::Object(environment)) = settings.get_mut("environment") {
        environment.retain(|key, _| !same_environment_name(key, name));
    }
}

fn same_environment_name(left: &str, right: &str) -> bool {
    if cfg!(windows) {
        let mut names = Command::new("");
        names.env(left, "").env(right, "");
        names.get_envs().count() == 1
    } else {
        left == right
    }
}
