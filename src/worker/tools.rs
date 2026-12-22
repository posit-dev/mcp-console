//! The ingress thread owns catalog changes and replies. Python callers never
//! read the sideband, including while the foreground thread waits for a tool.

use std::collections::BTreeMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{LazyLock, Mutex, MutexGuard, mpsc};

use crate::worker_protocol::{
    ConsoleChannel, MAX_TOOL_FRAME, ToolCall, ToolCommand, ToolDefinition, ToolError, ToolEvent,
    ToolResult, WorkerMessage,
};

// A call publishes its sideband message in the same critical section
// that checks the registration and cell. Neither withdrawal nor cell
// completion can publish its receipt ahead of an admitted call.
#[derive(Default)]
struct Tools {
    definitions: BTreeMap<String, ToolDefinition>,
    python_ready: bool,
    active: bool,
    pending: BTreeMap<u64, mpsc::Sender<ToolResult>>,
}

fn state() -> MutexGuard<'static, Tools> {
    static TOOLS: LazyLock<Mutex<Tools>> = LazyLock::new(Default::default);
    TOOLS.lock().expect("worker tools")
}

static LAST_CALL: AtomicU64 = AtomicU64::new(0);

#[cfg(unix)]
static WAKEUP: std::sync::OnceLock<std::io::PipeWriter> = std::sync::OnceLock::new();
static CANCEL_THROUGH: AtomicU64 = AtomicU64::new(0);

// Runs inside the SIGINT handler. A delayed wakeup must never cancel calls
// submitted after Python caught the interrupt or started another cell.
#[cfg(unix)]
pub(super) fn interrupt() {
    use std::os::fd::AsRawFd;
    if let Some(writer) = WAKEUP.get()
        && crate::sideband::available_in_process()
    {
        CANCEL_THROUGH.fetch_max(LAST_CALL.load(Ordering::SeqCst), Ordering::SeqCst);
        // SAFETY: the worker keeps the nonblocking descriptor for its lifetime.
        unsafe { libc::write(writer.as_raw_fd(), b"1".as_ptr().cast(), 1) };
    }
}

// The foreground may be in Python, in a tool, or joining a pool of callers.
// Leave its independent managed-input wakeup available for stdin.
#[cfg(unix)]
fn watch_interrupts() -> std::io::Result<()> {
    use std::io::{self, Read};
    use std::os::fd::AsRawFd;
    if WAKEUP.get().is_some() {
        return Ok(());
    }
    let (mut reader, writer) = io::pipe()?;
    crate::sideband::set_nonblocking(writer.as_raw_fd())?;
    std::thread::Builder::new()
        .name("tool-interrupt".into())
        .spawn(move || {
            while reader.read_exact(&mut [0]).is_ok() {
                let mut tools = state();
                let _ = tools.cancel(CANCEL_THROUGH.load(Ordering::SeqCst), "Cell interrupted");
            }
        })?;
    WAKEUP
        .set(writer)
        .expect("only ingress installs the tool wakeup");
    Ok(())
}

fn send(event: ToolEvent) -> Result<(), String> {
    super::core::send_worker_message(&WorkerMessage::Tools { event })
}

pub(crate) fn runtime_ready() -> Result<(), String> {
    // Either phase can finish first. Configured startup source can bind names
    // in __main__ after interpreter setup has finished.
    if super::core::bootstrapping() || !crate::python::runtime_configured()? {
        return Ok(());
    }
    let mut tools = state();
    tools.python_ready = true;
    if !tools.definitions.is_empty() {
        drop(tools);
        install_preloaded()?;
    }
    Ok(())
}

// The integrator already received its registration receipt. Report the
// conflict during startup and keep the catalog for a later update_tool.
fn install_preloaded() -> Result<(), String> {
    if !crate::python::install_tool_namespace()? {
        super::core::emit_output(
            ConsoleChannel::Diagnostic,
            b"Warning: Python already defines tools. Clear the name and retry with update_tool.\n",
        );
    }
    Ok(())
}

