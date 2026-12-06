//! Share initial preparation attempts while the MCP connection owns cancellation.
#[cfg(unix)]
use std::mem::MaybeUninit;
#[cfg(unix)]
use std::os::fd::AsRawFd;
#[cfg(unix)]
use std::os::unix::net::UnixStream;
use std::sync::{Arc, Mutex};

const REGISTRATION_CLOSED: &str = "MCP connection closed during runtime preparation";

pub(super) struct Runtime {
    pub worker: crate::worker_client::Client,
    pub transcript: crate::transcript::Transcript,
}

pub(super) struct PreparedRuntime {
    pub configuration: crate::worker_client::ClientConfiguration,
    pub transcript: crate::transcript::Transcript,
}

struct Discovered {
    configuration: crate::worker_client::SessionConfiguration,
    transcript: crate::transcript::Transcript,
}

type Attempt = Arc<tokio::sync::watch::Sender<Option<Result<Arc<Discovered>, String>>>>;

fn new_attempt() -> Attempt {
    Arc::new(tokio::sync::watch::channel(None).0)
}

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
            discovery: Arc::new(Mutex::new(new_attempt())),
            source: Source::Discover(Arc::new(initialize)),
        }
    }

    pub fn start(&self, admission: Admission) -> Result<(), String> {
        if let Source::Shared(owner) = &self.source {
            owner.start(Admission::Activate)?;
        }
        let (activation, attempt, named_wait) = {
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
            // Readiness belongs to the previous attempt until the new attempt owns capacity.
            let activation = self.runtime.worker.activate_session()?;
            let named_wait = if matches!(self.source, Source::Shared(_)) {
                let worker = &self.runtime.worker;
                worker.reserve_worker_startup(&worker.admit()?)?
            } else {
                None
            };
            if control.interrupted_wait {
                self.runtime.worker.retry_failed_startup();
                control.interrupted_wait = false;
            } else if let Some(previous) = &control.started {
                // A restart elsewhere replaced a failed shared attempt. Existing
                // callers keep its result, and the next call joins the new attempt.
                let error = previous
                    .borrow()
                    .as_ref()
                    .and_then(|result| result.as_ref().err())
                    .cloned()
                    .expect("only failed discovery can be retried");
                self.runtime.worker.finish_startup(Err(error));
                self.runtime.worker.retry_failed_startup();
                control.resolvers.clear();
            }
            control.started = Some(attempt.clone());
            (activation, attempt, named_wait)
        };
        // Windows' reader can observe EOF before queued MCP input registers
        // this name. Finished sessions still drain through ShutdownReader.
        #[cfg(windows)]
        self.input_closed.cancel_startup_after_physical_eof();
        let startup = self.clone();
        tokio::spawn(async move {
            // Startup owns capacity before its blocking task can be scheduled.
            // Cancellation of the initiating call must not release that slot.
            let _activation = activation;
            let mut interrupted_wait = false;
            let result = match &startup.source {
                Source::Shared(_) => {
                    let mut result = attempt.subscribe();
                    let admission =
                        named_wait.expect("named session awaits discovery before launch");
                    let discovered = tokio::select! {
                        biased;
                        () = admission.interrupted() => {
                            interrupted_wait = true;
                            Err("worker startup interrupted".into())
                        },
                        result = result.wait_for(Option::is_some) => result
                            .expect("discovery owner is retained")
                            .as_ref().expect("completed discovery").clone(),
                    };
                    discovered.and_then(|discovered| {
                        let mut control = startup
                            .cancellation
                            .lock()
                            .expect("startup cancellation lock");
                        if control.closed {
                            control.admission_cancelled = true;
                            return Err(REGISTRATION_CLOSED.into());
                        }
                        let runtime = &startup.runtime;
                        runtime.transcript.configure(discovered.transcript.clone());
                        runtime.worker.configure(
                            discovered
                                .configuration
                                .resume(runtime.worker.diagnostics()),
                        );
                        Ok(())
                    })
                }
                Source::Discover(initialize) => {
                    let initialize = initialize.clone();
                    let owner = startup.clone();
                    let discovery = attempt.clone();
                    tokio::task::spawn_blocking(move || owner.discover(&*initialize, &discovery))
                        .await
                        .map_err(|error| format!("runtime preparation task failed: {error}"))
                        .and_then(|result| result)
                }
            };
            let recording = &startup.runtime.transcript;
            let worker = &startup.runtime.worker;
            // Recording belongs to the Console process, including later setup retries.
            if let Err(error) = &result
                && matches!(startup.source, Source::Discover(_))
            {
                let recorder = recording.clone();
                let message = error.clone();
                if let Err(error) = tokio::task::spawn_blocking(move || {
                    recorder.startup_failed(&message);
                })
                .await
                {
                    recording.disable(format!("startup recording task failed: {error}"));
                }
            }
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
            worker.finish_session_preparation(control.resolvers.iter().all(|resolver| {
                resolver.cleanup_confirmed() && (result.is_ok() || resolver.retirement_confirmed())
            }));
            control.interrupted_wait = interrupted_wait;
            worker.finish_startup(result.clone());
            if matches!(startup.source, Source::Discover(_))
                && let Err(error) = result
                && attempt.borrow().is_none()
            {
                attempt.send_replace(Some(Err(error)));
            }
            control.retrying = false;
        });
        Ok(())
    }

    fn discover(&self, initialize: &Initializer, attempt: &Attempt) -> Result<(), String> {
        observe_input(self.input_closed.clone(), || {
            let worker = &self.runtime.worker;
            let (generation, startup) = {
                let mut control = self.cancellation.lock().expect("startup cancellation lock");
                // A connection closed before admission has no resolver cancellation receipt.
                if control.closed {
                    control.admission_cancelled = true;
                    return Err(REGISTRATION_CLOSED.into());
                }
                let generation = worker.admit()?;
                let startup = worker.reserve_worker_startup(&generation)?;
                (generation, startup)
            };
            let started = |resolver: crate::resolver::ResolverStopHandle| {
                let mut control = self.cancellation.lock().expect("startup cancellation lock");
                // Retain every peer's retirement evidence, even for a refused stage.
                control.resolvers.push(resolver.clone());
                if control.closed {
                    control.registration_closed = true;
                    return Err(REGISTRATION_CLOSED.into());
                }
                worker.register_resolver_stop_handle(&generation, resolver)
            };
            let mut prepared = initialize(&started, worker.diagnostics())?;
            let configuration = prepared
                .configuration
                .session_configuration(worker.diagnostics(), &started)?;
            worker.clear_resolver_stop_handle(&generation)?;
            // Record the metadata before configuring the worker admits early controls.
            self.runtime
                .transcript
                .configure(prepared.transcript.clone());
            worker.configure(prepared.configuration);
            attempt.send_replace(Some(Ok(Arc::new(Discovered {
                configuration,
                transcript: prepared.transcript,
            }))));
            if self.prelaunch {
                worker.prelaunch(&generation);
            }
            drop(startup);
            Ok(())
        })
    }

    /// Failed initial setup is retried under the connection's existing owner.
    /// Callers joining it must not restart its subsequently accepted worker.
    pub fn retry_failed(&self) -> Result<bool, String> {
        let shared_retry = if let Source::Shared(owner) = &self.source {
            owner.retry_failed()?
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
        if self.runtime.worker.is_configured() {
            return Ok(false);
        }
        if !self.runtime.worker.startup_finished() {
            return Ok(shared_retry);
        }
        if control
            .resolvers
            .iter()
            .any(|resolver| !resolver.cleanup_confirmed() || !resolver.retirement_confirmed())
        {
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
            *self.discovery.lock().expect("discovery lock") = new_attempt();
        }
        drop(control);
        self.start(Admission::Activate)?;
        Ok(true)
    }

    pub async fn ready(&self) -> Result<Arc<Runtime>, String> {
        self.runtime.worker.ready().await?;
        Ok(self.runtime.clone())
    }

    pub fn runtime(&self) -> Arc<Runtime> {
        self.runtime.clone()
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
                        .send_replace(Some(Err(REGISTRATION_CLOSED.into())));
                }
                self.runtime
                    .worker
                    .finish_startup(Err(REGISTRATION_CLOSED.into()));
                return Ok(());
            }
            if self.runtime.worker.startup_finished() {
                return Ok(());
            }
        }
        self.runtime.worker.cancel_startup(deadline).await
    }

    pub fn finish_failed_preparation(&self, error: String) -> Result<(), String> {
        // A failed initializer has no installed configuration to own shutdown. Suppress only
        // connection refusal before admission or resolver cancellation with confirmed
        // cleanup. Completed setup errors must survive even without a resolver handle.
        let control = self.cancellation.lock().expect("startup cancellation lock");
        // Shared discovery failures are reported and retired by the default owner.
        if matches!(self.source, Source::Shared(_))
            && (control.interrupted_wait
                || control.started.as_ref().is_some_and(|attempt| {
                    attempt
                        .borrow()
                        .as_ref()
                        .is_some_and(|result| result.as_ref().is_err_and(|shared| shared == &error))
                }))
        {
            return Ok(());
        }
        if control.closed
            && ((control.admission_cancelled && error == REGISTRATION_CLOSED)
                || (control.resolvers.iter().all(|resolver| {
                    resolver.cleanup_confirmed() && resolver.retirement_confirmed()
                }) && control.resolvers.last().is_some_and(|resolver| {
                    // A close/retirement failure appended by the initializer is
                    // independent of the registration refusal and must survive.
                    if control.registration_closed {
                        error == REGISTRATION_CLOSED
                    } else {
                        resolver.terminal_report().is_some_and(|report| {
                            report.confirmed
                                && report.control
                                    == Some(crate::resolver::ResolverControlOutcome::Cancelled)
                                && report.result == Err(error.clone())
                        })
                    }
                })))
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
