//! Disposable response observations of the existing operation owners.

use std::sync::Weak;
use std::sync::atomic::{AtomicBool, Ordering};

use super::lifecycle::{LifecycleState, WorkerGeneration};
use super::{Client, ClientInner};

pub(super) struct Source {
    client: Weak<ClientInner>,
    generation: WorkerGeneration,
    owner: Owner,
}

enum Owner {
    Evaluation(Weak<super::Evaluation>),
    Resolver(crate::resolver::ResolverPhase),
    Startup(Weak<AtomicBool>),
    ConnectionStartup,
    Replacement,
}

impl Source {
    pub(super) fn phase(&self) -> Option<&'static str> {
        let client = self.client.upgrade()?;
        let replacing = match &self.owner {
            Owner::Evaluation(evaluation) => evaluation
                .upgrade()
                .is_some_and(|evaluation| evaluation.replacement_observation()),
            _ => false,
        };
        // Wait for the owners instead of omitting a contended observation.
        // See the guard invariant on `ClientInner`.
        let active = client.operation.lock().expect("session operation lock");
        let lifecycle = client.lifecycle.lock().expect("worker lifecycle lock");
        if !lifecycle.generation.is(&self.generation)
            || matches!(lifecycle.state, LifecycleState::ShuttingDown { .. })
        {
            return None;
        }
        let observed = match &self.owner {
            Owner::Resolver(resolver) => resolver.phase(),
            Owner::Startup(startup)
                if startup
                    .upgrade()
                    .is_some_and(|ready| !ready.load(Ordering::Acquire)) =>
            {
                Some("startup")
            }
            Owner::ConnectionStartup
                if !client.startup_observation_complete.load(Ordering::Acquire)
                    && self.generation.is(&client.startup_generation) =>
            {
                Some("startup")
            }
            Owner::Replacement if matches!(lifecycle.state, LifecycleState::Restarting { .. }) => {
                Some("replacement")
            }
            Owner::Evaluation(_) if replacing => Some("replacement"),
            _ => None,
        };
        // Completion can leave a captured owner installed until delivery, or
        // hand preparation over to startup before this response is projected.
        observed.or_else(|| {
            // Retained sources can outlive a failed refresh. Observe the current
            // evaluation before falling back to lifecycle work.
            if active
                .cell()
                .filter(|active| active.evaluation.admission.generation.is(&self.generation))
                .is_some_and(|active| active.evaluation.replacement_observation())
            {
                Some("replacement")
            } else if let Some(phase) = lifecycle
                .processes
                .resolver
                .as_ref()
                .and_then(|resolver| resolver.handle.phase_observation().phase())
            {
                Some(phase)
            } else if matches!(lifecycle.state, LifecycleState::Restarting { .. }) {
                Some("replacement")
            } else if (!client.startup_observation_complete.load(Ordering::Acquire)
                && self.generation.is(&client.startup_generation))
                || lifecycle.starting()
            {
                Some("startup")
            } else {
                None
            }
        })
    }
}

impl Client {
    /// Observe session owners without waiting for a running cell or preparation.
    pub(crate) fn session_status(&self) -> &'static str {
        if !self.0.startup_observation_complete.load(Ordering::Acquire) {
            return "starting";
        }
        if !self.is_configured() {
            return "stopped";
        }
        let lifecycle = self.0.lifecycle.lock().expect("worker lifecycle lock");
        match lifecycle.state {
            LifecycleState::ShuttingDown { .. } => return "stopped",
            LifecycleState::Restarting { .. } => return "starting",
            LifecycleState::Ready => {}
        }
        if lifecycle.starting()
            || lifecycle
                .processes
                .resolver
                .as_ref()
                .is_some_and(|resolver| resolver.handle.phase_observation().phase().is_some())
        {
            return "starting";
        }
        let generation = lifecycle.generation.clone();
        let has_worker = lifecycle.has_worker();
        drop(lifecycle);
        let evaluation = self.0.operation.lock().expect("session operation lock");
        if let Some(active) = evaluation
            .cell()
            .filter(|active| active.evaluation.admission.generation.is(&generation))
        {
            let status = active.evaluation.session_status();
            if status != "idle" || has_worker {
                return status;
            }
        }
        if has_worker { "idle" } else { "stopped" }
    }

    pub(super) fn status_generation(&self) -> WorkerGeneration {
        self.0
            .lifecycle
            .lock()
            .expect("worker lifecycle lock")
            .generation
            .clone()
    }

    pub(super) fn status_source(&self, generation: WorkerGeneration) -> Option<Source> {
        let evaluation = self
            .0
            .operation
            .lock()
            .expect("session operation lock")
            .cell()
            .filter(|active| active.evaluation.admission.generation.is(&generation))
            .map(|active| std::sync::Arc::downgrade(&active.evaluation));
        let lifecycle = self.0.lifecycle.lock().expect("worker lifecycle lock");
        if !lifecycle.generation.is(&generation) {
            return None;
        }
        let owner = if let Some(evaluation) = evaluation {
            Owner::Evaluation(evaluation)
        } else if let Some(resolver) = lifecycle.processes.resolver.as_ref() {
            Owner::Resolver(resolver.handle.phase_observation())
        } else if matches!(lifecycle.state, LifecycleState::Restarting { .. }) {
            Owner::Replacement
        } else if let Some(startup) = lifecycle.startup_observation() {
            Owner::Startup(startup)
        } else if !self.0.startup_observation_complete.load(Ordering::Acquire)
            && generation.is(&self.0.startup_generation)
        {
            Owner::ConnectionStartup
        } else {
            return None;
        };
        Some(Source {
            client: std::sync::Arc::downgrade(&self.0),
            generation,
            owner,
        })
    }

    pub(crate) fn starting_response(&self) -> super::Response {
        let mut response = super::output::render_response(
            super::output::SendResponse::ReplacementStarting(super::Response::default()),
        );
        response.observe_phase(self.status_source(self.status_generation()));
        response
    }
}
