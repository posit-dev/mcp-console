//! The connection owns package materialization. Each generation subscribes
//! independently and adopts the prepared paths into its private resolver.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use tokio::sync::{oneshot, watch};

use crate::resolver::preparation::{Preparation, Snapshot};
use crate::resolver::{ResolverControlOutcome, ResolverStopHandle};
use crate::worker_client::lifecycle::WorkerGeneration;
use crate::worker_client::{Client, WorkerLaunch};

use super::requirements::RequirementDelta;
use super::resolution::{EnvironmentResolutionFailure as Failure, Resolution};
use super::state::Environment;

struct Prepared {
    environment: Environment,
    host: Snapshot,
}

pub(in crate::worker_client) struct StartupPackages {
    discovered: Snapshot,
    attempts: Mutex<Attempts>,
}

#[derive(Default)]
struct Attempts {
    current: Option<Arc<PackageOperation>>,
    eager_error: Option<(Arc<PackageOperation>, String)>,
}

pub(super) struct PackageOperation {
    result: watch::Receiver<Option<Result<Arc<Prepared>, Failure>>>,
    control: Mutex<Control>,
    unretired: Mutex<Option<(Preparation, String)>>,
    retired: AtomicBool,
}

#[derive(Default)]
struct Control {
    subscribers: usize,
    ordinary: usize,
    claimed: bool,
    cancelled: Option<ResolverControlOutcome>,
    resolver: Option<ResolverStopHandle>,
}

impl StartupPackages {
    pub(in crate::worker_client) fn new(discovered: Snapshot) -> Self {
        Self {
            discovered,
            attempts: Mutex::default(),
        }
    }

    pub(in crate::worker_client) fn take_eager_error(&self) -> Option<String> {
        self.attempts
            .lock()
            .expect("startup package lock")
            .eager_error
            .take()
            .map(|(_, message)| message)
    }

    pub(in crate::worker_client) fn has_eager_error(&self) -> bool {
        self.attempts
            .lock()
            .expect("startup package lock")
            .eager_error
            .is_some()
    }

    // A failed close stays owned even after its diagnostic has been collected.
    // Retry physical cleanup at EOF without erasing the original failed barrier.
    pub(in crate::worker_client) fn unretired(&self) -> Option<(Preparation, String)> {
        self.attempts
            .lock()
            .expect("startup package lock")
            .current
            .as_ref()?
            .unretired
            .lock()
            .expect("package retirement lock")
            .clone()
    }

    pub(super) fn resolve(
        &self,
        client: &Client,
        generation: &WorkerGeneration,
        local: &Preparation,
        environment: &Environment,
        delta: RequirementDelta,
        launch: WorkerLaunch,
    ) -> Result<Environment, Failure> {
        let (operation, start) = {
            let mut attempts = self.attempts.lock().expect("startup package lock");
            if launch == WorkerLaunch::Ordinary
                && let Some((_, message)) = attempts.eager_error.take()
            {
                return Err(Failure::Host(message));
            }
            let mut publish = None;
            let operation = attempts
                .current
                .get_or_insert_with(|| {
                    let (sender, result) = watch::channel(None);
                    publish = Some(sender);
                    Arc::new(PackageOperation {
                        result,
                        control: Mutex::default(),
                        unretired: Mutex::default(),
                        retired: AtomicBool::new(false),
                    })
                })
                .clone();
            let mut control = operation.control.lock().expect("package operation lock");
            control.subscribers += 1;
            control.ordinary += usize::from(launch == WorkerLaunch::Ordinary);
            drop(control);
            (operation, publish)
        };
        if let Some(publish) = start {
            operation.start(
                self.discovered.resume(client.diagnostics()),
                client.clone(),
                environment.clone(),
                delta,
                publish,
            );
        }
        let result = operation.wait(client, generation, launch);
        if let Err(failure) = result {
            let unattended = launch == WorkerLaunch::Prelaunch
                && client
                    .current_evaluation()
                    .is_ok_and(|active| active.is_none())
                && client.ensure_generation(generation).is_ok();
            let mut attempts = self.attempts.lock().expect("startup package lock");
            if operation.retired.load(Ordering::Acquire)
                && operation
                    .result
                    .borrow()
                    .as_ref()
                    .is_some_and(Result::is_err)
                && attempts
                    .current
                    .as_ref()
                    .is_some_and(|current| Arc::ptr_eq(current, &operation))
            {
                attempts.current = None;
            }
            if let Failure::Host(message) = &failure {
                if unattended {
                    let control = operation.control.lock().expect("package operation lock");
                    if !control.claimed && control.ordinary == 0 {
                        attempts.eager_error = Some((operation.clone(), message.clone()));
                    }
                    return Err(Failure::SharedPrelaunch(message.clone()));
                }
                if launch == WorkerLaunch::Ordinary || launch == WorkerLaunch::Prelaunch {
                    operation
                        .control
                        .lock()
                        .expect("package operation lock")
                        .claimed = true;
                    if attempts
                        .eager_error
                        .as_ref()
                        .is_some_and(|(source, _)| Arc::ptr_eq(source, &operation))
                    {
                        attempts.eager_error = None;
                    }
                }
            }
            return Err(failure);
        }
        let prepared = result?;
        client
            .resolution(generation)
            .call(|started| local.adopt(&prepared.host, started))?;
        let mut environment = prepared.environment.clone();
        environment.rebind_preparation(local);
        Ok(environment)
    }
}

