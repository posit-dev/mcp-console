use std::sync::Arc;
use std::time::Instant;

use super::environment::{PreparationIntent, PrepareResult};
use super::evaluation::{self, Evaluation, EvaluationWait};
use super::lifecycle::{self, WorkerGeneration};
use super::output::{self, Response, SendFailure, SendResponse};
use super::{
    Client, INTERRUPT_GRACE, IdleResponseSnapshot, Requirements, SendControl, SendRequest,
    WorkerState,
};

enum PreparedEvaluation {
    Started(Arc<Evaluation>, evaluation::WaitClaim),
    Failed(Response),
}

pub(super) fn send_response_from_wait(wait: EvaluationWait) -> SendResponse {
    match wait {
        EvaluationWait::Running(output) => SendResponse::Running(output),
        EvaluationWait::InputRequested(output) => SendResponse::InputRequested(output),
        EvaluationWait::ReplacementStarting(output) => SendResponse::ReplacementStarting(output),
        EvaluationWait::ReplacementReady(output) => SendResponse::ReplacementReady(output),
        EvaluationWait::Completed(output) => SendResponse::Completed(output),
        EvaluationWait::Reclaimed(output) | EvaluationWait::Restarted(output) => {
            SendResponse::Restarted(output)
        }
    }
}

impl Client {
    /// Aggregate polls collect undelivered output without repeating a dormant
    /// named session's cached discovery error. Targeted calls retain that error.
    pub(crate) async fn poll_active(&self, request: SendRequest) -> Result<Response, String> {
        if self.0.session_kind == super::SessionKind::Named
            && self.startup_finished()
            && !self.is_configured()
            && self.current_evaluation()?.is_none()
        {
            let mut output = self.0.output.take();
            if output.has_pending_output() {
                output.recover_to(self.0.output.clone());
            }
            return Ok(output::render_response(SendResponse::Stopped(output)));
        }
        self.send(request, false).await
    }

    /// Interprets preparation, control, evaluation, stdin, and polling for the session.
    pub(crate) async fn send(
        &self,
        request: SendRequest,
        initial_restart: bool,
    ) -> Result<Response, String> {
        let replacing = matches!(request.control, Some(SendControl::Restart));
        let generation = self.status_generation();
        let mut response = self.send_observed(request, initial_restart).await?;
        response.observe_phase(self.status_source(if replacing {
            self.status_generation()
        } else {
            generation
        }));
        Ok(response)
    }

