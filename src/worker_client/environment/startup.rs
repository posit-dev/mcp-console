//! Share the connection's startup declaration. Each session adopts the result
//! into its own preparation host before launching its independent worker.

use std::sync::{Arc, Mutex};

use tokio::sync::{oneshot, watch};

use crate::resolver::preparation::Snapshot;
use crate::resolver::{ResolverControlOutcome, ResolverStopHandle};
use crate::worker_client::configuration::BuiltinSetup;
use crate::worker_client::lifecycle::WorkerGeneration;
use crate::worker_client::{Client, WorkerLaunch};

use super::resolution::EnvironmentResolutionFailure as Failure;
use super::state::Environment;

struct Prepared {
    environment: Environment,
    host: Snapshot,
}

type ResultReceiver = watch::Receiver<Option<Result<Arc<Prepared>, Failure>>>;

#[derive(Default)]
pub(in crate::worker_client) struct StartupPackages(Mutex<Attempts>);

#[derive(Default)]
struct Attempts {
    current: Option<ResultReceiver>,
    // An eager attempt can finish before any cell has claimed its outcome.
    // A single ordinary call across the connection receives that error.
    eager_error: Option<String>,
}

impl StartupPackages {
    pub(in crate::worker_client) fn take_eager_error(&self) -> Option<String> {
        self.0
            .lock()
            .expect("startup package lock")
            .eager_error
            .take()
    }

    pub(in crate::worker_client) fn has_eager_error(&self) -> bool {
        self.0
            .lock()
            .expect("startup package lock")
            .eager_error
            .is_some()
    }

    pub(super) fn resolve(
        &self,
        client: &Client,
        generation: &WorkerGeneration,
        setup: &BuiltinSetup,
        launch: WorkerLaunch,
        prepare: impl FnOnce() -> Result<Environment, Failure>,
    ) -> Result<Environment, Failure> {
        let sender = {
            let mut attempt = self.0.lock().expect("startup package lock");
            if let Some(error) = attempt.eager_error.take()
                && launch != WorkerLaunch::Restart
            {
                return Err(Failure::Host(error));
            }
            if let Some(receiver) = &attempt.current {
                let receiver = receiver.clone();
                drop(attempt);
                let prepared = client
                    .await_startup_packages(generation, receiver)
                    .map_err(|failure| {
                        if let Failure::Host(message) = &failure {
                            if launch == WorkerLaunch::Prelaunch
                                && client.unattended_prelaunch(generation)
                            {
                                // The requesting session owns this failed attempt.
                                return Failure::SharedPrelaunch(message.clone());
                            }
                            self.take_eager_error();
                        }
                        failure
                    })?;
                client.startup_host_call(generation, |started| {
                    setup.bootstrap.adopt(&prepared.host, started)
                })?;
                let mut environment = prepared.environment.clone();
                environment.rebind_preparation(&setup.bootstrap);
                return Ok(environment);
            }
            let (sender, receiver) = watch::channel(None);
            attempt.current = Some(receiver);
            sender
        };

        let result = prepare().and_then(|environment| {
            let host = client
                .startup_host_call(generation, |started| setup.bootstrap.snapshot(started))?;
            // Publish the accepted paths and declarations without holding the
            // preparing session's resolver process or any subsequent live changes.
            let mut baseline = environment.clone();
            baseline.rebind_preparation(&host.resume(client.diagnostics()));
            let prepared = Prepared {
                environment: baseline,
                host,
            };
            Ok((environment, Arc::new(prepared)))
        });
        let unattended = matches!(&result, Err(Failure::Host(_)))
            && launch == WorkerLaunch::Prelaunch
            && client.unattended_prelaunch(generation);
        let mut attempt = self.0.lock().expect("startup package lock");
        // Existing waiters receive this attempt's failure. A later request can
        // retry through ordinary worker startup only if the resolver confirmed cleanup.
        sender.send_replace(Some(
            result
                .as_ref()
                .map(|(_, prepared)| prepared.clone())
                .map_err(Clone::clone),
        ));
        if result.is_err() && setup.bootstrap.check_ready().is_ok() {
            attempt.current = None;
        }
        if unattended && let Err(Failure::Host(message)) = &result {
            attempt.eager_error = Some(message.clone());
            return Err(Failure::SharedPrelaunch(message.clone()));
        }
        result.map(|(environment, _)| environment)
    }
}

impl Client {
    fn unattended_prelaunch(&self, generation: &WorkerGeneration) -> bool {
        self.current_evaluation()
            .is_ok_and(|active| active.is_none())
            && self.ensure_generation(generation).is_ok()
    }

    fn startup_host_call<T>(
        &self,
        generation: &WorkerGeneration,
        run: impl FnOnce(&dyn Fn(ResolverStopHandle) -> Result<(), String>) -> Result<T, String>,
    ) -> Result<T, Failure> {
        self.ensure_startup(generation)
            .map_err(Failure::Operation)?;
        let result = run(&|handle| self.register_resolver_stop_handle(generation, handle));
        self.clear_resolver_stop_handle(generation)
            .map_err(Failure::Operation)?;
        self.ensure_startup(generation)
            .map_err(Failure::Operation)?;
        result.map_err(Failure::Operation)
    }

    fn await_startup_packages(
        &self,
        generation: &WorkerGeneration,
        mut receiver: ResultReceiver,
    ) -> Result<Arc<Prepared>, Failure> {
        if let Some(result) = receiver.borrow().clone() {
            return result;
        }
        let (signal, cancelled) = oneshot::channel();
        self.register_resolver_stop_handle(
            generation,
            ResolverStopHandle::new(PackageWait(Mutex::new(Some(signal)))),
        )
        .map_err(Failure::Operation)?;
        let result = tokio::runtime::Handle::current().block_on(async {
            tokio::select! {
                biased;
                control = cancelled => match control.expect("registered wait control") {
                    ResolverControlOutcome::Interrupted => Err(Failure::Interrupted("worker startup interrupted".into())),
                    ResolverControlOutcome::Cancelled => Err(Failure::Cancelled("worker startup cancelled".into())),
                },
                result = receiver.wait_for(Option::is_some) => result
                    .map_err(|_| Failure::Operation("startup preparation owner stopped".into()))?
                    .clone().expect("completed startup preparation"),
            }
        });
        self.clear_resolver_stop_handle(generation)
            .map_err(Failure::Operation)?;
        result
    }
}

/// A waiter can abandon its own admission without controlling the resolver
/// process running another session's preparation.
struct PackageWait(Mutex<Option<oneshot::Sender<ResolverControlOutcome>>>);

impl PackageWait {
    fn signal(&self, outcome: ResolverControlOutcome) -> bool {
        self.0
            .lock()
            .expect("package wait lock")
            .take()
            .is_some_and(|sender| sender.send(outcome).is_ok())
    }
}

impl crate::resolver::ResolverControl for PackageWait {
    fn stop(&self) -> Result<(), String> {
        self.signal(ResolverControlOutcome::Cancelled);
        Ok(())
    }

    fn interrupt(&self) -> Result<bool, String> {
        Ok(self.signal(ResolverControlOutcome::Interrupted))
    }

    fn control_outcome(&self) -> Option<ResolverControlOutcome> {
        None
    }

    fn cleanup_confirmed(&self) -> bool {
        self.0
            .lock()
            .expect("package wait lock")
            .as_ref()
            .is_none_or(oneshot::Sender::is_closed)
    }

    fn retirement_confirmed(&self) -> bool {
        self.cleanup_confirmed()
    }

    fn terminal_report(&self) -> Option<crate::resolver::ResolverTerminalReport> {
        None
    }
}
