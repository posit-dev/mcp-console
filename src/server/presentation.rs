//! Tool prose derived only from captured launch configuration.
//! Client discovery guidance: docs/TOOL_DESCRIPTIONS.md#deferred-tool-discovery.
mod requirements;
mod sections;

use std::sync::Arc;

use rmcp::handler::server::router::tool::ToolRouter;
use serde_json::{Map, Value};

use super::ConsoleServer;
use crate::cell::{Interface, Languages};
use crate::settings::{PythonChoice, Resolution, SandboxSettings};

/// Requested interface and preparation mode, never discovered runtime availability.
struct Profile {
    languages: Languages,
    builtin: bool,
    timeout: bool,
    uses_client_profile: bool,
    python: PythonSelection,
    python_requirements: bool,
}

enum PythonSelection {
    Existing,
    Managed(Resolution),
}

impl PythonSelection {
    fn capture(python: Option<&PythonChoice>) -> Self {
        match python {
            Some(python) if python.executable.is_some() => Self::Existing,
            Some(python) => Self::Managed(python.managed.resolution),
            None => {
                let existing = std::env::var_os("RETICULATE_PYTHON")
                    .is_some_and(|python| !python.is_empty() && python != "managed");
                if existing {
                    Self::Existing
                } else {
                    Self::Managed(crate::settings::ManagedPythonSettings::default().resolution)
                }
            }
        }
    }

    fn guidance(&self, requirements_visible: bool) -> &'static str {
        match self {
            Self::Existing => sections::PYTHON_INSTALLED,
            Self::Managed(Resolution::Explicit) => {
                if requirements_visible {
                    sections::PYTHON_EXPLICIT
                } else {
                    sections::PYTHON_INSTALLED
                }
            }
            Self::Managed(Resolution::Implicit) => sections::PYTHON_IMPLICIT,
            Self::Managed(Resolution::Fixed) => sections::PYTHON_FIXED,
            Self::Managed(Resolution::Disabled) => {
                unreachable!("managed Python resolution cannot be disabled")
            }
        }
    }
}

/// Render editable configuration without creating a server or starting runtimes.
pub(crate) fn materialized_tool(
    interface: Interface,
    python: Option<&PythonChoice>,
    policy: &SandboxSettings,
    no_sandbox: bool,
    uses_client_profile: bool,
    tool: &crate::settings::Tool,
    apply_overrides: bool,
) -> crate::settings::Tool {
    let profile = Profile {
        languages: interface.visible,
        builtin: true,
        timeout: tool.enabled("timeout_ms"),
        uses_client_profile,
        python: PythonSelection::capture(python),
        python_requirements: tool.enabled("requirements.python"),
    };
    let mut tool = if apply_overrides {
        tool.clone()
    } else {
        crate::settings::Tool::default()
    };
    let summary = profile.summary();
    tool.description
        .get_or_insert_with(|| profile.description(&summary, policy, no_sandbox));
    tool.instructions.get_or_insert(summary);
    let mut schema = parameter_schema(interface);
    let fields = schema
        .get_mut("properties")
        .and_then(Value::as_object_mut)
        .expect("schema properties");
    profile.configure_fields(fields, interface);
    // Saved selections and policies can change on the next launch. Preserve
    // explicit overrides, but leave generated Python guidance regenerable.
    if let Some(python) = fields.get_mut("python") {
        python
            .as_object_mut()
            .expect("Python parameter schema")
            .remove("description");
    }
    tool.materialize(&schema);
    tool
}

impl ConsoleServer {
    /// MCP and integrator clients share the editable declaration. Keep the
    /// worker's complete snapshot for recording and generation changes.
    pub(super) fn present_requirements(&self, mut snapshot: Value) -> Value {
        retain_requirements(
            snapshot["requirements"]
                .as_object_mut()
                .expect("requirements declaration"),
            self.interface.enabled,
        );
        snapshot
    }