    async fn send_observed(
        &self,
        request: SendRequest,
        initial_restart: bool,
    ) -> Result<Response, String> {
        let starting = !self.startup_finished();
        let ordinary = request.control.is_none()
            && (request.requirements.is_none() || (starting && request.cell.is_some()));
        let early_interrupt = starting
            && matches!(request.control, Some(SendControl::Interrupt))
            && request.cell.is_none()
            && request.requirements.is_none();
        // Ordinary sends can reserve an early cell. A configured restart can
        // retire a blocked launch. Other controls and preparation need discovery.
        let can_restart = matches!(request.control, Some(SendControl::Restart))
            && !initial_restart
            && request.requirements.is_none()
            && self.is_configured();
        if !ordinary && !early_interrupt && !can_restart {
            if starting && let Some(response) = self.startup_response(&request)? {
                return Ok(response);
            }
            let ready = if request.control.is_none() && request.cell.is_none() {
                // Standalone preparation has no observation deadline.
                self.ready().await
            } else {
                let remaining = request.deadline.saturating_duration_since(Instant::now());
                let Ok(ready) = tokio::time::timeout(remaining, self.ready()).await else {
                    let mut response = output::render_response(self.startup_progress()?);
                    if request.cell.is_some() {
                        response.push_tool_error(
                            "startup is pending; control was not applied and cell was not run",
                        );
                    }
                    return Ok(response);
                };
                ready
            };
            if let Err(error) = ready {
                return Ok(self.startup_failure_response(error));
            }
        }

        // Resolve the current owner's result before accepting any part of this
        // call. Polls of an early cell keep using its ordinary delivery claim.
        if let Some(response) = self.startup_response(&request)? {
            return Ok(response);
        }
        if self.is_configured()
            && let Some(cell) = &request.cell
        {
            self.validate_cell(cell)?;
        }
        // A code-free restart joining a discovery retry observes that attempt.
        // Like any poll, it routes input through the accepted cell if present.
        if ordinary || (initial_restart && request.cell.is_none() && request.requirements.is_none())
        {
            request.validate(true)?;
            return Ok(match self.send_inner(request).await {
                Ok(response) => output::render_response(response),
                Err(failure) => {
                    let mut response = Response::default();
                    response.push_failure(failure);
                    response
                }
            });
        }
        if early_interrupt {
            let startup_stdin = request
                .stdin
                .clone()
                .filter(|input| !input.is_empty())
                .map(|input| self.admit().map(|generation| (generation, input)))
                .transpose()?;
            let client = self.clone();
            tokio::task::spawn_blocking(move || client.interrupt_standalone_blocking())
                .await
                .map_err(|error| format!("startup interrupt task failed: {error}"))??;
            if let Some((generation, input)) = startup_stdin {
                #[cfg(any(unix, windows))]
                self.queue_startup_stdin(&generation, input)?;
            }
            tokio::time::sleep(INTERRUPT_GRACE).await;
            if let Some(active) = self.current_evaluation()? {
                let Some(claim) = active.evaluation.claim_for_interrupt()? else {
                    return Ok(output::render_response(SendResponse::Running(
                        active.evaluation.unobserved_progress(),
                    )));
                };
                return Ok(output::render_response(send_response_from_wait(
                    active
                        .evaluation
                        .wait(
                            claim,
                            request.deadline.saturating_duration_since(Instant::now()),
                        )
                        .await?,
                )));
            }
            return Ok(output::render_response(self.startup_progress()?));
        }
        if let Some(requirements) = &request.requirements {
            self.validate_requirements(requirements)?;
        }
        request.validate(
            self.0.r_resolution == crate::settings::Resolution::Disabled
                || self.0.dynamic_resolution
                || self.0.python_preparation,
        )?;
        if let Some(control) = request.control {
            return self
                .send_controlled(control, request, initial_restart)
                .await;
        }
        let SendRequest {
            cell,
            stdin,
            requirements,
            control: _,
            deadline,
            transcript,
            call_id,
        } = request;
        let requirements = requirements.expect("ordinary sends were admitted before readiness");
        if let Some(cell) = cell {
            return Ok(self
                .send_with_requirements(cell, stdin, requirements, deadline, transcript, call_id)
                .await);
        }
        let notice = match self.prepare(requirements).await? {
            PrepareResult::Prepared => "prepared",
            PrepareResult::RestartRequired => "restart required",
            PrepareResult::Failed { response, .. }
            | PrepareResult::WorkerStopped { response, .. } => {
                return Ok(response);
            }
        };
        let mut response = Response::default();
        response.push_notice(notice);
        Ok(response)
    }

    async fn send_with_requirements(
        &self,
        cell: crate::cell::Cell,
        stdin: Option<String>,
        requirements: Requirements,
        deadline: Instant,
        transcript: crate::transcript::Transcript,
        call_id: Option<u64>,
    ) -> Response {
        let activation = match self.activate_session() {
            Ok(activation) => activation,
            Err(error) => return output::direct_failure(error),
        };
        let client = self.clone();
        let admission = tokio::task::spawn_blocking(move || {
            let _activation = activation;
            client.prepare_and_start_evaluation(cell, stdin, requirements, transcript, call_id)
        })
        .await;
        let admission = match admission {
            Ok(Ok(admission)) => admission,
            Ok(Err(error)) => return output::direct_failure(error),
            Err(error) => {
                return output::direct_failure(format!(
                    "requirement preparation task failed: {error}"
                ));
            }
        };
        let (evaluation, wait_claim) = match admission {
            PreparedEvaluation::Started(evaluation, wait_claim) => (evaluation, wait_claim),
            PreparedEvaluation::Failed(response) => return response,
        };
        let response = match evaluation
            .wait(
                wait_claim,
                deadline.saturating_duration_since(Instant::now()),
            )
            .await
        {
            Ok(wait) => send_response_from_wait(wait),
            Err(error) => return output::direct_failure(error),
        };
        output::render_response(response)
    }

