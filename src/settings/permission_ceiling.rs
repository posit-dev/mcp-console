//! Capture the trusted authority's sandbox permission ceiling once at launch.
//! Ordinary configuration chooses permissions within it for each workload.

mod network;
pub(crate) use network::NetworkRoute;

#[cfg(windows)]
use std::path::Component;
use std::path::Path;
use std::process::Command;

use serde::{Deserialize, Serialize};
use serde_json::Value;

use super::SandboxSettings;

/// Carried only between Console processes, after ordinary configuration resolution.
pub(crate) const POLICY: &str = "_console_permission_ceiling";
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
        skip_serializing_if = "network::Network::is_empty"
    )]
    network: network::Network,
}

#[cfg(windows)]
fn require_unambiguous_path(path: &Path) -> Result<(), &'static str> {
    if !path.is_absolute()
        && (path.has_root() || matches!(path.components().next(), Some(Component::Prefix(_))))
    {
        return Err("drive-relative and root-relative paths are not supported");
    }
    Ok(())
}

impl Captured {
    pub(crate) fn read(source: Source<'_>) -> Result<Self, String> {
        let (document, label, environment) = match source {
            Source::File(path) => {
                let label = format!("sandbox permission ceiling file '{}'", path.display());
                let path = crate::console_paths::expand_home(path)
                    .map_err(|error| format!("cannot resolve {label}: {error}"))?;
                #[cfg(windows)]
                require_unambiguous_path(&path)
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
        let ceiling: PermissionCeiling = serde_json::from_value(value).map_err(|_| {
            format!("{label}: invalid fields or types; expected network.domains.allow_only, network.domains.deny, or network.deny_local_binding")
        })?;
        ceiling.network.validate()?;
        let restrictive = !ceiling.network.is_empty();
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
            settings.insert(POLICY.into(), policy.clone());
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
) -> Result<(), &'static str> {
    if settings.contains_key(POLICY) {
        if no_sandbox {
            return Err(
                "a sandbox permission ceiling requires sandboxing; --no-sandbox and inherited full access are unavailable",
            );
        }
        if crate::warmup::trusted_preparation() {
            return Err(
                "a sandbox permission ceiling cannot be combined with trusted installation warmup",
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

/// Compile the network restrictions to the ordinary runner protocol.
pub(crate) fn prepare_runner(
    command: &mut Command,
    settings: &mut SandboxSettings,
) -> Result<(), String> {
    if let Some(Value::String(name)) = settings.remove(SOURCE_ENVIRONMENT) {
        command.env_remove(&name);
        scrub_environment(settings, &name);
    }
    if settings.contains_key(POLICY) {
        NetworkRoute::for_settings(settings)?.apply(settings)?;
        settings.remove(POLICY);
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
