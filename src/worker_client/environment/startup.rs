//! The connection owns package materialization. Each generation subscribes
//! independently and adopts the prepared paths into its private resolver.

use std::collections::{BTreeMap, HashMap};
use std::sync::{Arc, Mutex};

use tokio::sync::{oneshot, watch};

use crate::process_output::{DiagnosticProducer, Diagnostics};
use crate::resolver::preparation::{Preparation, Snapshot};
use crate::resolver::{ResolverControlOutcome, ResolverStopHandle};
use crate::worker_client::lifecycle::WorkerGeneration;
use crate::worker_client::{Client, WorkerLaunch};

use super::requirements::{PackageKey, RequirementDelta};
use super::resolution::{EnvironmentResolutionFailure as Failure, Resolution};
use super::state::Environment;

pub(in crate::worker_client) struct Prepared {
    pub(in crate::worker_client) environment: Environment,
    pub(in crate::worker_client) host: Snapshot,
}

impl Prepared {
    pub(super) fn adopt(
        &self,
        client: &Client,
        generation: &WorkerGeneration,
    ) -> Result<Environment, Failure> {
        let local = client
            .0
            .resolver_preparation
            .lock()
            .expect("preparation lock")
            .clone()
            .expect("startup resolver");
        client
            .resolution(generation)
            .call(|started| local.adopt(&self.host, started))?;
        let mut environment = self.environment.clone();
        environment.rebind_preparation(&local);
        Ok(environment)
    }
}

pub(in crate::worker_client) struct StartupPackages {
    discovered: Snapshot,
    initial: Environment,
    default: PackageKey,
    attempts: Mutex<Attempts>,
}

#[derive(Default)]
struct Attempts {
    closed: bool,
    by_request: HashMap<PackageKey, Arc<PackageOperation>>,
    eager_error: Option<(Arc<PackageOperation>, String)>,
}

// Publish both outcomes together. Workers observe preparation errors, while
// shutdown must also account for the resolver that performed the work.
struct Completion {
    result: Result<Arc<Prepared>, Failure>,
    retirement: Result<(), String>,
}

impl From<ResolverControlOutcome> for Failure {
    fn from(outcome: ResolverControlOutcome) -> Self {
        match outcome {
            ResolverControlOutcome::Interrupted => {
                Self::Interrupted("worker startup interrupted".into())
            }
            ResolverControlOutcome::Cancelled => Self::Cancelled("worker startup cancelled".into()),
        }
    }
}

pub(super) struct PackageOperation {
    is_default: bool,
    result: watch::Receiver<Option<Completion>>,
    control: Arc<Mutex<Control>>,
    host: Preparation,
}

#[derive(Default)]
struct Control {
    subscribers: BTreeMap<u64, Diagnostics>,
    next_subscriber: u64,
    ordinary: usize,
    claimed: bool,
    cancelled: Option<ResolverControlOutcome>,
    resolver: Option<ResolverStopHandle>,
}

impl StartupPackages {
    pub(in crate::worker_client) fn new(
        discovered: Snapshot,
        environment: &Environment,
    ) -> Result<Self, String> {
        Ok(Self {
            default: RequirementDelta::calculate(environment, Default::default())?
                .package_key(environment),
            initial: environment.clone(),
            discovered,
            attempts: Mutex::default(),
        })
    }

    pub(in crate::worker_client) fn prepared(&self) -> Option<Arc<Prepared>> {
        let attempts = self.attempts.lock().expect("startup package lock");
        let result = attempts.by_request.get(&self.default)?.result.borrow();
        result.as_ref()?.result.as_ref().ok().cloned()
    }

    pub(in crate::worker_client) fn take_eager_error(&self) -> Option<String> {
        self.attempts
            .lock()
            .expect("startup package lock")
            .eager_error
            .take()
            .map(|(_, message)| message)
    }

    // A failed close stays owned even after its diagnostic has been collected.
    // Retry physical cleanup at EOF without erasing the original failed barrier.
    pub(in crate::worker_client) fn retirement_error(&self) -> Option<String> {
        self.attempts
            .lock()
            .expect("startup package lock")
            .by_request
            .values()
            .find_map(|operation| {
                operation
                    .result
                    .borrow()
                    .as_ref()?
                    .retirement
                    .as_ref()
                    .err()
                    .cloned()
            })
    }

