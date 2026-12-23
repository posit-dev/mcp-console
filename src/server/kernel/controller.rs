//! Private JSONL transport for a single native Console session.
use std::io::BufRead;
use std::time::Instant;

use rmcp::model::{CallToolResponse, ContentBlock, RequestId};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tokio::io::AsyncWriteExt;
use tokio::sync::{OwnedSemaphorePermit, mpsc};
use tokio::task::{JoinHandle, JoinSet};

use crate::cell::{Cell, Language, Languages};
use crate::server::startup::{Runtime, Startup};
use crate::worker_client::{IntegratorError, KernelEvent, KernelOutput};
use crate::worker_protocol::{ExecutionError, KernelRequest};

#[derive(Deserialize, Serialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Command {
    Execute {
        id: String,
        code: String,
        allow_stdin: bool,
        silent: bool,
    },
    Input {
        id: String,
        execution_id: String,
        data: String,
    },
    Interrupt {
        // A Unix signal has no Jupyter control request to acknowledge.
        id: Option<String>,
    },
    Shutdown {
        id: String,
    },
}

struct Execution {
    id: String,
    input: bool,
    error: Option<ExecutionError>,
    evaluation_id: u64,
    task: JoinHandle<Result<(), String>>,
}

#[derive(Serialize)]
#[serde(untagged)]
enum Frame {
    Message(Value),
    Output {
        id: String,
        #[serde(flatten)]
        data: KernelOutput,
        #[serde(skip)]
        _permit: OwnedSemaphorePermit,
    },
}

type Output = mpsc::UnboundedSender<Frame>;

pub(super) async fn run(
    language: Language,
    startup: Startup,
    mut events: mpsc::UnboundedReceiver<KernelEvent>,
) -> Result<(), String> {
    let (incoming, mut commands) = mpsc::unbounded_channel();
    let recording = startup.runtime().transcript.clone();
    std::thread::Builder::new()
        .name("kernel-input".into())
        .spawn(move || {
            let mut input = std::io::stdin().lock();
            loop {
                let mut line = String::new();
                let command = match input.read_line(&mut line) {
                    Ok(0) => break,
                    Ok(_) if line.ends_with('\n') => {
                        serde_json::from_str::<Command>(&line).map_err(|error| error.to_string())
                    }
                    Ok(_) => Err("controller input closed midway through a frame".into()),
                    Err(error) => Err(error.to_string()),
                };
                let failed = command.is_err();
                let shutting_down = matches!(command, Ok(Command::Shutdown { .. }));
                if let Ok(command) = &command {
                    recording.protocol(
                        "adapter_to_controller",
                        serde_json::to_value(command).expect("controller command serialization"),
                    );
                }
                if incoming.send(command).is_err() || failed || shutting_down {
                    break;
                }
            }
        })
        .map_err(|error| error.to_string())?;
    let (output, mut outgoing) = mpsc::unbounded_channel::<Frame>();
    let mut writer = tokio::spawn(async move {
        let mut stdout = tokio::io::stdout();
        while let Some(frame) = outgoing.recv().await {
            let mut bytes = serde_json::to_vec(&frame).expect("controller event serialization");
            bytes.push(b'\n');
            stdout.write_all(&bytes).await?;
            stdout.flush().await?;
        }
        Ok::<(), std::io::Error>(())
    });
    emit(
        &output,
        json!({"event":"ready", "language":Languages::field(language), "implementation_version":env!("MCP_CONSOLE_VERSION")}),
    );
    let runtime = startup.runtime();
    let mut active: Option<Execution> = None;
    let mut previous = None;
    let mut controls = JoinSet::new();
    let mut writer_finished = false;
    let stopped: Result<Option<String>, String> = loop {
        tokio::select! {
            result = &mut writer => {
                writer_finished = true;
                break Err(match result {
                    Ok(Err(error)) => error.to_string(),
                    Err(error) => error.to_string(),
                    Ok(Ok(())) => "controller output closed".into(),
                });
            }
            command = commands.recv() => match command {
                None => break Ok(None),
                Some(Err(error)) => break Err(error),
                Some(Ok(Command::Shutdown { id })) => break Ok(Some(id)),
                Some(Ok(Command::Execute { id, code, allow_stdin, silent })) => {
                    if active.is_some() { break Err("only one controller execution may be active".into()); }
                    // Capture the admission before reading another command. Startup is
                    // lazy so all of its prompts and output belong to this request.
                    match start(&startup, language, id.clone(), code, KernelRequest { allow_stdin, silent }) {
                        Ok(execution) => active = Some(execution),
                        Err(message) => complete(&output, &id, Some(ExecutionError::new("ConsoleError", message).for_kernel())),
                    }
                }
                Some(Ok(Command::Input { id, execution_id, data })) => {
                    let result = match active.as_mut().filter(|execution| execution.id == execution_id && execution.input) {
                        Some(execution) => {
                            execution.input = false;
                            runtime.worker.integrator_stdin(execution.evaluation_id, data).map_err(control_error)
                        }
                        None => Err("input has no outstanding request in this execution".into()),
                    };
                    reply(&output, id, result);
                }
                Some(Ok(Command::Interrupt { id })) => {
                    if let Some(execution) = &active {
                        interrupt(&runtime, execution.evaluation_id, &mut controls, id.map(|id| (output.clone(), id)));
                    } else if let Some(id) = id {
                        reply(&output, id, Ok(()));
                    }
                }
            },
            event = events.recv() => if let Some(event) = event {
                handle_event(event, &mut active, previous.as_deref(), &runtime, &output, &mut controls);
            },
            result = completed(&mut active) => {
                // Native events are published before the completion receipt. Preserve their order.
                while let Ok(event) = events.try_recv() {
                    handle_event(event, &mut active, previous.as_deref(), &runtime, &output, &mut controls);
                }
                let execution = active.take().expect("completed execution");
                previous = Some(execution.id.clone());
                finish(execution, result, &output);
            },
            Some(result) = controls.join_next(), if !controls.is_empty() => {
                if let Err(error) = result { break Err(error.to_string()); }
            }
        }
    };
    let cleanup = startup
        .shutdown(Instant::now() + crate::worker_client::WORKER_SHUTDOWN_GRACE)
        .await;
    if let Some(mut execution) = active.take() {
        let result = (&mut execution.task).await;
        while let Ok(event) = events.try_recv() {
            // Retirement may end input without publishing a cancellation event.
            match event {
                KernelEvent::ExecutionError(error) | KernelEvent::OutputLimit(error) => {
                    execution.error.get_or_insert(error);
                }
                KernelEvent::Output { data, permit } => {
                    publish(data, permit, &execution.id, &output)
                }
                KernelEvent::InputRequested { .. } | KernelEvent::InputEnded => {}
            }
        }
        finish(execution, result, &output);
    }
    while controls.join_next().await.is_some() {}
    let recording = runtime.clone();
    let finalized = tokio::task::spawn_blocking(move || {
        recording.worker.finish_recording();
        recording.transcript.finalize();
    })
    .await
    .map_err(|error| error.to_string());
    let cleanup = cleanup.and(finalized);
    if let Ok(Some(id)) = &stopped {
        reply(&output, id.clone(), cleanup.clone());
    }
    drop(output);
    let delivery = if writer_finished {
        Ok(())
    } else {
        tokio::time::timeout(crate::worker_client::WORKER_SHUTDOWN_GRACE, writer)
            .await
            .map_err(|_| "controller output did not close".to_string())
            .and_then(|result| result.map_err(|error| error.to_string()))
            .and_then(|result| result.map_err(|error| error.to_string()))
    };
    stopped?;
    cleanup?;
    delivery
}

