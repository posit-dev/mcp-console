//! Exercise a real stdio server using the same launch settings as `serve`.

use std::ffi::OsString;
use std::path::PathBuf;
use std::process::Stdio;
use std::time::Duration;

use rmcp::{
    RoleClient,
    model::{CallToolRequestParams, ClientConfig, Implementation, ProtocolVersion},
    service::{ClientInitializeError, ClientLifecycleMode, ClientServiceExt, Peer},
};
use tokio::process::Command;

use crate::cli::ConfigOverrides;

const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(15);
// Private opt-in metadata; older servers can ignore the request and retain the
// ordinary warmup checks without implementing another command or tool.
pub(crate) const RUNTIME_META: &str = "io.github.posit-dev.mcp-console/warmup-runtime";
// Private launch hint: old selected releases can ignore it and retain ordinary
// preparation. Capture it before configuration can affect child environments.
pub(crate) const PREPARATION_ENVIRONMENT: &str = "MCP_CONSOLE_TRUSTED_WARMUP";

pub(crate) fn trusted_preparation() -> bool {
    std::env::var_os(PREPARATION_ENVIRONMENT).as_deref() == Some("1".as_ref())
}

pub(crate) fn run(
    overrides: &ConfigOverrides,
    worker: Option<PathBuf>,
    relay: Option<PathBuf>,
    no_sandbox: bool,
    writable_roots: Vec<PathBuf>,
    timeout: u32,
) -> Result<bool, Box<dyn std::error::Error>> {
    let mut command = Command::new(std::env::current_exe()?);
    command.arg("serve");
    for (flag, path) in [("--worker", worker), ("--relay", relay)] {
        if let Some(path) = path {
            command.arg(flag).arg(path);
        }
    }
    for (flag, enabled) in [
        ("--no-config", overrides.no_config),
        ("--no-global-config", overrides.no_global_config),
        ("--no-project-config", overrides.no_project_config),
        ("--no-sandbox", no_sandbox),
    ] {
        if enabled {
            command.arg(flag);
        }
    }
    for path in &overrides.config_file {
        command.arg("--config-file").arg(path);
    }
    for path in &overrides.optional_config_file {
        command.arg("--optional-config-file").arg(path);
    }
    for value in &overrides.default_values {
        command.arg("--default-config").arg(value);
    }
    for value in &overrides.values {
        command.arg("-c").arg(value);
    }
    for root in writable_roots {
        command.arg("--writable-root").arg(root);
    }
    check(command, Duration::from_secs(timeout.into()))
}

/// Client setup supplies its exact saved server launch; older releases only
/// need to implement `serve` and the public MCP interface, not `warmup`.
pub(crate) fn run_server(arguments: &[OsString]) -> Result<bool, Box<dyn std::error::Error>> {
    let (program, arguments) = arguments.split_first().expect("required server command");
    let mut command = Command::new(program);
    command.args(arguments);
    check(command, Duration::from_secs(600))
}