    pub(in crate::worker_client) async fn shutdown(&self) -> Result<(), String> {
        let operations = {
            let mut attempts = self.attempts.lock().expect("startup package lock");
            attempts.closed = true;
            attempts.by_request.values().cloned().collect::<Vec<_>>()
        };
        // Start every bounded close before waiting for any of them.
        for operation in &operations {
            operation.host.request_close();
        }
        let mut failures = Vec::new();
        for operation in operations {
            let mut result = operation.result.clone();
            let receipt = result
                .wait_for(Option::is_some)
                .await
                .map_err(|_| "startup preparation task stopped without a result".to_string())
                .and_then(|done| {
                    done.as_ref()
                        .expect("published completion")
                        .retirement
                        .clone()
                });
            if let Err(error) = receipt {
                failures.push(error);
                if let Err(error) =
                    tokio::task::spawn_blocking(move || operation.host.close()).await
                {
                    failures.push(error.to_string());
                }
            }
        }
        if failures.is_empty() {
            Ok(())
        } else {
            failures.sort();
            Err(failures.join("; "))
        }
    }

    pub(super) fn resolve_default(
        &self,
        client: &Client,
        generation: &WorkerGeneration,
        launch: WorkerLaunch,
    ) -> Result<Arc<Prepared>, Failure> {
        let delta = RequirementDelta::calculate(&self.initial, Default::default())
            .map_err(Failure::Operation)?;
        self.dispatch(
            client,
            generation,
            &self.initial,
            delta,
            &self.default,
            launch,
        )
    }

    pub(super) fn resolve(
        &self,
        client: &Client,
        generation: &WorkerGeneration,
        environment: &Environment,
        delta: RequirementDelta,
        launch: WorkerLaunch,
    ) -> Result<Environment, Failure> {
        let key = delta.package_key(environment);
        self.dispatch(client, generation, environment, delta, &key, launch)?
            .adopt(client, generation)
    }