impl PackageOperation {
    fn start(
        self: &Arc<Self>,
        host: Preparation,
        client: Client,
        mut environment: Environment,
        delta: RequirementDelta,
        publish: watch::Sender<Option<Result<Arc<Prepared>, Failure>>>,
    ) {
        let operation = self.clone();
        environment.rebind_preparation(&host);
        tokio::task::spawn_blocking(move || {
            let resolution = Resolution::shared(&client, &operation, &host);
            let result = resolution
                .prepare_environment(&environment, delta)
                .and_then(|mut environment| {
                    let snapshot = resolution.call(|started| host.snapshot(started))?;
                    environment.rebind_preparation(&snapshot.resume(client.diagnostics()));
                    Ok(Arc::new(Prepared {
                        environment,
                        host: snapshot,
                    }))
                });
            // Every session, including the last departing waiter, observes
            // the same retirement barrier before another attempt may start.
            let cleanup = host.close().and_then(|()| host.check_ready());
            if let Err(error) = &cleanup {
                *operation.unretired.lock().expect("package retirement lock") =
                    Some((host, error.clone()));
            }
            operation.retired.store(cleanup.is_ok(), Ordering::Release);
            let result = match (result, cleanup) {
                (result, Ok(())) => result,
                (Ok(_), Err(error)) => Err(Failure::Operation(error)),
                (Err(failure), Err(error)) => Err(Failure::Operation(format!(
                    "{}; {error}",
                    failure.into_message()
                ))),
            };
            publish.send_replace(Some(result));
        });
    }

    pub(super) fn register(&self, resolver: ResolverStopHandle) -> Result<(), String> {
        let mut control = self.control.lock().expect("package operation lock");
        if control.cancelled.is_some() {
            drop(control);
            resolver.stop()?;
            return Err("worker startup cancelled".into());
        }
        control.resolver = Some(resolver);
        Ok(())
    }

    pub(super) fn clear(&self) {
        self.control
            .lock()
            .expect("package operation lock")
            .resolver = None;
    }