    pub(super) fn configured_presentation(
        interface: Interface,
        builtin: bool,
        python: Option<&PythonChoice>,
        policy: &SandboxSettings,
        no_sandbox: bool,
        uses_client_profile: bool,
        tool: &crate::settings::Tool,
    ) -> Result<(ToolRouter<Self>, String), String> {
        let profile = Profile {
            languages: interface.visible,
            builtin,
            timeout: tool.enabled("timeout_ms"),
            uses_client_profile,
            python: PythonSelection::capture(python),
            python_requirements: tool.enabled("requirements.python"),
        };
        // A launcher can override instructions independently of the tool opening.
        let summary = profile.summary();
        let mut router = Self::tool_router();
        let send = router
            .map
            .get_mut("send")
            .expect("send tool must be registered");
        send.attr.title = Some(profile.title().into());
        send.attr.description = Some(
            tool.description
                .clone()
                .unwrap_or_else(|| profile.description(&summary, policy, no_sandbox))
                .into(),
        );
        let mut schema = parameter_schema(interface);
        let properties = schema
            .get_mut("properties")
            .and_then(Value::as_object_mut)
            .expect("send schema must have object properties");
        profile.configure_fields(properties, interface);
        tool.configure_schema(&mut schema)?;
        send.attr.input_schema = Arc::new(schema);
        Ok((router, tool.instructions.clone().unwrap_or(summary)))
    }
}

/// Shared by configuration discovery and MCP presentation so both validate the same fields.
pub(crate) fn parameter_schema(interface: Interface) -> Map<String, Value> {
    let mut schema =
        (*rmcp::handler::server::common::schema_for_input::<super::arguments::SendArguments>()
            .expect("send arguments must have a valid input schema"))
        .clone();
    let properties = schema
        .get_mut("properties")
        .and_then(Value::as_object_mut)
        .expect("send schema must have object properties");
    let control = properties
        .get_mut("control")
        .and_then(Value::as_object_mut)
        .expect("send control schema must be an object");
    control.insert("type".to_string(), Value::String("string".to_string()));
    if let Some(values) = control.get_mut("enum").and_then(Value::as_array_mut) {
        values.retain(|value| !value.is_null());
    }
    // Omission carries meaning for get/reset. Do not advertise payload defaults.
    let requirements = properties
        .get_mut("requirements")
        .and_then(|requirements| requirements.get_mut("properties"))
        .and_then(Value::as_object_mut)
        .expect("requirements schema properties");
    retain_requirements(requirements, interface.enabled);
    for property in requirements.values_mut() {
        property
            .as_object_mut()
            .expect("requirement property schema")
            .remove("default");
    }
    // Configured fields stay visible even when an interpreter is unavailable.
    for (field, enabled) in [
        ("r", interface.visible.r),
        ("python", interface.visible.python),
        ("sql", interface.visible.sql),
    ] {
        if !enabled {
            properties.shift_remove(field);
        }
    }
    schema
}

/// The complete MCP declaration must also be a valid `set` payload.
fn retain_requirements(fields: &mut Map<String, Value>, enabled: Languages) {
    if !enabled.r {
        fields.shift_remove("r");
    }
    if !enabled.python {
        for field in ["python", "python_version", "exclude_newer"] {
            fields.shift_remove(field);
        }
    }
    if !enabled.sql {
        fields.shift_remove("duckdb");
    }
}

