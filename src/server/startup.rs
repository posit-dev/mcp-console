//! Share initial preparation attempts while the MCP connection owns cancellation.
#[cfg(unix)]
use std::mem::MaybeUninit;
#[cfg(unix)]
use std::os::fd::AsRawFd;
#[cfg(unix)]
use std::os::unix::net::UnixStream;
use std::sync::{Arc, Mutex};

use super::discovery::Discovery;

const REGISTRATION_CLOSED: &str = "MCP connection closed during runtime preparation";

pub(super) struct Runtime {
    pub worker: crate::worker_client::Client,
    pub transcript: crate::transcript::Transcript,
}

pub(super) struct PreparedRuntime {
    pub configuration: crate::worker_client::ClientConfiguration,
    pub transcript: crate::transcript::Transcript,
}

pub(super) struct Discovered {
    configuration: crate::worker_client::SessionConfiguration,
    transcript: crate::transcript::Transcript,
}

type Attempt = Arc<Discovery>;

#[derive(Clone)]
pub(super) struct Startup {
    runtime: Arc<Runtime>,
    cancellation: Arc<Mutex<Cancellation>>,
    input_closed: super::InputClosed,
    prelaunch: bool,
    session_pool: crate::worker_client::SessionPool,
    discovery: Arc<Mutex<Attempt>>,
    source: Source,
}

#[derive(Clone)]
enum Source {
    Discover(Arc<Initializer>),
    Shared(Arc<Startup>),
}

type Initializer = dyn Fn(
        &dyn Fn(crate::resolver::ResolverStopHandle) -> Result<(), String>,
        crate::process_output::Diagnostics,
    ) -> Result<PreparedRuntime, String>
    + Send
    + Sync;

#[derive(Default)]
struct Cancellation {
    started: Option<Attempt>,
    closed: bool,
    admission_cancelled: bool,
    registration_closed: bool,
    resolvers: Vec<crate::resolver::ResolverStopHandle>,
    retrying: bool,
    interrupted_wait: bool,
}

