use std::collections::BTreeSet;

use serde::{Deserialize, Serialize};

use crate::cell::Language;

pub(crate) const DEFAULT_PYTHON_PACKAGES: &[&str] = &["numpy", "pandas", "matplotlib", "plotnine"];
pub(crate) const DEFAULT_NATIVE_PYTHON_PACKAGES: &[&str] =
    &["numpy", "pandas", "matplotlib", "plotnine", "duckdb"];

pub(crate) fn deserialize_payload_free<'de, D>(deserializer: D) -> Result<(), D::Error>
where
    D: serde::Deserializer<'de>,
{
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct PayloadFree {}

    PayloadFree::deserialize(deserializer).map(drop)
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum RResolutionFailureKind {
    Host,
    Interrupted,
    Operation,
}

/// The first cell also owns managed input during worker bootstrap.
#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct KernelRequest {
    pub(crate) allow_stdin: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub(crate) silent: bool,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum ServerMessage {
    Tools {
        command: ToolCommand,
    },
    EvaluatePriority {
        request_id: u64,
        execution: PriorityExecution,
        source: String,
    },
    #[serde(deserialize_with = "deserialize_payload_free")]
    PriorityReady,
    KernelInput {
        prompt_id: u64,
        data: String,
    },
    Evaluate {
        language: Language,
        source: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        kernel: Option<KernelRequest>,
    },
    PrepareR {
        library: String,
    },
    RResolved {
        library: String,
    },
    RResolutionFailed {
        failure: RResolutionFailureKind,
        message: String,
    },
    PreparePython {
        packages: Vec<String>,
    },
    PythonResolved {
        python: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        native: Option<Box<NativePythonActivation>>,
    },
    PythonResolutionFailed {
        message: String,
    },
    PythonVersionResolved {
        version: String,
    },
    PythonVersionResolutionFailed {
        message: String,
    },
    #[serde(deserialize_with = "deserialize_payload_free")]
    Shutdown,
}

pub(crate) const MAX_TOOL_FRAME: usize = 1024 * 1024;

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ToolDefinition {
    pub(crate) registration: u64,
    pub(crate) description: String,
    pub(crate) metadata_json: Option<String>,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum ToolCommand {
    #[serde(deserialize_with = "deserialize_payload_free")]
    CancelPending,
    Set {
        request_id: Option<u64>,
        name: String,
        definition: Option<ToolDefinition>,
    },
    Result {
        call_id: u64,
        result: ToolResult,
    },
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ToolResult {
    // Keep application data as JSON text across the private envelopes. Extra
    // nesting there must not change its numeric values or the decoder limit.
    Value(String),
    Error(ToolError),
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ToolError {
    pub(crate) code: String,
    pub(crate) message: String,
}

impl ToolError {
    pub(crate) fn disconnected() -> Self {
        Self::new("disconnected", "Integrator disconnected")
    }

    pub(crate) fn too_large() -> Self {
        Self::new(
            "message_too_large",
            "Tool message exceeds the 1 MiB frame limit",
        )
    }

    pub(crate) fn new(code: &str, message: impl Into<String>) -> Self {
        Self {
            code: code.into(),
            message: message.into(),
        }
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ToolCall {
    #[serde(skip_serializing)]
    pub(crate) registration: u64,
    pub(crate) name: String,
    args: Box<serde_json::value::RawValue>,
    kwargs: Box<serde_json::value::RawValue>,
}

impl ToolCall {
    pub(crate) fn parse(request: &str) -> Result<Self, String> {
        // RawValue preserves the exact JSON supplied by Python, including
        // whitespace. Forward only a single line with the two container types.
        let call: Self = serde_json::from_str(request).map_err(|error| error.to_string())?;
        if request.contains('\n')
            || !call.args.get().starts_with('[')
            || !call.kwargs.get().starts_with('{')
        {
            return Err("expected one JSON line with an args array and a kwargs object".into());
        }
        Ok(call)
    }
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum ToolEvent {
    Changed {
        request_id: u64,
        error: Option<ToolError>,
    },
    Call {
        call_id: u64,
        request_json: String,
    },
    Cancel {
        call_id: u64,
    },
}

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum PriorityExecution {
    RReentrant,
    PythonThread,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum PriorityEvent {
    Output { data: String, diagnostic: bool },
    Image { data: String, mime_type: String },
    ExecutionError { error: ExecutionError },
    Completed { error: Option<String> },
}

#[derive(Clone, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PythonRequirementManifest {
    pub(crate) packages: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub(crate) python_version: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) exclude_newer: Option<String>,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct NativePythonActivation {
    pub(crate) selected: crate::python::NativePython,
    pub(crate) requirements: PythonRequirementManifest,
}

impl PythonRequirementManifest {
    pub(crate) fn normalized(mut self) -> Self {
        let mut packages = self.packages.into_iter().collect::<BTreeSet<_>>();
        self.packages = DEFAULT_PYTHON_PACKAGES
            .iter()
            .filter(|package| packages.remove(**package))
            .map(|package| (*package).to_string())
            .collect();
        self.packages.extend(packages);
        self.python_version = self
            .python_version
            .into_iter()
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect();
        self
    }
}

pub(crate) fn default_python_requirement_manifest() -> PythonRequirementManifest {
    PythonRequirementManifest {
        packages: DEFAULT_PYTHON_PACKAGES
            .iter()
            .map(|package| (*package).to_string())
            .collect(),
        ..Default::default()
    }
}

pub(crate) fn default_native_python_requirement_manifest() -> PythonRequirementManifest {
    PythonRequirementManifest {
        packages: DEFAULT_NATIVE_PYTHON_PACKAGES
            .iter()
            .map(|package| (*package).to_string())
            .collect(),
        ..Default::default()
    }
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PythonImportResolution {
    pub(crate) module: String,
    pub(crate) distribution: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PythonResolveRequest {
    pub(crate) requirements: PythonRequirementManifest,
    pub(crate) retained_requirements: PythonRequirementManifest,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub(crate) explicit_declaration: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub(crate) initialized: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) import_resolution: Option<PythonImportResolution>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PythonVersionResolveRequest {
    pub(crate) constraints: Vec<String>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub(crate) explicit_declaration: bool,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum ConsoleChannel {
    Output,
    Result,
    Diagnostic,
    Traceback,
}

/// A language failure, distinct from diagnostic output and worker failure.
#[derive(Clone, Debug, serde::Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ExecutionError {
    pub(crate) ename: String,
    pub(crate) evalue: String,
    pub(crate) traceback: Vec<String>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub(crate) truncated: bool,
}

impl ExecutionError {
    const KERNEL_BYTES: usize = 1024 * 1024;

    /// Bound the structured diagnostic before it crosses the worker sideband.
    /// R and DBI print ordinary errors but can emit just a newline on
    /// interrupt. A truncated traceback can also lose its final line.
    pub(crate) fn for_kernel(self) -> Self {
        let error = self.bounded(Self::KERNEL_BYTES);
        if error.truncated
            || (error.traceback.is_empty()
                && matches!(error.ename.as_str(), "Interrupt" | "KeyboardInterrupt"))
        {
            error.with_kernel_summary()
        } else {
            error
        }
    }

    /// Controller failures have no corresponding interpreter output.
    pub(crate) fn kernel_failure(name: &str, message: impl Into<String>) -> Self {
        Self::new(name, message).with_kernel_summary()
    }

    fn with_kernel_summary(self) -> Self {
        // Interactive clients may display only the traceback. Leave room
        // for a second copy of the name and value within the same budget.
        let mut error = self.bounded(Self::KERNEL_BYTES / 2);
        if error.truncated {
            error.evalue.push_str("\n[structured error truncated]");
        }
        error.traceback.push(if error.evalue.is_empty() {
            error.ename.clone()
        } else {
            format!("{}: {}", error.ename, error.evalue)
        });
        error
    }

    pub(crate) fn bounded(mut self, bytes: usize) -> Self {
        fn trim(text: &mut String, remaining: &mut usize, truncated: &mut bool) {
            let length = text.floor_char_boundary(*remaining);
            if length < text.len() {
                *text = text[..length].to_owned();
                *truncated = true;
            }
            *remaining -= length;
        }
        let mut remaining =
            bytes - 2 * std::mem::size_of::<String>() - std::mem::size_of::<Vec<String>>();
        trim(&mut self.ename, &mut remaining, &mut self.truncated);
        trim(&mut self.evalue, &mut remaining, &mut self.truncated);
        let mut retained = 0;
        for frame in &mut self.traceback {
            if remaining < std::mem::size_of::<String>() {
                break;
            }
            remaining -= std::mem::size_of::<String>();
            trim(frame, &mut remaining, &mut self.truncated);
            retained += 1;
        }
        self.truncated |= retained < self.traceback.len();
        self.traceback.truncate(retained);
        self.traceback.shrink_to_fit();
        self
    }

    pub(crate) fn stdin_disabled() -> Self {
        Self::new(
            "StdinNotImplementedError",
            "stdin is disabled for this execute request",
        )
    }

    pub(crate) fn new(name: &str, message: impl Into<String>) -> Self {
        Self {
            ename: name.into(),
            evalue: message.into(),
            traceback: Vec::new(),
            truncated: false,
        }
    }
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum WorkerMessage {
    Tools {
        event: ToolEvent,
    },
    Priority {
        request_id: u64,
        event: PriorityEvent,
    },
    #[serde(deserialize_with = "deserialize_payload_free")]
    CellStarted,
    #[serde(deserialize_with = "deserialize_payload_free")]
    Ready,
    RuntimeInitialized {
        interrupted: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        error: Option<ExecutionError>,
    },
    RInitialization {
        complete: bool,
    },
    ConsoleOutput {
        data: String,
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        result: bool,
    },
    ConsoleDiagnostic {
        data: String,
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        traceback: bool,
    },
    Image {
        data: String,
        mime_type: String,
    },
    InputRequested {
        prompt: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        prompt_id: Option<u64>,
    },
    #[serde(deserialize_with = "deserialize_payload_free")]
    InputReceived,
    #[serde(deserialize_with = "deserialize_payload_free")]
    InputCancelled,
    RPrepared {
        library: String,
    },
    RPreparationFailed {
        message: String,
    },
    ResolveR {
        packages: Vec<String>,
    },
    RActivated {
        library: String,
    },
    RActivationFailed {
        library: String,
        message: String,
    },
    ResolvePython {
        request: PythonResolveRequest,
    },
    ResolvePythonVersion {
        request: PythonVersionResolveRequest,
    },
    PythonActivated {
        requirements: PythonRequirementManifest,
    },
    PythonActivationFailed {
        requirements: PythonRequirementManifest,
    },
    #[serde(deserialize_with = "deserialize_payload_free")]
    PythonPrepared,
    PythonPreparationFailed {
        message: String,
    },
    PythonPreparationRejected {
        message: String,
    },
    #[serde(deserialize_with = "deserialize_payload_free")]
    Completed,
    ExecutionError {
        error: ExecutionError,
    },
}

#[cfg(test)]
mod tests {
    use super::{
        PythonImportResolution, PythonResolveRequest, RResolutionFailureKind, ServerMessage,
        WorkerMessage, default_python_requirement_manifest,
    };

    fn assert_encoding(message: &impl serde::Serialize, expected: &str) {
        assert_eq!(serde_json::to_string(message).unwrap(), expected);
    }

    fn accepted_unknown_fields<T: serde::de::DeserializeOwned>(
        messages: &[&'static str],
    ) -> Vec<&'static str> {
        messages
            .iter()
            .copied()
            .filter(|message| serde_json::from_str::<T>(message).is_ok())
            .collect()
    }

    #[test]
    fn payload_free_server_messages_reject_unknown_fields() {
        let accepted =
            accepted_unknown_fields::<ServerMessage>(&[r#"{"kind":"shutdown","obsolete":true}"#]);
        assert!(accepted.is_empty(), "accepted unknown fields: {accepted:?}");
    }

    #[test]
    fn payload_free_server_messages_retain_their_encoding() {
        assert_encoding(&ServerMessage::Shutdown, r#"{"kind":"shutdown"}"#);
    }

    #[test]
    fn runtime_r_server_messages_retain_their_encoding() {
        assert_encoding(
            &ServerMessage::RResolved {
                library: "/managed/r".to_string(),
            },
            r#"{"kind":"r_resolved","library":"/managed/r"}"#,
        );
        for (failure, encoded) in [
            (RResolutionFailureKind::Host, "host"),
            (RResolutionFailureKind::Interrupted, "interrupted"),
            (RResolutionFailureKind::Operation, "operation"),
        ] {
            assert_encoding(
                &ServerMessage::RResolutionFailed {
                    failure,
                    message: "resolution failed".to_string(),
                },
                &format!(
                    r#"{{"kind":"r_resolution_failed","failure":"{encoded}","message":"resolution failed"}}"#
                ),
            );
        }
    }

    #[test]
    fn payload_free_worker_messages_reject_unknown_fields() {
        let accepted = accepted_unknown_fields::<WorkerMessage>(&[
            r#"{"kind":"ready","obsolete":true}"#,
            r#"{"kind":"input_received","obsolete":true}"#,
            r#"{"kind":"input_cancelled","obsolete":true}"#,
            r#"{"kind":"python_prepared","obsolete":true}"#,
            r#"{"kind":"completed","obsolete":true}"#,
            r#"{"kind":"python_prepared","python_checkpoint":{"packages":[]}}"#,
            r#"{"kind":"completed","python_checkpoint":{"packages":[]}}"#,
        ]);
        assert!(accepted.is_empty(), "accepted unknown fields: {accepted:?}");
    }

    #[test]
    fn payload_free_worker_messages_retain_their_encoding() {
        for (message, expected) in [
            (WorkerMessage::Ready, r#"{"kind":"ready"}"#),
            (WorkerMessage::InputReceived, r#"{"kind":"input_received"}"#),
            (
                WorkerMessage::InputCancelled,
                r#"{"kind":"input_cancelled"}"#,
            ),
            (
                WorkerMessage::PythonPrepared,
                r#"{"kind":"python_prepared"}"#,
            ),
            (WorkerMessage::Completed, r#"{"kind":"completed"}"#),
        ] {
            assert_encoding(&message, expected);
        }
    }

    #[test]
    fn runtime_r_worker_messages_retain_their_encoding() {
        for (message, expected) in [
            (
                WorkerMessage::ResolveR {
                    packages: vec!["cli".to_string(), "glue".to_string()],
                },
                r#"{"kind":"resolve_r","packages":["cli","glue"]}"#,
            ),
            (
                WorkerMessage::RActivated {
                    library: "/managed/r".to_string(),
                },
                r#"{"kind":"r_activated","library":"/managed/r"}"#,
            ),
            (
                WorkerMessage::RActivationFailed {
                    library: "/managed/r".to_string(),
                    message: "activation failed".to_string(),
                },
                r#"{"kind":"r_activation_failed","library":"/managed/r","message":"activation failed"}"#,
            ),
        ] {
            assert_encoding(&message, expected);
        }
    }

    #[test]
    fn python_import_resolution_metadata_rejects_unknown_fields_and_retains_its_encoding() {
        assert!(
            serde_json::from_str::<PythonResolveRequest>(
                r#"{"requirements":{"packages":["numpy","pandas","py-yaml12"]},"retained_requirements":{"packages":["numpy","pandas","py-yaml12"]},"import_resolution":{"module":"yaml12","distribution":"py-yaml12","obsolete":true}}"#,
            )
            .is_err()
        );
        let mut requirements = default_python_requirement_manifest();
        requirements.packages.push("py-yaml12".to_string());
        assert_encoding(
            &PythonResolveRequest {
                requirements: requirements.clone(),
                retained_requirements: requirements,
                explicit_declaration: false,
                initialized: false,
                import_resolution: Some(PythonImportResolution {
                    module: "yaml12".to_string(),
                    distribution: "py-yaml12".to_string(),
                }),
            },
            r#"{"requirements":{"packages":["numpy","pandas","matplotlib","plotnine","py-yaml12"]},"retained_requirements":{"packages":["numpy","pandas","matplotlib","plotnine","py-yaml12"]},"import_resolution":{"module":"yaml12","distribution":"py-yaml12"}}"#,
        );
    }
}