    fn prepare_and_start_evaluation(
        &self,
        cell: crate::cell::Cell,
        stdin: Option<String>,
        requirements: Requirements,
        transcript: crate::transcript::Transcript,
        call_id: Option<u64>,
    ) -> Result<PreparedEvaluation, String> {
        let _operation = self.admit_operation()?;
        let generation = self.admit()?;
        let preparation = match self.admit_preparation() {
            Ok(preparation) => preparation,
            Err(error) => {
                let mut response = Response::default();
                response.push_tool_error(error);
                return Ok(PreparedEvaluation::Failed(response));
            }
        };
        let prepared = match self.prepare_admitted(
            requirements,
            &generation,
            &preparation,
            PreparationIntent::BeforeEvaluation,
        ) {
            Ok(prepared) => prepared,
            Err(error) => {
                let mut response = Response::default();
                response.push_tool_error(error);
                return Ok(PreparedEvaluation::Failed(response));
            }
        };
        let result = match prepared {
            PrepareResult::Prepared => {
                let (evaluation, wait_claim) =
                    self.start_evaluation(cell, stdin, generation, transcript, call_id)?;
                PreparedEvaluation::Started(evaluation, wait_claim)
            }
            PrepareResult::RestartRequired => {
                let mut response = self.0.output.take();
                response.push_tool_error("requirements require session restart; cell was not run");
                self.recover_failed_evaluation(response)
            }
            PrepareResult::Failed { response, .. }
            | PrepareResult::WorkerStopped { response, .. } => {
                self.recover_failed_evaluation(response)
            }
        };
        drop(preparation);
        Ok(result)
    }

    fn recover_failed_evaluation(&self, mut response: Response) -> PreparedEvaluation {
        response.recover_to(self.0.output.clone());
        PreparedEvaluation::Failed(response)
    }

    async fn claim_current_evaluation(
        &self,
        generation: &WorkerGeneration,
        deadline: Instant,
    ) -> Result<Option<(Arc<Evaluation>, evaluation::WaitClaim)>, String> {
        // An accepted early cell may own preparation's write lock. Observe its
        // delivery without reserving preparation, then recheck the active slot
        // if another call delivered the terminal result while this poll waited.
        while let Some(active) = self.current_evaluation()? {
            self.ensure_ordinary_generation(generation)?;
            if !active.evaluation.admission.generation.is(generation) {
                return Err("session restarted before the operation began".into());
            }
            if let Some(claim) = active.evaluation.claim_after_delivery(deadline).await? {
                return Ok(Some((active.evaluation, claim)));
            }
        }
        Ok(None)
    }