impl Cancellation {
    fn discovery_retired(&self) -> bool {
        self.resolvers
            .iter()
            .all(|resolver| resolver.cleanup_confirmed() && resolver.retirement_confirmed())
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Admission {
    Observe,
    Activate,
}

impl Startup {
    /// Names join discovery before resuming their own resolver and worker.
    pub fn named(&self, name: &str) -> Result<Self, String> {
        let runtime = Arc::new(Runtime {
            worker: crate::worker_client::Client::pending_named(self.session_pool.try_reserve()?),
            transcript: self.runtime.transcript.for_session(name),
        });
        runtime.worker.record_with(runtime.transcript.clone());
        runtime
            .worker
            .inherit_integrator_output(&self.runtime.worker);
        Ok(Self {
            runtime,
            cancellation: Arc::new(Mutex::new(Cancellation::default())),
            input_closed: self.input_closed.clone(),
            prelaunch: false,
            session_pool: self.session_pool.clone(),
            discovery: self.discovery.clone(),
            source: Source::Shared(Arc::new(self.clone())),
        })
    }

    pub fn new(
        input_closed: super::InputClosed,
        runtime: Arc<Runtime>,
        prelaunch: bool,
        session_pool: crate::worker_client::SessionPool,
        initialize: impl Fn(
            &dyn Fn(crate::resolver::ResolverStopHandle) -> Result<(), String>,
            crate::process_output::Diagnostics,
        ) -> Result<PreparedRuntime, String>
        + Send
        + Sync
        + 'static,
    ) -> Self {
        runtime.worker.record_with(runtime.transcript.clone());
        Self {
            runtime,
            cancellation: Arc::new(Mutex::new(Cancellation::default())),
            input_closed,
            prelaunch,
            session_pool,
            discovery: Arc::new(Mutex::new(Discovery::new())),
            source: Source::Discover(Arc::new(initialize)),
        }
    }

    pub fn start(&self, admission: Admission) -> Result<(), String> {
        if let Source::Shared(owner) = &self.source {
            owner.start(Admission::Observe)?;
        }
        let default = matches!(self.source, Source::Discover(_));
        let worker = &self.runtime.worker;
        let eager;
        let (activation, attempt, generation, startup_admission, handle, mut detached, launch) = {
            let mut control = self.cancellation.lock().expect("startup cancellation lock");
            let attempt = self.discovery.lock().expect("discovery lock").clone();
            if control.closed {
                return Ok(());
            }
            let rejoin = control.interrupted_wait && admission == Admission::Activate;
            if !rejoin
                && control
                    .started
                    .as_ref()
                    .is_some_and(|previous| Arc::ptr_eq(previous, &attempt))
            {
                return Ok(());
            }
            // An admitted cell owns its result through delivery. A poll can
            // collect it without joining a replacement attempt. A retry can
            // discover for other sessions, but must leave this session's
            // package preparation to its next operation.
            let pending_cell = worker.has_pending_cell()?;
            if admission == Admission::Observe && pending_cell {
                return Ok(());
            }
            eager = self.prelaunch && !pending_cell;
            // Readiness belongs to the previous attempt until the new attempt owns capacity.
            let activation = self.runtime.worker.activate_session()?;
            let generation = worker.admit()?;
            let startup_admission = worker.reserve_worker_startup(&generation)?;
            let launch = default
                && control
                    .started
                    .as_ref()
                    .is_none_or(|previous| !Arc::ptr_eq(previous, &attempt));
            let subscription = attempt.subscribers.subscribe(default);
            let detached = subscription.detached();
            let handle = crate::resolver::ResolverStopHandle::new(subscription);
            worker.register_resolver_stop_handle(&generation, handle.clone())?;
            if control.interrupted_wait {
                self.runtime.worker.retry_failed_startup();
                control.interrupted_wait = false;
            } else if let Some(previous) = &control.started {
                // A restart elsewhere replaced a failed shared attempt. Existing
                // callers keep its result, and the next call joins the new attempt.
                let error = previous
                    .result
                    .borrow()
                    .as_ref()
                    .and_then(|result| result.as_ref().err())
                    .cloned()
                    .expect("only failed discovery can be retried");
                self.runtime.worker.finish_startup(Err(error));
                self.runtime.worker.retry_failed_startup();
                control.resolvers.clear();
            }
            if default {
                attempt.owner_settled.send_replace(false);
            }
            control.started = Some(attempt.clone());
            (
                activation,
                attempt,
                generation,
                startup_admission,
                handle,
                detached,
                launch,
            )
        };
        // Windows' reader can observe EOF before queued MCP input registers
        // this name. Finished sessions still drain through ShutdownReader.
        #[cfg(windows)]
        self.input_closed.cancel_startup_after_physical_eof();
        let observation = match &self.source {
            Source::Discover(initialize) if launch => {
                let (admit, admitted) = tokio::sync::oneshot::channel();
                let watcher = tokio::spawn(self.clone().observe_discovery(
                    initialize.clone(),
                    attempt.clone(),
                    generation.clone(),
                    admitted,
                ));
                Some((admit, watcher))
            }
            Source::Shared(_) | Source::Discover(_) => None,
        };
        let startup = self.clone();
        tokio::spawn(async move {
            // Startup owns capacity independently of the initiating request.
            let _activation = activation;
            let (mut result, interrupted_wait) = startup
                .wait_for_discovery(&attempt, handle, &mut detached)
                .await;
            // The caller may already have stopped waiting. Launch for input
            // accepted during discovery even when this session starts lazily.
            let worker = &startup.runtime.worker;
            let prelaunch = result.is_ok() && (eager || worker.has_startup_stdin(&generation));
            if let Some((admit, watcher)) = observation {
                let _ = admit.send(prelaunch);
                if !interrupted_wait {
                    result = watcher
                        .await
                        .expect("discovery observer returned")
                        .and(result);
                }
            } else if prelaunch {
                let owner = startup.clone();
                result = tokio::task::spawn_blocking(move || {
                    observe_input(owner.input_closed.clone(), || {
                        owner.runtime.worker.prelaunch(&generation);
                        Ok(())
                    })
                })
                .await
                .map_err(|error| format!("worker startup task failed: {error}"))
                .and_then(|result| result);
            }
            drop(startup_admission);
            let mut control = startup
                .cancellation
                .lock()
                .expect("startup cancellation lock");
            if control
                .started
                .as_ref()
                .is_none_or(|started| !Arc::ptr_eq(started, &attempt))
            {
                return;
            }
            control.interrupted_wait = worker.finish_startup(result) && interrupted_wait;
            control.retrying = false;
            if default {
                attempt.owner_settled.send_replace(true);
            }
        });
        Ok(())
    }

    async fn observe_discovery(
        self,
        initialize: Arc<Initializer>,
        attempt: Attempt,
        generation: crate::worker_client::WorkerGeneration,
        admitted: tokio::sync::oneshot::Receiver<bool>,
    ) -> Result<(), String> {
        let target = attempt.clone();
        let result = tokio::task::spawn_blocking(move || {
            // The observer is live before discovery admits a resolver. It stays
            // through prelaunch even if the transport cannot read physical EOF.
            observe_input(self.input_closed.clone(), || {
                let discovered = self.discover(&*initialize, &target);
                if let Err(error) = &discovered {
                    self.runtime.transcript.startup_failed(error);
                }
                target.finish(discovered);
                // Only prelaunch if the original default subscription is still attached.
                if matches!(admitted.blocking_recv(), Ok(true)) {
                    self.runtime.worker.prelaunch(&generation);
                }
                Ok(())
            })
        })
        .await
        .map_err(|error| format!("runtime preparation task failed: {error}"))
        .and_then(|result| result);
        if let Err(error) = &result
            && attempt.result.borrow().is_none()
        {
            attempt.finish(Err(error.clone()));
        }
        result
    }

    async fn wait_for_discovery(
        &self,
        attempt: &Attempt,
        handle: crate::resolver::ResolverStopHandle,
        detached: &mut tokio::sync::watch::Receiver<
            Option<crate::resolver::ResolverControlOutcome>,
        >,
    ) -> (Result<(), String>, bool) {
        let mut ready = attempt.result.subscribe();
        let worker = &self.runtime.worker;
        let mut left = false;
        let result = tokio::select! {
            biased;
            Ok(signal) = detached.wait_for(Option::is_some) => {
                left = true;
                Err(match signal.expect("detached subscription") {
                    crate::resolver::ResolverControlOutcome::Interrupted => "worker startup interrupted",
                    crate::resolver::ResolverControlOutcome::Cancelled => REGISTRATION_CLOSED,
                }.to_string())
            }
            result = ready.wait_for(Option::is_some) => result.expect("discovery owner is retained").as_ref().expect("completed discovery").clone(),
        };
        if !left && result.is_err() && matches!(self.source, Source::Shared(_)) {
            // A named restart observing this failure must be able to retry it
            // immediately, after the owner's local attempt releases admission.
            attempt
                .owner_settled
                .subscribe()
                .wait_for(|settled| *settled)
                .await
                .expect("discovery owner is retained");
        }
        let result = worker
            .clear_resolver_stop_handle(&handle)
            .and(result)
            .and_then(|discovered| {
                if matches!(self.source, Source::Shared(_)) {
                    let mut control = self.cancellation.lock().expect("startup cancellation lock");
                    if control.closed {
                        control.admission_cancelled = true;
                        return Err(REGISTRATION_CLOSED.into());
                    }
                    self.runtime
                        .transcript
                        .configure(discovered.transcript.clone());
                    worker.configure(discovered.configuration.resume(worker.diagnostics()));
                }
                Ok(())
            });
        (result, left)
    }

    fn discover(
        &self,
        initialize: &Initializer,
        attempt: &Attempt,
    ) -> Result<Arc<Discovered>, String> {
        let worker = &self.runtime.worker;
        {
            let mut control = self.cancellation.lock().expect("startup cancellation lock");
            if control.closed {
                control.admission_cancelled = true;
                return Err(REGISTRATION_CLOSED.into());
            }
        }
        let started = |resolver: crate::resolver::ResolverStopHandle| {
            let mut control = self.cancellation.lock().expect("startup cancellation lock");
            // Retain every peer's retirement evidence, even for a refused stage.
            control.resolvers.push(resolver.clone());
            if control.closed {
                control.registration_closed = true;
                return Err(REGISTRATION_CLOSED.into());
            }
            attempt
                .subscribers
                .register(resolver)
                .map_err(|_| "worker startup interrupted".to_string())
        };
        let prepared = initialize(&started, worker.diagnostics())?;
        let configuration = prepared
            .configuration
            .session_configuration(worker.diagnostics(), &started)?;
        // Record the metadata before configuring the worker admits early controls.
        self.runtime
            .transcript
            .configure(prepared.transcript.clone());
        worker.configure(prepared.configuration);
        Ok(Arc::new(Discovered {
            configuration,
            transcript: prepared.transcript,
        }))
    }

    /// Failed initial setup is retried under the connection's existing owner.
    /// Callers joining it must not restart its subsequently accepted worker.
    pub fn retry_failed(&self) -> Result<bool, String> {
        self.retry_startup(Admission::Activate)
    }

    fn retry_startup(&self, admission: Admission) -> Result<bool, String> {
        let shared_retry = if let Source::Shared(owner) = &self.source {
            owner.retry_startup(Admission::Observe)?
        } else {
            false
        };
        let mut control = self.cancellation.lock().expect("startup cancellation lock");
        if control.closed {
            return Err(REGISTRATION_CLOSED.into());
        }
        if control.retrying {
            return Ok(true);
        }
        if control.interrupted_wait
            && self
                .discovery
                .lock()
                .expect("discovery lock")
                .result
                .borrow()
                .as_ref()
                .is_none_or(Result::is_ok)
        {
            if admission == Admission::Observe {
                return Ok(false);
            }
            drop(control);
            self.start(Admission::Activate)?;
            return Ok(true);
        }
        if self.runtime.worker.is_configured() {
            return Ok(false);
        }
        if !self.runtime.worker.startup_finished() {
            return Ok(shared_retry);
        }
        if !control.discovery_retired() {
            return Err("runtime discovery retry requires confirmed preparation cleanup".into());
        }
        let _activation = self.runtime.worker.activate_session()?;
        if !self.runtime.worker.retry_failed_startup() {
            return Ok(shared_retry);
        }
        control.resolvers.clear();
        control.admission_cancelled = false;
        control.registration_closed = false;
        control.interrupted_wait = false;
        control.retrying = true;
        control.started = None;
        if matches!(self.source, Source::Discover(_)) {
            *self.discovery.lock().expect("discovery lock") = Discovery::new();
        }
        drop(control);
        self.start(Admission::Activate)?;
        Ok(true)
    }

    /// Publish the replacement's readiness even if its previous discovery
    /// subscription detached. Existing waiters retain the interrupted result.
    #[cfg(unix)]
    pub fn finish_control_restart(&self) {
        let mut control = self.cancellation.lock().expect("startup cancellation lock");
        let worker = &self.runtime.worker;
        if control.interrupted_wait {
            worker.retry_failed_startup();
            control.interrupted_wait = false;
        }
        worker.finish_startup(Ok(()));
    }

    pub async fn ready(&self) -> Result<Arc<Runtime>, String> {
        self.runtime.worker.ready().await?;
        Ok(self.runtime.clone())
    }

    pub fn runtime(&self) -> Arc<Runtime> {
        self.runtime.clone()
    }

    pub fn interrupted_wait(&self) -> bool {
        self.cancellation
            .lock()
            .expect("startup cancellation lock")
            .interrupted_wait
    }

    pub async fn cancel(&self, deadline: std::time::Instant) -> Result<(), String> {
        {
            let mut control = self.cancellation.lock().expect("startup cancellation lock");
            control.closed = true;
            if control.started.is_none() {
                control.admission_cancelled = true;
                if matches!(self.source, Source::Discover(_)) {
                    self.discovery
                        .lock()
                        .expect("discovery lock")
                        .finish(Err(REGISTRATION_CLOSED.into()));
                }
                self.runtime
                    .worker
                    .finish_startup(Err(REGISTRATION_CLOSED.into()));
                return Ok(());
            }
        }
        let discovery = self.discovery.lock().expect("discovery lock").clone();
        let owner = matches!(self.source, Source::Discover(_));
        if owner {
            discovery.subscribers.cancel()?;
        }
        if !self.runtime.worker.startup_finished() {
            self.runtime.worker.cancel_startup(deadline).await?;
        }
        if owner {
            // The last local waiter may already have detached. Keep the
            // physical discovery owner through its terminal receipt at EOF.
            let mut result = discovery.result.subscribe();
            let result = result
                .wait_for(Option::is_some)
                .await
                .expect("discovery owner is retained");
            if let Some(Err(error)) = result.as_ref() {
                self.finish_failed_discovery(error.clone())?;
            }
        }
        Ok(())
    }

    // The connection owns discovery even after the default session detaches.
    // A refusal or cancellation cannot excuse a missing retirement receipt.
    fn finish_failed_discovery(&self, error: String) -> Result<(), String> {
        let control = self.cancellation.lock().expect("startup cancellation lock");
        if !control.discovery_retired() {
            return Err(error);
        }
        let cancelled = if control.admission_cancelled || control.registration_closed {
            // A close failure appended to the refusal must survive.
            error == REGISTRATION_CLOSED
        } else {
            control.resolvers.last().is_some_and(|resolver| {
                resolver.terminal_report().is_some_and(|report| {
                    report.confirmed
                        && report.control
                            == Some(crate::resolver::ResolverControlOutcome::Cancelled)
                        && report.result == Err(error.clone())
                })
            })
        };
        if cancelled { Ok(()) } else { Err(error) }
    }

    // Session readiness can report a local failure, a detached wait or a copy
    // of the discovery failure already handled by the connection at EOF.
    pub fn finish_failed_preparation(&self, error: String) -> Result<(), String> {
        let control = self.cancellation.lock().expect("startup cancellation lock");
        if (control.interrupted_wait
            && (error == "worker startup interrupted" || error == REGISTRATION_CLOSED))
            || (control.admission_cancelled && error == REGISTRATION_CLOSED)
            || control.started.as_ref().is_some_and(|attempt| {
                attempt
                    .result
                    .borrow()
                    .as_ref()
                    .is_some_and(|result| result.as_ref().is_err_and(|shared| shared == &error))
            })
        {
            Ok(())
        } else {
            Err(error)
        }
    }
}

/// Observe peer closure without consuming queued MCP messages, even when the
/// protocol task is blocked writing its initialization response.
#[cfg(unix)]
fn observe_input<T>(
    input_closed: super::InputClosed,
    initialize: impl FnOnce() -> Result<T, String>,
) -> Result<T, String> {
    let mut input = MaybeUninit::<libc::stat>::uninit();
    // SAFETY: `input` points to writable storage for the descriptor's status.
    if unsafe { libc::fstat(libc::STDIN_FILENO, input.as_mut_ptr()) } != 0 {
        return Err(format!(
            "failed to inspect MCP input: {}",
            std::io::Error::last_os_error()
        ));
    }
    // SAFETY: successful fstat initialized the status.
    let kind = unsafe { input.assume_init() }.st_mode & libc::S_IFMT;
    if !matches!(kind, libc::S_IFIFO | libc::S_IFSOCK) {
        return initialize();
    }
    std::thread::scope(|scope| {
        let (completed, completion) = UnixStream::pair()
            .map_err(|error| format!("failed to create MCP startup completion pipe: {error}"))?;
        let queue = crate::input_watch::InputWatch::new(completion.as_raw_fd())?;
        let watcher = scope.spawn(|| {
            let result = queue.wait(completion);
            if result.is_err() {
                input_closed.close();
            }
        });
        let result = initialize();
        drop(completed);
        watcher.join().expect("MCP startup watcher did not panic");
        result
    })
}

#[cfg(not(unix))]
fn observe_input<T>(
    _input_closed: super::InputClosed,
    initialize: impl FnOnce() -> Result<T, String>,
) -> Result<T, String> {
    initialize()
}