fn check(mut command: Command, timeout: Duration) -> Result<bool, Box<dyn std::error::Error>> {
    command
        .env(PREPARATION_ENVIRONMENT, "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        // Preserve preparation, configuration, and shutdown diagnostics live.
        .stderr(Stdio::inherit())
        .kill_on_drop(true);

    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    runtime.block_on(async {
        println!("MCP Console warmup");
        let mut child = command.spawn()?;
        let stdout = child.stdout.take().expect("piped server stdout");
        let stdin = child.stdin.take().expect("piped server stdin");
        let mut failures = 0;
        let mut checked_runtimes = false;
        let client = ClientConfig::new(
            Default::default(),
            Implementation::new("mcp-console-warmup", env!("MCP_CONSOLE_VERSION")),
        );
        let lifecycle = ClientLifecycleMode::Auto {
            preferred_versions: vec![ProtocolVersion::LATEST],
            legacy_version: Some(ProtocolVersion::LATEST_WITH_INITIALIZE),
        };
        match tokio::time::timeout(
            timeout,
            client.serve_with_lifecycle((stdout, stdin), lifecycle),
        )
        .await
        {
            Ok(Ok(mut client)) => {
                match tokio::time::timeout(timeout, client.list_all_tools()).await {
                    Ok(Ok(tools)) => {
                        failures += report("Server", Ok(()));
                        if let Some(tool) = tools.iter().find(|tool| tool.name == "send") {
                            failures += check_languages(&client, tool, timeout).await;
                            checked_runtimes = true;
                        } else {
                            // Discovery works with future tool surfaces. Runtime probes
                            // require send's execution and polling contract.
                            println!("Runtime warmup: SKIP (send tool is not available)");
                        }
                    }
                    Ok(Err(error)) => failures += report("Server", Err(error.to_string())),
                    Err(_) => {
                        failures += report("Server", Err("tool discovery timed out".into()));
                    }
                }
                // Closing MCP input lets the server retire its existing owners.
                // Keep the child handle to verify its actual exit status below.
                match client.close_with_timeout(SHUTDOWN_TIMEOUT).await {
                    Ok(Some(_)) => {}
                    Ok(None) => {
                        failures +=
                            report("MCP shutdown", Err("connection close timed out".into()));
                    }
                    Err(error) => failures += report("MCP shutdown", Err(error.to_string())),
                }
            }
            Ok(Err(error)) => {
                // An early server exit can close either side of initialization
                // first. Report the same connection failure for EOF and EPIPE;
                // stderr and the shutdown result retain the server's cause.
                let closed = match &error {
                    ClientInitializeError::ConnectionClosed(_) => true,
                    ClientInitializeError::TransportError { error, .. } => error
                        .error
                        .downcast_ref::<std::io::Error>()
                        .is_some_and(|error| {
                            matches!(
                                error.kind(),
                                std::io::ErrorKind::BrokenPipe
                                    | std::io::ErrorKind::ConnectionReset
                                    | std::io::ErrorKind::NotConnected
                                    | std::io::ErrorKind::UnexpectedEof
                            )
                        }),
                    _ => false,
                };
                failures += report(
                    "Server",
                    Err(if closed {
                        "server connection closed before initialization completed".into()
                    } else {
                        error.to_string()
                    }),
                );
            }
            Err(_) => failures += report("Server", Err("initialization timed out".into())),
        }
        let shutdown = match tokio::time::timeout(SHUTDOWN_TIMEOUT, child.wait()).await {
            Ok(Ok(status)) if status.success() => Ok(()),
            Ok(Ok(status)) => Err(match status.code() {
                Some(code) => format!("server exited with status {code}"),
                None => format!("server exited with {status}"),
            }),
            Ok(Err(error)) => Err(error.to_string()),
            Err(_) => {
                child.kill().await?;
                Err("server shutdown timed out; server was terminated".into())
            }
        };
        failures += report("Shutdown", shutdown);
        if failures == 0 {
            if checked_runtimes {
                println!("All checks passed. Runtime caches are warm.");
            } else {
                println!("All available checks passed.");
            }
        } else {
            let suffix = if failures == 1 { "" } else { "s" };
            println!("Warmup found {failures} failed check{suffix}.");
        }
        Ok(failures == 0)
    })
}

async fn check_languages(
    client: &Peer<RoleClient>,
    tool: &rmcp::model::Tool,
    timeout: Duration,
) -> usize {
    let properties = tool.input_schema["properties"]
        .as_object()
        .expect("send parameters are an object");
    let mut failures = 0;
    for (field, label, source, expected) in [
        (
            "r",
            "R",
            "stopifnot(1 + 1 == 2)\ncat('mcp-console warmup: R OK\\n')",
            "mcp-console warmup: R OK",
        ),
        (
            "python",
            "Python",
            "assert sum((1, 1)) == 2\nprint('mcp-console warmup: Python OK')",
            "mcp-console warmup: Python OK",
        ),
        (
            "sql",
            "SQL",
            "SELECT CASE WHEN 1 + 1 = 2 THEN 'mcp-console warmup: SQL OK' ELSE 'arithmetic failed' END AS result",
            "mcp-console warmup: SQL OK",
        ),
    ] {
        if !properties.contains_key(field) {
            println!("{label}: SKIP (disabled)");
            continue;
        }
        println!("Checking {label}...");
        let deadline = tokio::time::Instant::now() + timeout;
        match tokio::time::timeout_at(deadline, evaluate(client, tool, Some((field, source)))).await
        {
            Ok(Ok((output, is_error, _))) => {
                let succeeded = !is_error
                    && if field == "sql" {
                        output.contains(expected)
                    } else {
                        output.lines().any(|line| line == expected)
                    };
                if succeeded {
                    failures += report(label, Ok(()));
                    if field != "sql" {
                        // Bootstrap diagnostics can accompany a successful cell,
                        // including a failed optional SQL startup. Retain them.
                        let diagnostics = output
                            .lines()
                            .filter(|line| *line != expected)
                            .collect::<Vec<_>>()
                            .join("\n");
                        if !diagnostics.trim().is_empty() {
                            println!("{diagnostics}");
                        }
                    }
                } else {
                    if field == "r" {
                        // A successful empty send confirms discovery and startup
                        // settled. Absence alone can skip R; unknown capabilities,
                        // preparation errors, and runtime failures remain failures.
                        match tokio::time::timeout_at(deadline, evaluate(client, tool, None)).await
                        {
                            Ok(Ok((_, false, Some(false)))) => {
                                println!("R: SKIP (not installed)");
                                continue;
                            }
                            Ok(Err(error)) => {
                                failures += report(label, Err(format!("{output}\n{error}")));
                                break;
                            }
                            Ok(Ok((diagnostics, true, _))) => {
                                failures += report(label, Err(diagnostics));
                                continue;
                            }
                            Err(_) => {
                                failures += report(
                                    label,
                                    Err(format!(
                                        "{output}\nruntime availability check timed out; stopping the server"
                                    )),
                                );
                                break;
                            }
                            _ => {}
                        }
                    }
                    failures += report(label, Err(output));
                }
            }
            Ok(Err(error)) => {
                failures += report(label, Err(error));
                break;
            }
            Err(_) => {
                failures += report(label, Err("check timed out; stopping the server".into()));
                break;
            }
        }
    }
    failures
}

async fn evaluate(
    client: &Peer<RoleClient>,
    tool: &rmcp::model::Tool,
    cell: Option<(&str, &str)>,
) -> Result<(String, bool, Option<bool>), String> {
    let mut arguments = serde_json::Map::from_iter(
        cell.into_iter()
            .map(|(field, source)| (field.into(), source.into())),
    );
    let mut output = String::new();
    let mut is_error = false;
    loop {
        // Warmup observes the default session. Older or configured interfaces
        // can omit session selection from their advertised parameters.
        if tool.input_schema["properties"].get("session").is_some() {
            arguments.insert("session".into(), "default".into());
        }
        let mut request = CallToolRequestParams::new("send").with_arguments(arguments);
        if cell.is_none() {
            let mut metadata = rmcp::model::RequestMetaObject::new();
            metadata.insert(RUNTIME_META.into(), true.into());
            request.meta = Some(metadata);
        }
        let result = client
            .call_tool(request)
            .await
            .map_err(|error| format!("{output}{error}"))?;
        let text = result
            .content
            .iter()
            .filter_map(|content| content.as_text())
            // Discovery is useful to an agent, but is not runtime diagnostics.
            .filter(|content| {
                !content.meta.as_ref().is_some_and(|meta| {
                    meta.get(crate::transcript::BUNDLE_META) == Some(&serde_json::Value::Bool(true))
                })
            })
            .map(|content| content.text.as_str())
            .collect::<String>();
        output.push_str(&text);
        is_error |= result.is_error.unwrap_or(false);
        if text.ends_with("[waiting for stdin]") {
            return Err(format!("{output}\ncheck requested interactive input"));
        }
        if !text.ends_with("[running; poll with an empty send]")
            && !text.ends_with("[worker starting]")
        {
            let r_available = result
                .meta
                .as_ref()
                .and_then(|meta| meta.get(RUNTIME_META))
                .and_then(|runtime| runtime.get("r"))
                .and_then(serde_json::Value::as_bool);
            return Ok((output, is_error, r_available));
        }
        // Status notices are complete lines without a trailing newline. Keep
        // the next reply separate without altering partial runtime output.
        output.push('\n');
        // An observation timeout does not cancel or authorize replaying the cell.
        arguments = serde_json::Map::new();
    }
}

fn report(label: &str, result: Result<(), String>) -> usize {
    match result {
        Ok(()) => {
            println!("{label}: OK");
            0
        }
        Err(error) => {
            println!("{label}: FAIL\n{}", error.trim_end());
            1
        }
    }
}
