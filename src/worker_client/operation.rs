//! Session ownership runs from admission through delivery. An eager startup
//! without an accepted cell occupies the slot only if it has an error to report.

use std::sync::{MutexGuard, mpsc};

use super::lifecycle::{LifecycleState, WorkerGeneration};
use super::output::{Response, ResponseAcknowledgment, SendFailure};
use super::{ActiveEvaluation, Client};

pub(super) enum SessionOperation {
    Idle,
    Cell(ActiveEvaluation),
    StartupFailed(Response),
    DeliveringStartup(mpsc::Receiver<ResponseAcknowledgment>),
}

impl SessionOperation {
    pub(super) fn cell(&self) -> Option<&ActiveEvaluation> {
        match self {
            Self::Cell(active) => Some(active),
            Self::Idle | Self::StartupFailed(_) | Self::DeliveringStartup(_) => None,
        }
    }

    pub(super) fn startup_failed(&self) -> bool {
        match self {
            Self::Idle => false,
            Self::Cell(active) => active.evaluation.startup_failed(),
            Self::StartupFailed(_) | Self::DeliveringStartup(_) => true,
        }
    }

    pub(super) fn ensure_startup_delivered(&self) -> Result<(), String> {
        if self.startup_failed() {
            return Err("worker startup failed. Collect Console output before retrying".into());
        }
        Ok(())
    }

    pub(super) fn settle_delivery(&mut self, client: &Client) -> Result<(), String> {
        match self {
            Self::Cell(active) if active.evaluation.reap_delivered_completion()? => {
                *self = Self::Idle;
                client.0.admission_changed.notify_waiters();
            }
            Self::DeliveringStartup(delivery) => match delivery.try_recv() {
                Ok(ResponseAcknowledgment::Delivered) => *self = Self::Idle,
                Ok(ResponseAcknowledgment::Unclaimed(response)) => {
                    *self = Self::StartupFailed(response);
                }
                Err(mpsc::TryRecvError::Empty) => {}
                Err(mpsc::TryRecvError::Disconnected) => {
                    return Err("startup response delivery acknowledgment stopped".into());
                }
            },
            Self::Idle | Self::Cell(_) | Self::StartupFailed(_) => {}
        }
        Ok(())
    }

    /// MCP alone can collect a session-owned result. An admitted cell keeps
    /// its normal claim and delivery path, even if it never entered a worker.
    pub(super) fn take_startup_failure(
        &mut self,
        client: &Client,
    ) -> Result<Option<Response>, String> {
        match self {
            Self::Idle | Self::Cell(_) => Ok(None),
            Self::StartupFailed(response) => {
                let mut response = std::mem::take(response);
                *self =
                    Self::DeliveringStartup(response.track_delivery(
                        client.0.admission_changed.clone(),
                        client.0.output.clone(),
                    ));
                Ok(Some(response))
            }
            Self::DeliveringStartup(_) => {
                Err("previous send response delivery is still pending".into())
            }
        }
    }

    pub(super) fn take_for_restart(
        &mut self,
    ) -> Result<Option<super::evaluation::EvaluationReservation>, String> {
        self.ensure_startup_delivered()?;
        let reservation = self
            .cell()
            .map(|active| active.evaluation.reserve_for_restart())
            .transpose()?;
        *self = Self::Idle;
        Ok(reservation)
    }
}

impl Client {
    pub(super) fn operation(&self) -> Result<MutexGuard<'_, SessionOperation>, String> {
        let mut operation = self
            .0
            .operation
            .lock()
            .map_err(|_| "session operation lock poisoned")?;
        operation.settle_delivery(self)?;
        Ok(operation)
    }

    pub(super) fn current_evaluation(&self) -> Result<Option<ActiveEvaluation>, String> {
        Ok(self.operation()?.cell().cloned())
    }

    pub(crate) fn has_pending_cell(&self) -> Result<bool, String> {
        Ok(self.operation()?.cell().is_some())
    }

    pub(super) fn fail_prelaunch(&self, generation: &WorkerGeneration, failure: SendFailure) {
        let mut operation = self.operation().expect("session operation lock");
        let mut lifecycle = self.0.lifecycle.lock().expect("worker lifecycle lock");
        if lifecycle.state != LifecycleState::Ready || !lifecycle.generation.is(generation) {
            return;
        }
        lifecycle.finish_failed_startup();
        if let Some(recording) = self.0.recording.lock().expect("recording lock").as_ref() {
            recording.startup_failed(&failure.message);
        }
        if let Some(active) = operation.cell() {
            let requirements = active
                .initial_requirements
                .lock()
                .expect("initial requirements lock");
            let validation = self.validate_initial_cell(active.language, requirements.as_ref());
            active.evaluation.fail_startup(failure, validation.err());
        } else {
            self.0.output.push_failure(failure);
            *operation = SessionOperation::StartupFailed(self.0.output.take());
        }
        self.0.admission_changed.notify_waiters();
    }
}