    async fn send_inner(&self, request: SendRequest) -> Result<SendResponse, SendFailure> {
        let memory_retirements = self
            .0
            .memory_retirements
            .load(std::sync::atomic::Ordering::Acquire);
        let SendRequest {
            cell,
            stdin,
            requirements: initial_requirements,
            deadline,
            transcript,
            call_id,
            ..
        } = request;
        let mut operation = Some(self.admit_operation()?);
        let generation = self.admit()?;
        let mut preparation = None;
        let (evaluation, wait_claim) = match cell {
            Some(cell) => {
                preparation = Some(self.admit_send()?);
                let mut prelude = None;
                self.start_evaluation_admitted(
                    cell,
                    stdin,
                    generation,
                    transcript,
                    call_id,
                    None,
                    &mut prelude,
                    initial_requirements,
                )?
            }
            None => match self.claim_current_evaluation(&generation, deadline).await? {
                Some((evaluation, wait_claim)) => {
                    if let Some(stdin) = stdin {
                        evaluation.submit_stdin(stdin)?;
                    }
                    (evaluation, wait_claim)
                }
                None => {
                    preparation = Some(self.admit_send()?);
                    self.ensure_ordinary_generation(&generation)?;
                    let mut startup = self.startup_result();
                    let mut stdin = stdin;
                    #[cfg(any(unix, windows))]
                    if !self.startup_finished()
                        && let Some(input) = stdin.take()
                    {
                        self.queue_startup_stdin(&generation, input)?;
                    }
                    // Waiting for shared startup is observation, not a
                    // reservation against its accepted cell's preparation.
                    if !self.startup_finished() {
                        drop(preparation.take());
                        drop(operation.take());
                    }
                    loop {
                        if let Some((evaluation, claim)) =
                            self.claim_current_evaluation(&generation, deadline).await?
                        {
                            drop(preparation.take());
                            drop(operation.take());
                            return Ok(send_response_from_wait(
                                evaluation
                                    .wait(claim, deadline.saturating_duration_since(Instant::now()))
                                    .await?,
                            ));
                        }
                        if let Some(result) = startup.borrow_and_update().as_ref() {
                            if let Err(error) = result {
                                return Ok(SendResponse::Failed(
                                    self.startup_failure_response(error.clone()),
                                ));
                            }
                            break;
                        }
                        if tokio::time::timeout(
                            deadline.saturating_duration_since(Instant::now()),
                            startup.changed(),
                        )
                        .await
                        .is_err()
                        {
                            return Ok(self.startup_progress()?);
                        }
                    }
                    if let Some(failure) = self.operation()?.take_startup_failure(self)? {
                        return Ok(SendResponse::Failed(failure));
                    }
                    if let Some(stdin) = stdin
                        && let Err(failure) = self
                            .write_idle_stdin(memory_retirements, stdin, generation.clone())
                            .await
                    {
                        match self.generation_status(&generation)? {
                            lifecycle::GenerationStatus::CurrentReady => {
                                let active = self.operation()?;
                                if active.cell().is_some() {
                                    return Err(failure);
                                }
                                // A later cell must capture this failure in its
                                // idle prelude when it is admitted.
                                self.0.output.push_failure(failure);
                            }
                            lifecycle::GenerationStatus::CurrentClosing
                            | lifecycle::GenerationStatus::Changed => {
                                return Err(failure);
                            }
                        }
                    }
                    return self.take_idle_response(&generation);
                }
            },
        };
        drop(preparation);
        drop(operation);

        Ok(send_response_from_wait(
            evaluation
                .wait(
                    wait_claim,
                    deadline.saturating_duration_since(Instant::now()),
                )
                .await?,
        ))
    }

    fn startup_response(&self, request: &SendRequest) -> Result<Option<Response>, String> {
        let mut operation = self.operation()?;
        if let Some(active) = operation.cell()
            && active.evaluation.startup_failed()
        {
            if request.control.is_some() {
                return active.evaluation.collect_startup_failure().map(Some);
            }
            if request.cell.is_some() {
                return Err(active.evaluation.reject_new_cell_message().into());
            }
            if request.requirements.is_some() {
                return Err(active.evaluation.reject_preparation_message().into());
            }
        }
        operation.take_startup_failure(self)
    }

    fn startup_progress(&self) -> Result<SendResponse, String> {
        let mut operation = self.operation()?;
        if let Some(failure) = operation.take_startup_failure(self)? {
            return Ok(SendResponse::Failed(failure));
        }
        let output = if operation.cell().is_none() && self.admit().is_ok() {
            self.0.output.take()
        } else {
            Response::default()
        };
        Ok(if output.is_error() {
            SendResponse::Failed(output)
        } else {
            SendResponse::ReplacementStarting(output)
        })
    }

    pub(super) fn retire_idle_failure(
        &self,
        worker: &mut WorkerState,
        generation: &WorkerGeneration,
        message: String,
    ) {
        let mut failure = SendFailure::from(message);
        match self.stop_failed_worker(worker, generation) {
            Ok(lifecycle::FailedWorkerStop::Stopped(outcome)) => {
                failure = failure.worker_outcome(outcome).worker_stopped();
            }
            Ok(lifecycle::FailedWorkerStop::RestartOwnsWorker) => {
                // A restart which still has a running worker will collect
                // its memory diagnostic when it joins that launch.
                #[cfg(any(unix, windows))]
                if let WorkerState::Running(running) = worker
                    && running.shutdown_handle().memory_failure().is_some()
                {
                    return;
                }
            }
            Err(stop_error) => {
                failure = stop_error.attach_to(failure);
            }
        }
        self.0.output.push_failure(failure);
    }

