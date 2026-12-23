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

pub(crate) enum KernelEvent {
    Output {
        data: KernelOutput,
        permit: OwnedSemaphorePermit,
    },
    OutputLimit(ExecutionError),
    InputRequested {
        prompt_id: u64,
        prompt: String,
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
    omit_output: bool,
}

impl KernelSubscription {
    pub(super) fn new(sender: mpsc::UnboundedSender<KernelEvent>) -> Self {
        Self {
            sender,
            budget: Arc::new(Semaphore::new(OUTPUT_BYTES)),
            request: None,
            omit_output: false,
        }
    }

    pub(super) fn begin(&mut self, request: KernelRequest) {
        self.omit_output = request.silent;
        self.request = Some(request);
    }

    pub(super) fn send(&self, event: KernelEvent) {
        let _ = self.sender.send(event);
    }

    pub(super) fn publish(&mut self, bytes: usize, data: impl FnOnce() -> KernelOutput) {
        if self.omit_output {
            return;
        }
        // Never wait for a slow transport while holding the output tape or
        // operation locks. Send one failure and keep consuming native output.
        let cost = bytes.min(OUTPUT_BYTES) + FRAME_OVERHEAD;
        match self.budget.clone().try_acquire_many_owned(cost as u32) {
            Ok(permit) => self.send(KernelEvent::Output {
                data: data(),
                permit,
            }),
            Err(_) => {
                self.omit_output = true;
                self.send(KernelEvent::OutputLimit(ExecutionError::kernel_failure(
                    "OutputLimitExceeded",
                    "Jupyter output queue exceeded 16 MiB. Further live output was omitted.",
                )));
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
        self.0.output.begin_kernel_request(request);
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