    fn wait(
        self: &Arc<Self>,
        client: &Client,
        generation: &WorkerGeneration,
        launch: WorkerLaunch,
    ) -> Result<Arc<Prepared>, Failure> {
        let mut result = self.result.clone();
        let (signal, detached) = oneshot::channel();
        let subscription = Subscription {
            operation: self.clone(),
            ordinary: launch == WorkerLaunch::Ordinary,
            signal: Mutex::new(SubscriptionState::Waiting(signal)),
        };
        let handle = ResolverStopHandle::new(subscription);
        // A refused registration stops this subscription. The last one must
        // still wait for retirement, including operations between resolver calls.
        let registered = client.register_resolver_stop_handle(generation, handle.clone());
        let outcome = tokio::runtime::Handle::current().block_on(async {
            tokio::select! {
                biased;
                Ok(outcome) = detached => match outcome {
                    ResolverControlOutcome::Interrupted => Err(Failure::Interrupted("worker startup interrupted".into())),
                    ResolverControlOutcome::Cancelled => Err(Failure::Cancelled("worker startup cancelled".into())),
                },
                resolved = result.wait_for(Option::is_some) => resolved.map_err(|_| Failure::Operation("startup preparation task stopped without a result".into()))?.as_ref().expect("published result").clone(),
            }
        });
        if launch == WorkerLaunch::Ordinary && matches!(outcome, Err(Failure::Host(_))) {
            self.control.lock().expect("package operation lock").claimed = true;
        }
        drop(handle);
        registered.map_err(Failure::Operation)?;
        client
            .clear_resolver_stop_handle(generation)
            .map_err(Failure::Operation)?;
        outcome
    }
}

/// An interrupt detaches one generation. The final subscriber controls the
/// resolver itself and retains its complete diagnostic and cleanup receipt.
struct Subscription {
    operation: Arc<PackageOperation>,
    ordinary: bool,
    signal: Mutex<SubscriptionState>,
}

enum SubscriptionState {
    Waiting(oneshot::Sender<ResolverControlOutcome>),
    Detached,
    Retiring,
}

impl Drop for Subscription {
    fn drop(&mut self) {
        if matches!(
            self.signal.get_mut().expect("subscription lock"),
            SubscriptionState::Waiting(_)
        ) {
            let mut control = self
                .operation
                .control
                .lock()
                .expect("package operation lock");
            control.subscribers -= 1;
            control.ordinary -= usize::from(self.ordinary);
        }
    }
}

impl Subscription {
    fn signal(&self, outcome: ResolverControlOutcome) -> Result<bool, String> {
        let mut signal = self.signal.lock().expect("subscription lock");
        let mut control = self
            .operation
            .control
            .lock()
            .expect("package operation lock");
        match &*signal {
            SubscriptionState::Waiting(_) => {
                control.subscribers -= 1;
                control.ordinary -= usize::from(self.ordinary);
                if control.subscribers != 0 {
                    let SubscriptionState::Waiting(sender) =
                        std::mem::replace(&mut *signal, SubscriptionState::Detached)
                    else {
                        unreachable!()
                    };
                    return Ok(sender.send(outcome).is_ok());
                }
                *signal = SubscriptionState::Retiring;
            }
            // EOF can escalate an interrupted resolver to cancellation.
            SubscriptionState::Retiring
                if outcome == ResolverControlOutcome::Cancelled
                    && control.cancelled == Some(ResolverControlOutcome::Interrupted) => {}
            SubscriptionState::Retiring | SubscriptionState::Detached => return Ok(false),
        }
        control.cancelled = Some(outcome);
        let resolver = control.resolver.clone();
        drop(control);
        drop(signal);
        match (resolver, outcome) {
            (Some(resolver), ResolverControlOutcome::Interrupted) => resolver.interrupt(),
            (Some(resolver), ResolverControlOutcome::Cancelled) => resolver.stop().map(|()| true),
            (None, _) => Ok(true),
        }
    }
}

impl crate::resolver::ResolverControl for Subscription {
    fn stop(&self) -> Result<(), String> {
        self.signal(ResolverControlOutcome::Cancelled).map(|_| ())
    }
    fn interrupt(&self) -> Result<bool, String> {
        self.signal(ResolverControlOutcome::Interrupted)
    }
    fn control_outcome(&self) -> Option<ResolverControlOutcome> {
        None
    }
    fn cleanup_confirmed(&self) -> bool {
        matches!(
            *self.signal.lock().expect("subscription lock"),
            SubscriptionState::Detached
        ) || self.operation.retired.load(Ordering::Acquire)
    }
    fn retirement_confirmed(&self) -> bool {
        self.cleanup_confirmed()
    }
    fn terminal_report(&self) -> Option<crate::resolver::ResolverTerminalReport> {
        None
    }
}