    /// Drains through an idle-response cut while this call owns the generation,
    /// retaining delivery ownership even without an active evaluation.
    pub(super) fn take_idle_response(
        &self,
        generation: &WorkerGeneration,
    ) -> Result<SendResponse, SendFailure> {
        let mut operation = self.operation()?;
        if operation.cell().is_some() {
            return Err("worker started evaluating before idle output was collected"
                .to_string()
                .into());
        }
        self.ensure_generation(generation)?;
        if let Some(failure) = operation.take_startup_failure(self)? {
            return Ok(SendResponse::Failed(failure));
        }
        drop(operation);

        let mut worker = self
            .0
            .worker
            .lock()
            .map_err(|_| "worker lock poisoned".to_string())?;
        self.ensure_generation(generation)?;
        let snapshot = match &mut *worker {
            WorkerState::Running(running) => running.idle_response_snapshot(&self.0.output)?,
            WorkerState::Initial | WorkerState::Stopped => IdleResponseSnapshot {
                cut: self.0.output.cut(),
                failure: None,
                input_requested: false,
            },
        };
        if let Some(message) = snapshot.failure {
            self.retire_idle_failure(&mut worker, generation, message);
            let mut output = self.0.output.take();
            output.recover_to(self.0.output.clone());
            return Ok(SendResponse::Failed(output));
        }
        let stopped = matches!(*worker, WorkerState::Initial | WorkerState::Stopped)
            && self.0.session_kind == super::SessionKind::Named;
        drop(worker);
        let mut output = self.0.output.drain_through(snapshot.cut);
        // An empty stopped observation has no payload to recover. Its synthetic
        // banner must not become pending output after cancellation.
        if !stopped || output.has_pending_output() {
            output.recover_to(self.0.output.clone());
        }
        Ok(if snapshot.input_requested {
            SendResponse::InputRequested(output)
        } else if stopped {
            SendResponse::Stopped(output)
        } else {
            SendResponse::Idle(output)
        })
    }

    pub(super) fn validate_cell(&self, cell: &crate::cell::Cell) -> Result<(), String> {
        self.validate_initial_cell(cell.language, None)
    }

    pub(super) fn validate_initial_cell(
        &self,
        language: crate::cell::Language,
        requirements: Option<&Requirements>,
    ) -> Result<(), String> {
        if self.0.python_only && matches!(language, crate::cell::Language::R) {
            return Err("R cells are unavailable in Python sessions without R".into());
        }
        if let Some(requirements) = requirements {
            self.validate_requirements(requirements)?;
        }
        Ok(())
    }

    pub(super) fn prepare_cell_requirements(
        &self,
        requirements: Requirements,
        generation: &WorkerGeneration,
    ) -> Result<(), SendFailure> {
        // This accepted cell owns its preparation. Admission's short read
        // reservation must settle before its background owner can begin.
        let preparation = self.0.preparation.blocking_write();
        match self.prepare_admitted(
            requirements,
            generation,
            &preparation,
            PreparationIntent::StartupEvaluation,
        )? {
            PrepareResult::Prepared => Ok(()),
            PrepareResult::RestartRequired => {
                Err("requirements require session restart; cell was not run"
                    .to_string()
                    .into())
            }
            PrepareResult::Failed { mut response, .. }
            | PrepareResult::WorkerStopped { mut response, .. } => {
                response.recover_to(self.0.output.clone());
                Err("requirements were not prepared; cell was not run"
                    .to_string()
                    .into())
            }
        }
    }

    pub(super) fn validate_requirements(&self, requirements: &Requirements) -> Result<(), String> {
        if self.0.python_only {
            if !self.0.python_preparation {
                if !requirements.duckdb.is_empty() {
                    return Err("DuckDB extension preparation is unavailable with a user-selected Python environment; install extensions before starting the session".into());
                }
                return Err(crate::local_runtime::PREPARATION_DISABLED.into());
            }
            if !requirements.r.is_empty() {
                return Err("R requirements are unavailable in Python sessions without R".into());
            }
        }
        if self.0.r_resolution != crate::settings::Resolution::Disabled
            && !self.0.dynamic_resolution
            && !self.0.python_preparation
        {
            return Err(crate::local_runtime::RESOLUTION_UNAVAILABLE.into());
        }
        Ok(())
    }
}