impl Profile {
    /// Static definition title. A single-language interface names its
    /// language; a shared title cannot name one language of several.
    fn title(&self) -> &'static str {
        match (self.languages.r, self.languages.python, self.languages.sql) {
            (true, false, false) => "Run R code",
            (false, true, false) => "Run Python code",
            (false, false, true) => "Run SQL code",
            _ => "Run code",
        }
    }

    fn restricted_guidance(&self) -> bool {
        !(self.languages.r && self.languages.python && self.languages.sql)
    }

    fn multiple_languages(&self) -> bool {
        [self.languages.r, self.languages.python, self.languages.sql]
            .into_iter()
            .filter(|enabled| *enabled)
            .count()
            > 1
    }

    fn language_names(&self) -> String {
        if !self.restricted_guidance() {
            return "R, Python, and SQL".to_string();
        }
        self.languages
            .fields()
            .iter()
            .map(|field| match *field {
                "r" => "R",
                "python" => "Python",
                "sql" => "SQL",
                _ => unreachable!(),
            })
            .collect::<Vec<_>>()
            .join(" and ")
    }

    fn summary(&self) -> String {
        let names = self.language_names();
        let intro = if self.builtin {
            sections::builtin_summary(&names)
        } else {
            format!("Persistent custom-worker {names} REPL.")
        };
        [intro.as_str(), sections::REUSE].join(" ")
    }

    fn description(&self, summary: &str, policy: &SandboxSettings, no_sandbox: bool) -> String {
        let cell = format!(
            "Send one complete {} cell per call.",
            self.languages.cell_fields()
        );
        let mut paragraphs = vec![summary.to_owned()];
        if self.builtin {
            paragraphs.push([cell.as_str(), sections::DISPLAY].join(" "));
            paragraphs.push(self.language_guidance());
            if self.languages.sql {
                paragraphs.push(sections::SQL_FILES.to_owned());
            }
        } else {
            paragraphs.push(cell);
            let mut guidance = vec![if self.restricted_guidance() {
                sections::CUSTOM_SELECTED_CAPABILITIES
            } else {
                sections::CUSTOM_CAPABILITIES
            }];
            if self.multiple_languages() {
                guidance.push(sections::CUSTOM_SWITCHING);
            }
            paragraphs.push(guidance.join(" "));
        }
        let polling = if self.timeout {
            sections::POLLING
        } else {
            sections::POLLING_DEFAULT_TIMEOUT
        };
        paragraphs.push([sections::SEND_ORDERING, polling].join(" "));
        paragraphs.push(sections::OUTPUT.to_owned());
        paragraphs.push(description_for_launch(
            policy,
            no_sandbox,
            self.uses_client_profile,
        ));
        paragraphs.join("\n\n")
    }

    fn language_guidance(&self) -> String {
        if self.languages.r && self.languages.python {
            let workflow = sections::bridge_workflow(&self.language_names());
            return [sections::SWITCHING, &workflow].join(" ");
        }
        let mut parts = Vec::new();
        if self.multiple_languages() {
            parts.push(sections::SWITCHING);
        }
        if self.languages.sql {
            parts.push(sections::SQL_SELECTION);
        }
        if self.languages.r {
            parts.push(sections::R_SELECTION);
        }
        if self.languages.python {
            parts.push(sections::PYTHON_SELECTION);
        }
        parts.join(" ")
    }

    fn configure_fields(&self, properties: &mut Map<String, Value>, interface: Interface) {
        if self.builtin {
            for (field, description) in [
                ("r", r_description_for(interface)),
                (
                    "python",
                    python_description_for(interface, &self.python, self.python_requirements),
                ),
                ("sql", sql_description_for(interface)),
            ] {
                if let Some(property) = properties.get_mut(field) {
                    property["description"] = description.into();
                }
            }
        } else {
            for (field, section) in [
                ("r", sections::CUSTOM_R),
                ("python", sections::CUSTOM_PYTHON),
                ("sql", sections::CUSTOM_SQL),
            ] {
                if let Some(property) = properties.get_mut(field) {
                    property["description"] = section.into();
                }
            }
        }
        if self.restricted_guidance() {
            properties["control"]["description"] = [sections::CONTROL, sections::RESTART_SELECTED]
                .join(" ")
                .into();
        }
        requirements::configure(properties, interface, self.builtin);
    }
}

// Schemars uses the same named sections for the ordinary field metadata.
pub(super) fn timeout_description() -> String {
    sections::TIMEOUT.to_string()
}

pub(super) fn r_description() -> String {
    r_description_for(Interface::all())
}

fn r_description_for(interface: Interface) -> String {
    let languages = interface.visible;
    let mut parts = vec![sections::R_RUNTIME];
    if languages.python {
        parts.push(sections::R_BRIDGE);
    }
    if languages.sql {
        parts.push(if interface.enabled.python {
            sections::R_SQL
        } else {
            sections::R_SQL_NATIVE
        });
        parts.push(sections::R_SQL_RESULTS);
    }
    parts.extend([sections::R_PLOTS, sections::R_SCRIPT]);
    parts.join(" ")
}

pub(super) fn python_description() -> String {
    python_description_for(
        Interface::all(),
        &PythonSelection::Managed(crate::settings::ManagedPythonSettings::default().resolution),
        true,
    )
}

