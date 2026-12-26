//! A worker can have one nested resolver request. Only its dispatcher
//! publishes the reply and retains the candidate for later activation.

use std::sync::mpsc;
use std::thread;

use super::{PendingPythonCandidate, RuntimeCandidates, WorkerEvent, WorkerOperationState};
use crate::relay_protocol::RelayCommand;
use crate::worker_client::environment::RuntimeRResolutionFailure;
use crate::worker_client::platform::RelayCommandSender;
use crate::worker_protocol::RResolutionFailureKind;

pub(in crate::worker_client) enum Resolution {
    R(Result<crate::resolver::ManagedR, RuntimeRResolutionFailure>),
    Python(Result<Box<PendingPythonCandidate>, String>),
    Version(Result<String, String>),
}

pub(super) struct Resolver<'scope, 'env> {
    scope: &'scope thread::Scope<'scope, 'env>,
    events: mpsc::Sender<WorkerEvent>,
    pub(super) pending: bool,
}

impl<'scope, 'env> Resolver<'scope, 'env> {
    pub(super) fn new(
        scope: &'scope thread::Scope<'scope, 'env>,
        events: mpsc::Sender<WorkerEvent>,
    ) -> Self {
        Self {
            scope,
            events,
            pending: false,
        }
    }

    pub(super) fn start(
        &mut self,
        resolve: impl FnOnce() -> Resolution + Send + 'scope,
    ) -> Result<(), String> {
        // The scope joins outstanding work on every dispatcher exit. Send
        // even task failures to the connection that admitted the request.
        let events = self.events.clone();
        thread::Builder::new()
            .name("worker resolution".into())
            .spawn_scoped(self.scope, move || {
                let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(resolve))
                    .map_err(|_| "worker resolution task failed".to_string());
                let _ = events.send(WorkerEvent::ResolutionFinished(result));
            })
            .map_err(|error| format!("could not start worker resolution: {error}"))?;
        self.pending = true;
        Ok(())
    }
}

impl Resolution {
    pub(super) fn reply(
        self,
        operation: &WorkerOperationState,
        commands: &RelayCommandSender,
        candidates: &mut RuntimeCandidates,
    ) -> Result<(), String> {
        match self {
            Self::R(result) => {
                let (response, awaiting_activation) = match result {
                    Ok(managed) => {
                        let library = managed
                            .library()
                            .to_str()
                            .ok_or_else(|| "resolved R library path is not UTF-8".to_string())?
                            .to_string();
                        candidates.r.push(managed);
                        (RelayCommand::RResolved { library }, true)
                    }
                    Err(failure) => {
                        let (failure, message) = match failure {
                            RuntimeRResolutionFailure::Ordinary(message) => {
                                (RResolutionFailureKind::Host, message)
                            }
                            RuntimeRResolutionFailure::Interrupted => (
                                RResolutionFailureKind::Interrupted,
                                "R package resolution interrupted".to_string(),
                            ),
                            RuntimeRResolutionFailure::Cancelled(message) => {
                                (RResolutionFailureKind::Operation, message)
                            }
                            RuntimeRResolutionFailure::Infrastructure(message) => {
                                return Err(message);
                            }
                        };
                        (RelayCommand::RResolutionFailed { failure, message }, false)
                    }
                };
                commands.send(response)?;
                operation.runtime_r_reply_sent(awaiting_activation)
            }
            Self::Python(result) => commands.send(match result {
                Ok(candidate) => {
                    let python = candidate.managed.python().to_string_lossy().into_owned();
                    let native = Some(Box::new(crate::worker_protocol::NativePythonActivation {
                        selected: candidate.configuration.clone(),
                        requirements: candidate.managed.requirements().clone(),
                    }));
                    candidates.python.push(*candidate);
                    RelayCommand::PythonResolved { python, native }
                }
                Err(message) => RelayCommand::PythonResolutionFailed { message },
            }),
            Self::Version(result) => commands.send(match result {
                Ok(version) => RelayCommand::PythonVersionResolved { version },
                Err(message) => RelayCommand::PythonVersionResolutionFailed { message },
            }),
        }
    }
}
