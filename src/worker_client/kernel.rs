//! A kernel owns the sole session. Admit its cell before discovery yields,
//! then retain the wait claim until the worker supplies a terminal receipt.
use super::{Client, Response, output::render_response, send::send_response_from_wait};
use tokio::sync::mpsc;

pub(crate) enum KernelEvent {
    Stream { name: &'static str, text: String },
    Display { data: String, mime_type: String },
    Result { text: String },
    InputRequested { prompt: String },
    InputEnded,
    ExecutionError(crate::worker_protocol::ExecutionError),
}

impl Client {
    pub(crate) fn kernel_events(&self) -> mpsc::UnboundedReceiver<KernelEvent> {
        self.0.output.kernel_events()
    }

    pub(crate) fn start_kernel_cell(
        &self,
        cell: crate::cell::Cell,
        transcript: crate::transcript::Transcript,
        call_id: Option<u64>,
    ) -> Result<(u64, impl Future<Output = Result<Response, String>> + use<>), String> {
        let activation = self.activate_session()?;
        let _operation = self.admit_operation()?;
        let _preparation = self.admit_send()?;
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
                    KernelEvent::ExecutionError(crate::worker_protocol::ExecutionError::new(
                        "KeyboardInterrupt",
                        "Interrupted before execution",
                    ))
                });
            }
            Ok(render_response(send_response_from_wait(receipt)))
        }))
    }
}