async fn completed(
    active: &mut Option<Execution>,
) -> Result<Result<(), String>, tokio::task::JoinError> {
    match active {
        Some(execution) => (&mut execution.task).await,
        None => std::future::pending().await,
    }
}

fn emit(output: &Output, frame: Value) {
    let _ = output.send(Frame::Message(frame));
}

fn reply(output: &Output, id: String, result: Result<(), String>) {
    emit(
        output,
        match result {
            Ok(()) => json!({"id":id,"event":"reply","ok":true}),
            Err(error) => json!({"id":id,"event":"reply","ok":false,"error":error}),
        },
    );
}

fn control_error(error: IntegratorError) -> String {
    match error {
        IntegratorError::Failed(message) => message,
        IntegratorError::StaleEvaluation => "execution is no longer active".into(),
        IntegratorError::Busy | IntegratorError::Timeout | IntegratorError::Cancelled => {
            unreachable!("only admission waits can be refused")
        }
    }
}

fn interrupt(
    runtime: &Runtime,
    evaluation_id: u64,
    controls: &mut JoinSet<()>,
    response: Option<(Output, String)>,
) {
    // Select under the session locks now. Only the acknowledgment may wait.
    let target = runtime.worker.select_integrator_interrupt(evaluation_id);
    controls.spawn_blocking(move || {
        let result = match target.and_then(|target| target.interrupt()) {
            Ok(()) | Err(IntegratorError::StaleEvaluation) => Ok(()),
            Err(error) => Err(control_error(error)),
        };
        if let Some((output, id)) = response {
            reply(&output, id, result);
        }
    });
}