    fn dispatch(
        &self,
        client: &Client,
        generation: &WorkerGeneration,
        environment: &Environment,
        delta: RequirementDelta,
        key: &PackageKey,
        launch: WorkerLaunch,
    ) -> Result<Arc<Prepared>, Failure> {
        let (operation, start, subscriber) = {
            let mut attempts = self.attempts.lock().expect("startup package lock");
            if attempts.closed {
                return Err(Failure::Cancelled("worker is shutting down".into()));
            }
            if key == &self.default
                && launch == WorkerLaunch::Ordinary
                && let Some((_, message)) = attempts.eager_error.take()
            {
                return Err(Failure::Host(message));
            }
            let mut publish = None;
            let operation = attempts
                .by_request
                .entry(key.clone())
                .or_insert_with(|| {
                    let (sender, result) = watch::channel(None);
                    publish = Some(sender);
                    let control = Arc::new(Mutex::new(Control::default()));
                    let host = environment
                        .startup_base
                        .as_ref()
                        .unwrap_or(&self.discovered)
                        .resume(PackageOperation::diagnostics(control.clone()));
                    Arc::new(PackageOperation {
                        is_default: key == &self.default,
                        result,
                        control,
                        host,
                    })
                })
                .clone();
            if let Some(done) = &*operation.result.borrow()
                && let Ok(prepared) = &done.result
            {
                return Ok(prepared.clone());
            }
            let mut control = operation.control.lock().expect("package operation lock");
            let subscriber = control.next_subscriber;
            control.next_subscriber += 1;
            control.subscribers.insert(subscriber, client.diagnostics());
            control.ordinary += usize::from(launch == WorkerLaunch::Ordinary);
            drop(control);
            (operation, publish, subscriber)
        };
        if let Some(publish) = start {
            operation.start(client.clone(), environment.clone(), delta, publish);
        }
        let result = operation.wait(client, generation, launch, subscriber);
        if let Err(failure) = result {
            let unattended = launch == WorkerLaunch::Prelaunch
                && client
                    .current_evaluation()
                    .is_ok_and(|active| active.is_none())
                && client.ensure_generation(generation).is_ok();
            let mut attempts = self.attempts.lock().expect("startup package lock");
            if operation
                .result
                .borrow()
                .as_ref()
                .is_some_and(|done| done.retirement.is_ok() && done.result.is_err())
                && attempts
                    .by_request
                    .get(key)
                    .is_some_and(|current| Arc::ptr_eq(current, &operation))
            {
                attempts.by_request.remove(key);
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
        result
    }
}

impl PackageOperation {
    // Each resolver stream has its own decoder in every subscribed session.
    // Detachment and publication share the lock so later generations cannot
    // receive bytes from a subscription that has already been released.
    fn diagnostics(control: Arc<Mutex<Control>>) -> Diagnostics {
        Arc::new(move || {
            let control = control.clone();
            let mut streams = BTreeMap::<u64, DiagnosticProducer>::new();
            Box::new(move |bytes| {
                let control = control.lock().expect("package operation lock");
                streams.retain(|id, _| control.subscribers.contains_key(id));
                for (&id, sink) in &control.subscribers {
                    streams.entry(id).or_insert_with(|| sink())(bytes);
                }
            })
        })
    }

    fn start(
        self: &Arc<Self>,
        client: Client,
        mut environment: Environment,
        delta: RequirementDelta,
        publish: watch::Sender<Option<Completion>>,
    ) {
        let operation = self.clone();
        let host = self.host.clone();
        environment.startup_base = None;
        environment.rebind_preparation(&host);
        // Every blocking-pool thread can be occupied by a subscriber. The
        // one resolver they are waiting for needs its own execution capacity.
        let completion = publish.clone();
        let prepare = move || {
            let resolution = Resolution::shared(&client, &operation, &host);
            let result = resolution
                .prepare_environment(&environment, delta)
                .and_then(|mut environment| {
                    let snapshot = resolution.call(|started| host.snapshot(started))?;
                    if operation.is_default {
                        environment.startup_base = Some(snapshot.clone());
                    }
                    Ok(Arc::new(Prepared {
                        environment,
                        host: snapshot,
                    }))
                });
            // Every session, including the last departing waiter, observes
            // the same retirement barrier before another attempt may start.
            let cleanup = host.close().and_then(|()| host.check_ready());
            // Publication and the last subscriber's control have one ordering,
            // including the interval after snapshot and before confirmed close.
            let control = operation.control.lock().expect("package operation lock");
            let result = result.and_then(|prepared| match control.cancelled {
                Some(outcome) => Err(outcome.into()),
                None => Ok(prepared),
            });
            let result = match (result, &cleanup) {
                (result, Ok(())) => result,
                (Ok(_), Err(error)) => Err(Failure::Operation(error.clone())),
                (Err(failure), Err(error)) => Err(Failure::Operation(format!(
                    "{}; {error}",
                    failure.into_message()
                ))),
            };
            completion.send_replace(Some(Completion {
                result,
                retirement: cleanup,
            }));
        };
        if let Err(error) = std::thread::Builder::new()
            .name("startup-packages".into())
            .spawn(prepare)
        {
            publish.send_replace(Some(Completion {
                result: Err(Failure::Operation(format!(
                    "could not start package preparation: {error}"
                ))),
                retirement: Ok(()),
            }));
        }
    }

    pub(super) fn register(
        &self,
        resolver: ResolverStopHandle,
    ) -> Result<(), ResolverControlOutcome> {
        let mut control = self.control.lock().expect("package operation lock");
        if let Some(outcome) = control.cancelled {
            return Err(outcome);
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
        subscriber: u64,
    ) -> Result<Arc<Prepared>, Failure> {
        let mut result = self.result.clone();
        let (signal, detached) = oneshot::channel();
        let subscription = Subscription {
            operation: self.clone(),
            ordinary: launch == WorkerLaunch::Ordinary,
            subscriber,
            signal: Mutex::new(SubscriptionState::Waiting(signal)),
        };
        let handle = ResolverStopHandle::new(subscription);
        // A refused registration stops this subscription. The last one must
        // still wait for retirement, including operations between resolver calls.
        let registered = client.register_resolver_stop_handle(generation, handle.clone());
        let outcome = tokio::runtime::Handle::current().block_on(async {
            tokio::select! {
                biased;
                Ok(outcome) = detached => Err(outcome.into()),
                resolved = result.wait_for(Option::is_some) => resolved.map_err(|_| Failure::Operation("startup preparation task stopped without a result".into()))?.as_ref().expect("published result").result.clone(),
            }
        });
        if launch == WorkerLaunch::Ordinary && matches!(outcome, Err(Failure::Host(_))) {
            self.control.lock().expect("package operation lock").claimed = true;
        }
        registered.map_err(Failure::Operation)?;
        client
            .clear_resolver_stop_handle(&handle)
            .map_err(Failure::Operation)?;
        outcome
    }
}

/// An interrupt detaches one generation. The final subscriber controls the
/// resolver itself and retains its complete diagnostic and cleanup receipt.
struct Subscription {
    operation: Arc<PackageOperation>,
    ordinary: bool,
    subscriber: u64,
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
            control.subscribers.remove(&self.subscriber);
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
        if self.operation.result.borrow().is_some() {
            return Ok(false);
        }
        match &*signal {
            SubscriptionState::Waiting(_) => {
                control.subscribers.remove(&self.subscriber);
                control.ordinary -= usize::from(self.ordinary);
                if !control.subscribers.is_empty() {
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
            (resolver, ResolverControlOutcome::Cancelled) => {
                // Close starts the host's bounded retirement even if it cannot
                // read the cancellation request or publish an operation result.
                let cancel = resolver.map_or(Ok(()), |resolver| resolver.stop());
                self.operation.host.request_close();
                cancel.map(|()| true)
            }
            (None, ResolverControlOutcome::Interrupted) => Ok(true),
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
        ) || self
            .operation
            .result
            .borrow()
            .as_ref()
            .is_some_and(|done| done.retirement.is_ok())
    }
    fn retirement_confirmed(&self) -> bool {
        self.cleanup_confirmed()
    }
    fn terminal_report(&self) -> Option<crate::resolver::ResolverTerminalReport> {
        None
    }
}