fn python_description_for(
    interface: Interface,
    python: &PythonSelection,
    requirements_visible: bool,
) -> String {
    let languages = interface.visible;
    let mut parts = vec![
        sections::PYTHON_RUNTIME,
        python.guidance(requirements_visible),
    ];
    if languages.r {
        parts.push(sections::PYTHON_BRIDGE);
    }
    if languages.sql {
        parts.push(if interface.enabled.r {
            sections::PYTHON_SQL
        } else {
            sections::PYTHON_SQL_NATIVE
        });
        parts.push(sections::PYTHON_SQL_RESULTS);
        if interface.enabled.r {
            parts.push(if languages.r {
                sections::PYTHON_SQL_R
            } else {
                sections::PYTHON_SQL_BRIDGED
            });
        }
        parts.push(sections::PYTHON_SQL_FRAMES);
    }
    parts.push(sections::PYTHON_PLOTS);
    if languages.r {
        parts.push(sections::PYTHON_R_PLOTS);
    }
    parts.join(" ")
}

pub(super) fn sql_description() -> String {
    sql_description_for(Interface::all())
}

fn sql_description_for(interface: Interface) -> String {
    let mut parts = vec![sections::SQL_RUNTIME];
    // With one provider, its source field already explains result retrieval
    // when visible. SQL alone cannot call the native helper.
    if interface.enabled.r && interface.enabled.python {
        parts.extend([
            sections::SQL_FETCH,
            sections::SQL_ROWS,
            sections::SQL_TRANSFER,
        ]);
    }
    parts.push(sections::SQL_DRIVER);
    if interface.visible.r {
        parts.push(sections::SQL_R);
    }
    parts.push(sections::SQL_OPERATIONS);
    parts.join(" ")
}

pub(super) fn control_description() -> String {
    [sections::CONTROL, sections::RESTART].join(" ")
}

pub(super) fn stdin_description() -> String {
    sections::STDIN.to_owned()
}

pub(super) fn requirements_description() -> String {
    requirements::DESCRIPTION.to_owned()
}

fn description_for_launch(
    policy: &SandboxSettings,
    no_sandbox: bool,
    uses_client_profile: bool,
) -> String {
    if uses_client_profile {
        return sections::CLIENT_PROFILE.to_owned();
    }
    if no_sandbox {
        return sections::NO_SANDBOX.to_owned();
    }
    let network_access = if policy.contains_key("proxy") {
        "can access the network subject to the launcher's proxy settings"
    } else {
        match policy.get("network").and_then(serde_json::Value::as_str) {
            Some("enabled") => "can directly access the network",
            Some("restricted") => "cannot directly access the network",
            _ => unreachable!("normalized worker network choice"),
        }
    };
    let mut writable = match crate::settings::Tempdir::from_settings(policy) {
        crate::settings::Tempdir::Managed(_) => vec![if cfg!(windows) {
            "private `TMPDIR` (also `TEMP` and `TMP`)".to_string()
        } else {
            "private `TMPDIR`".to_string()
        }],
        crate::settings::Tempdir::ReadWrite => vec!["host temporary directories".to_string()],
        crate::settings::Tempdir::ReadOnly => Vec::new(),
    };
    if policy
        .get("extends")
        .is_some_and(|profile| profile == ":workspace")
    {
        writable.push("workspace".to_string());
    }
    if let Some(entries) = policy
        .get("filesystem")
        .and_then(|filesystem| filesystem.get("entries"))
        .and_then(Value::as_array)
    {
        for entry in entries {
            if entry.get("access").and_then(Value::as_str) == Some("write")
                && let Some(path) = entry.get("path").and_then(|path| path.get("path"))
            {
                writable.push(format!("`{path}`"));
            }
        }
    }
    let writable = format!(
        "Writable locations: {}; subject to more specific read/deny rules",
        if writable.is_empty() {
            "none".to_string()
        } else {
            writable.join(", ")
        }
    );
    format!(
        "Evaluated code can read host files subject to configured restrictions and {network_access}. \
         {writable}. \
         Package preparation may execute installation or build code with separate filesystem \
         and network permissions; use only trusted dependencies."
    )
}