fn set(
    request_id: Option<u64>,
    name: String,
    definition: Option<ToolDefinition>,
) -> Result<(), ToolError> {
    let mut tools = state();
    if let Some(definition) = definition {
        #[cfg(unix)]
        watch_interrupts()
            .map_err(|error| ToolError::new("execution_failed", error.to_string()))?;
        if tools.python_ready && (request_id.is_some() || tools.definitions.is_empty()) {
            // Never hold a catalog guard while acquiring the GIL. Introspection
            // and calls can enter the catalog from any Python thread.
            drop(tools);
            let failure = |message| ToolError::new("execution_failed", message);
            if request_id.is_none() {
                install_preloaded().map_err(failure)?;
            } else if !crate::python::install_tool_namespace().map_err(failure)? {
                return Err(ToolError::new(
                    "name_conflict",
                    "Python already defines tools",
                ));
            }
            tools = state();
        }
        tools.definitions.insert(name, definition);
    } else {
        tools.definitions.remove(&name);
    }
    Ok(())
}

pub(crate) fn lookup(name: Option<&str>) -> Option<String> {
    let tools = state();
    match name {
        Some(name) => tools.definitions.get(name).map(serde_json::to_string),
        None => Some(serde_json::to_string(
            &tools.definitions.keys().collect::<Vec<_>>(),
        )),
    }
    .map(|value| value.expect("tool definition serialization"))
}

pub(super) fn receive(command: ToolCommand) -> Result<(), String> {
    match command {
        ToolCommand::CancelPending => {
            let mut tools = state();
            let through = LAST_CALL.load(Ordering::SeqCst);
            CANCEL_THROUGH.fetch_max(through, Ordering::SeqCst);
            tools.cancel(through, "Cell interrupted")?;
        }
        ToolCommand::Set {
            request_id,
            name,
            definition,
        } => {
            let error = set(request_id, name, definition).err();
            if let Some(request_id) = request_id {
                send(ToolEvent::Changed { request_id, error })?;
            } else if let Some(error) = error {
                return Err(error.message);
            }
        }
        ToolCommand::Result { call_id, result } => {
            if let Some(sender) = state().pending.remove(&call_id) {
                let _ = sender.send(result);
            }
        }
    }
    Ok(())
}

pub(super) fn begin_cell() {
    state().active = true;
}

pub(super) fn finish_cell() -> Result<(), String> {
    let mut tools = state();
    tools.active = false;
    tools.cancel(u64::MAX, "Cell finished")
}

impl Tools {
    fn cancel(&mut self, through: u64, reason: &str) -> Result<(), String> {
        for (call_id, sender) in self.pending.extract_if(..=through, |_, _| true) {
            send(ToolEvent::Cancel { call_id })?;
            let _ = sender.send(ToolResult::Error(ToolError::new("cancelled", reason)));
        }
        Ok(())
    }
}

pub(super) fn shutdown() {
    *state() = Tools::default();
}

pub(crate) fn call(request_json: String, foreground: bool) -> ToolResult {
    let call_id = LAST_CALL.fetch_add(1, Ordering::SeqCst) + 1;
    let error = |code: &str, message: &str| ToolResult::Error(ToolError::new(code, message));
    // SIGINT may have arrived on entry to the native callback, before the
    // watcher could see this ID. Only the foreground can inspect R's flag.
    if foreground && super::interrupt::pending() {
        return error("cancelled", "Cell interrupted");
    }
    if request_json.len() >= MAX_TOOL_FRAME {
        return ToolResult::Error(ToolError::too_large());
    }
    let call = match ToolCall::parse(&request_json) {
        Ok(call) => call,
        Err(reason) => return error("invalid_arguments", &reason),
    };
    let mut tools = state();
    // The interrupt watcher may have run while we decoded the arguments.
    if call_id <= CANCEL_THROUGH.load(Ordering::SeqCst) {
        return error("cancelled", "Cell interrupted");
    }
    if !tools.active || super::priority::active() {
        return error("no_evaluation", "Tool calls require an ordinary cell");
    }
    if tools
        .definitions
        .get(&call.name)
        .is_none_or(|tool| tool.registration != call.registration)
    {
        return error("unknown_tool", "Tool is no longer available");
    }
    let (sender, reply) = mpsc::channel();
    tools.pending.insert(call_id, sender);
    if let Err(reason) = send(ToolEvent::Call {
        call_id,
        request_json,
    }) {
        tools.pending.remove(&call_id);
        return error("disconnected", &reason);
    }
    drop(tools);
    reply
        .recv()
        .unwrap_or_else(|_| error("disconnected", "Worker is shutting down"))
}