fn finish(
    mut execution: Execution,
    result: Result<Result<(), String>, tokio::task::JoinError>,
    output: &Output,
) {
    if let Err(message) = result
        .map_err(|error| error.to_string())
        .and_then(|result| result)
        && execution.error.is_none()
    {
        execution.error = Some(ExecutionError::new("ConsoleError", message).for_kernel());
    }
    complete(output, &execution.id, execution.error);
}

fn complete(output: &Output, id: &str, error: Option<ExecutionError>) {
    let status = if error.is_some() { "error" } else { "ok" };
    if let Some(mut error) = error {
        // Jupyter clients may render just the traceback or just the value.
        if error.truncated {
            const NOTE: &str = "\n[structured error truncated]";
            error.evalue.push_str(NOTE);
            error.traceback.push(NOTE.into());
        }
        emit(
            output,
            json!({"id":id,"event":"error","ename":error.ename,"evalue":error.evalue,"traceback":error.traceback}),
        );
    }
    emit(output, json!({"id":id,"event":"complete","status":status}));
}

fn handle_event(
    event: KernelEvent,
    active: &mut Option<Execution>,
    previous: Option<&str>,
    runtime: &Runtime,
    output: &Output,
    controls: &mut JoinSet<()>,
) {
    match (event, active.as_mut()) {
        (KernelEvent::Output { data, permit }, execution) => {
            if let Some(id) = execution
                .map(|execution| execution.id.as_str())
                .or(previous)
            {
                publish(data, permit, id, output);
            }
        }
        (KernelEvent::OutputLimit(error), Some(execution)) => {
            execution.error.get_or_insert(error);
            interrupt(runtime, execution.evaluation_id, controls, None);
        }
        (KernelEvent::OutputLimit(error), None) => {
            // Background output has no pending execution reply.
            if let Some(id) = previous {
                emit(
                    output,
                    json!({"id":id,"event":"stream","name":"stderr","text":format!("{}\n", error.evalue)}),
                );
            }
        }
        (KernelEvent::InputRequested { prompt }, Some(execution)) => {
            execution.input = true;
            emit(
                output,
                json!({"id":execution.id,"event":"input","prompt":prompt}),
            );
        }
        (KernelEvent::InputEnded, Some(execution)) => {
            execution.input = false;
            emit(output, json!({"id":execution.id,"event":"input_ended"}));
        }
        (KernelEvent::ExecutionError(error), Some(execution)) => {
            execution.error.get_or_insert(error);
        }
        (
            KernelEvent::InputRequested { .. }
            | KernelEvent::InputEnded
            | KernelEvent::ExecutionError(_),
            None,
        ) => {}
    }
}

fn publish(data: KernelOutput, permit: OwnedSemaphorePermit, id: &str, output: &Output) {
    let _ = output.send(Frame::Output {
        id: id.to_owned(),
        data,
        _permit: permit,
    });
}

fn start(
    startup: &Startup,
    language: Language,
    id: String,
    code: String,
    request: KernelRequest,
) -> Result<Execution, String> {
    startup.start()?;
    let runtime = startup.runtime();
    let arguments = serde_json::Map::from_iter([(Languages::field(language).into(), json!(code))]);
    let call = runtime.transcript.begin_integrator(
        &RequestId::String(id.clone().into()),
        &arguments,
        true,
    );
    let (evaluation_id, receipt) = runtime
        .worker
        .start_kernel_cell(
            Cell {
                language,
                source: code,
            },
            request,
            runtime.transcript.clone(),
            call.id(),
        )
        .inspect_err(|message| {
            runtime.transcript.finish(
                call.clone(),
                &Err(rmcp::ErrorData::internal_error(message.clone(), None)),
            );
        })?;
    let task = tokio::spawn(async move {
        let (outcome, recorded) = match receipt.await {
            Ok(response) => {
                let completed = response.completed();
                let result =
                    super::super::evaluation_result(response, &call, &runtime.transcript).await;
                let outcome = if result.is_error == Some(true) {
                    Err(result
                        .content
                        .iter()
                        .filter_map(|block| match block {
                            ContentBlock::Text(text) => Some(text.text.as_str()),
                            _ => None,
                        })
                        .collect::<String>())
                } else if !completed {
                    Err("execution ended without a successful completion receipt".into())
                } else {
                    Ok(())
                };
                (outcome, Ok(CallToolResponse::Complete(result)))
            }
            Err(message) => (
                Err(message.clone()),
                Err(rmcp::ErrorData::internal_error(message, None)),
            ),
        };
        // IOPub has no acknowledgment of frontend observation.
        runtime.transcript.finish(call, &recorded);
        outcome
    });
    Ok(Execution {
        id,
        input: false,
        error: None,
        evaluation_id,
        task,
    })
}
