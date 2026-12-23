//! A kernel owns the sole session. Admit its cell before discovery yields,
//! then retain the wait claim until the worker supplies a terminal receipt.
use super::{Client, Response, output::render_response, send::send_response_from_wait};
use crate::worker_protocol::{ExecutionError, KernelRequest};
use std::sync::Arc;
use tokio::sync::{OwnedSemaphorePermit, Semaphore, mpsc};

#[derive(serde::Serialize)]
#[serde(tag = "event", rename_all = "snake_case")]
pub(crate) enum KernelOutput {
    Stream { name: &'static str, text: String },
    Display { data: String, mime_type: String },
    Result { text: String },
}

/// The originating relay is the only worker that can consume this answer.
pub(crate) struct KernelPrompt {
    pub(crate) id: u64,
    pub(super) commands: super::platform::RelayCommandSender,
}

impl KernelPrompt {
    pub(crate) fn answer(self, data: String) -> Result<(), String> {
        self.commands
            .send(crate::relay_protocol::RelayCommand::KernelInput {
                prompt_id: self.id,
                data,
            })
    }
}

pub(crate) enum KernelEvent {
    Output {
        id: String,
        data: KernelOutput,
        permit: OwnedSemaphorePermit,
    },
    OutputLimit {
        id: String,
        error: ExecutionError,
    },
    InputRequested {
        prompt: String,
        reply: KernelPrompt,
    },
    InputEnded,
    ExecutionError(ExecutionError),
}

// The permit follows each publication through both queues until the controller
// flushes its pipe. Charge per-message overhead to bound tiny writes as well.
const OUTPUT_BYTES: usize = 16 * 1024 * 1024;
const FRAME_OVERHEAD: usize = 512;

pub(super) struct KernelSubscription {
    sender: mpsc::UnboundedSender<KernelEvent>,
    budget: Arc<Semaphore>,
    pub(super) request: Option<KernelRequest>,
    // Capture the request on publication, before another cell can be
    // admitted. Silent cells and overloaded streams have no live output.
    output_id: Option<String>,
}

impl KernelSubscription {
    pub(super) fn new(sender: mpsc::UnboundedSender<KernelEvent>) -> Self {
        Self {
            sender,
            budget: Arc::new(Semaphore::new(OUTPUT_BYTES)),
            request: None,
            output_id: None,
        }
    }

    pub(super) fn begin(&mut self, id: &str, request: KernelRequest) {
        self.output_id = (!request.silent).then(|| id.to_owned());
        self.request = Some(request);
    }

    pub(super) fn send(&self, event: KernelEvent) {
        let _ = self.sender.send(event);
    }

    pub(super) fn publish(&mut self, bytes: usize, data: impl FnOnce() -> KernelOutput) {
        let Some(id) = &self.output_id else {
            return;
        };
        // Never wait for a slow transport while holding the output tape or
        // operation locks. Send one failure and keep consuming native output.
        let cost = (bytes + id.len()).min(OUTPUT_BYTES) + FRAME_OVERHEAD;
        match self.budget.clone().try_acquire_many_owned(cost as u32) {
            Ok(permit) => self.send(KernelEvent::Output {
                id: id.clone(),
                data: data(),
                permit,
            }),
            Err(_) => {
                let id = self.output_id.take().expect("live kernel output");
                self.send(KernelEvent::OutputLimit {
                    id,
                    error: ExecutionError::kernel_failure(
                        "OutputLimitExceeded",
                        "Jupyter output queue exceeded 16 MiB. Further live output was omitted.",
                    ),
                });
            }
        }
    }
}

impl Client {
    pub(crate) fn kernel_events(&self) -> mpsc::UnboundedReceiver<KernelEvent> {
        self.0.output.kernel_events()
    }

    pub(crate) fn start_kernel_cell(
        &self,
        id: &str,
        cell: crate::cell::Cell,
        request: KernelRequest,
        transcript: crate::transcript::Transcript,
        call_id: Option<u64>,
    ) -> Result<(u64, impl Future<Output = Result<Response, String>> + use<>), String> {
        let activation = self.activate_session()?;
        let _operation = self.admit_operation()?;
        let _preparation = self.admit_send()?;
        // The kernel has one request at a time and never prelaunches. Both
        // the worker launch and its subsequent Evaluate see this policy.
        self.0.output.begin_kernel_request(id, request);
        let (evaluation, claim) =
            self.start_evaluation(cell, None, self.admit()?, transcript, call_id)?;
        let output = self.0.output.clone();
        Ok((evaluation.id(), async move {
            let _activation = activation;
            let receipt = evaluation.wait_terminal(claim).await?;
            // Interrupting bootstrap can settle the operation without dispatching
            // the cell. There is then no worker error for the execute reply.
            if evaluation.admission.withheld()? {
                output.kernel_event(|| {
                    KernelEvent::ExecutionError(ExecutionError::kernel_failure(
                        "KeyboardInterrupt",
                        "Interrupted before execution",
                    ))
                });
            }
            Ok(render_response(send_response_from_wait(receipt)))
        }))
    }
}
