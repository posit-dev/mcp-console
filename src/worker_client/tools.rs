//! Routing belongs to the server. A worker can request a registered name, but
//! cannot choose its integrator, its public call ID, or the evaluation ID.

use std::collections::{BTreeMap, VecDeque};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};

use tokio::sync::{Notify, OwnedSemaphorePermit, Semaphore, oneshot};

use super::platform::RelayCommandSender;
use super::{Client, LifecycleControl, WorkerGeneration};
use crate::relay_protocol::RelayCommand;
use crate::worker_protocol::{
    ToolCall, ToolCommand, ToolDefinition, ToolError, ToolEvent, ToolResult,
};

#[derive(serde::Serialize)]
#[serde(tag = "event", rename_all = "snake_case")]
pub(crate) enum Notice {
    ToolCall {
        call_id: String,
        evaluation_id: u64,
        #[serde(flatten)]
        call: ToolCall,
    },
    ToolCancel {
        call_id: String,
    },
}

const MAX_PENDING_CALLS: usize = 64;

// Socket order is observable. In particular a removal reply must follow
// every call to the withdrawn registration, even behind a blocked write.
pub(crate) enum Outbound {
    Event(Notice),
    Reply {
        response: serde_json::Value,
        _slot: OwnedSemaphorePermit,
    },
}

#[derive(Default)]
struct Outbox {
    ready: Notify,
    queue: Mutex<VecDeque<Outbound>>,
}

impl Outbox {
    fn push(&self, frame: Outbound) {
        self.queue.lock().expect("tool outbox").push_back(frame);
        self.ready.notify_one();
    }

    fn queued(queue: &VecDeque<Outbound>, id: &str) -> Option<usize> {
        queue.iter().position(|frame| {
            matches!(
                frame, Outbound::Event(Notice::ToolCall { call_id, .. }) if call_id == id
            )
        })
    }
}

type Owner = Arc<Outbox>;
type Receipt = oneshot::Sender<Result<(), ToolError>>;

struct Registration {
    owner: Owner,
    definition: ToolDefinition,
}

struct Call {
    owner: Owner,
    id: String,
}

enum OnReceipt {
    RevertOnFailure(Option<Registration>),
    RemoveOnSuccess,
}

#[derive(Default)]
pub(super) struct Registry {
    // Automatic recovery can retain the session generation. Every retirement
    // replaces this identity, while attaching the first worker preserves it.
    identity: Arc<()>,
    commands: Option<RelayCommandSender>,
    names: BTreeMap<String, Registration>,
    changes: BTreeMap<u64, (String, OnReceipt, Receipt)>,
    calls: BTreeMap<u64, Call>,
}

/// Pins a registration command to the catalog at control-socket receipt.
pub(crate) struct Target {
    client: Client,
    generation: WorkerGeneration,
    registry: Arc<()>,
}

#[derive(serde::Deserialize)]
#[serde(tag = "op", deny_unknown_fields)]
pub(crate) enum Change {
    #[serde(rename = "add_tool")]
    Add { description: String },
    #[serde(rename = "update_tool")]
    Update { description: String },
    #[serde(
        rename = "remove_tool",
        deserialize_with = "crate::worker_protocol::deserialize_payload_free"
    )]
    Remove,
}

pub(crate) struct Provider {
    client: Client,
    owner: Owner,
    replies: Arc<Semaphore>,
    pub(crate) disconnect_error: ToolError,
}

impl Provider {
    pub(crate) fn new(target: &Target) -> Self {
        Self {
            client: target.client.clone(),
            owner: Owner::default(),
            replies: Arc::new(Semaphore::new(16)),
            disconnect_error: ToolError::disconnected(),
        }
    }

    fn lifecycle(&self) -> MutexGuard<'_, LifecycleControl> {
        self.client
            .0
            .lifecycle
            .lock()
            .expect("worker lifecycle lock")
    }

    pub(crate) async fn queue_reply(&self, response: serde_json::Value) {
        // Only the input task waits for space. Calls have their own limit,
        // and a cancellation either removes a queued call or replaces one
        // already sent. The dispatcher never waits for socket I/O.
        let slot = self
            .replies
            .clone()
            .acquire_owned()
            .await
            .expect("reply slots");
        self.owner.push(Outbound::Reply {
            response,
            _slot: slot,
        });
    }

    pub(crate) async fn next_frame(&self) -> Outbound {
        loop {
            if let Some(frame) = self.owner.queue.lock().expect("tool outbox").pop_front() {
                return frame;
            }
            self.owner.ready.notified().await;
        }
    }

    pub(crate) async fn change(
        &self,
        target: Target,
        name: String,
        change: Change,
        metadata_json: Option<String>,
    ) -> Result<(), ToolError> {
        let receipt = {
            let mut lifecycle = self.lifecycle();
            if !Arc::ptr_eq(&lifecycle.tools.identity, &target.registry) {
                return Err(ToolError::new(
                    "worker_changed",
                    "Worker replaced before tool change",
                ));
            }
            lifecycle
                .ensure_generation(&target.generation)
                .map_err(|reason| ToolError::new("busy", reason))?;
            lifecycle
                .tools
                .change(&self.owner, name, change, metadata_json)?
        };
        if let Some(receipt) = receipt {
            receipt
                .await
                .map_err(|_| ToolError::new("disconnected", "Worker stopped"))??;
        }
        Ok(())
    }

    pub(crate) fn answer(&self, id: &str, result: ToolResult) {
        let mut lifecycle = self.lifecycle();
        let tools = &mut lifecycle.tools;
        // Late and duplicate results have no owner. In particular a new worker
        // can reuse a private call number, but never an integrator call ID.
        if let Some((&call_id, _)) = tools
            .calls
            .iter()
            .find(|(_, call)| call.id == id && Arc::ptr_eq(&call.owner, &self.owner))
            && Outbox::queued(&self.owner.queue.lock().expect("tool outbox"), id).is_none()
        {
            tools.calls.remove(&call_id);
            let _ = tools.send(ToolCommand::Result { call_id, result });
        }
    }
}

impl Drop for Provider {
    fn drop(&mut self) {
        let mut lifecycle = self.lifecycle();
        let tools = &mut lifecycle.tools;
        // Withdraw lookup before waking callers, including calls to a name
        // that the integrator has since removed or reused.
        let names = tools
            .names
            .extract_if(.., |_, tool| Arc::ptr_eq(&tool.owner, &self.owner))
            .map(|(name, _)| name)
            .collect::<Vec<_>>();
        if tools.commands.is_some() {
            for name in names {
                let _ = tools.send(ToolCommand::Set {
                    request_id: None,
                    name,
                    definition: None,
                });
            }
            let calls = tools
                .calls
                .extract_if(.., |_, call| Arc::ptr_eq(&call.owner, &self.owner))
                .collect::<Vec<_>>();
            for (call_id, _) in calls {
                let _ = tools.send(ToolCommand::Result {
                    call_id,
                    result: ToolResult::Error(self.disconnect_error.clone()),
                });
            }
        }
    }
}

impl Registry {
    fn send(&self, command: ToolCommand) -> Result<(), String> {
        self.commands
            .as_ref()
            .expect("live tool connection")
            .send(RelayCommand::Tools { command })
    }

    // A named session can have a catalog before it has a worker. Enqueue it
    // once, after readiness and before dispatching the first ordinary cell.
    pub(super) fn attach(&mut self, commands: RelayCommandSender) -> Result<(), String> {
        self.commands = Some(commands);
        for (name, entry) in &self.names {
            self.send(ToolCommand::Set {
                request_id: None,
                name: name.clone(),
                definition: Some(entry.definition.clone()),
            })?;
        }
        Ok(())
    }

    fn change(
        &mut self,
        owner: &Owner,
        name: String,
        change: Change,
        metadata_json: Option<String>,
    ) -> Result<Option<oneshot::Receiver<Result<(), ToolError>>>, ToolError> {
        static NEXT_CHANGE: AtomicU64 = AtomicU64::new(1);
        let id = NEXT_CHANGE.fetch_add(1, Ordering::Relaxed);
        let current = self.names.get(&name);
        let definition = match change {
            Change::Add { .. } if current.is_some() => {
                return Err(ToolError::new(
                    "tool_exists",
                    format!("Tool {name} already exists"),
                ));
            }
            Change::Add { description } => Some(ToolDefinition {
                registration: id,
                description,
                metadata_json,
            }),
            _ if current.is_none_or(|tool| !Arc::ptr_eq(&tool.owner, owner)) => {
                return Err(ToolError::new(
                    "unknown_tool",
                    format!("No tool named {name}"),
                ));
            }
            Change::Update { description } => Some(ToolDefinition {
                registration: current.expect("existing tool").definition.registration,
                description,
                metadata_json,
            }),
            Change::Remove => None,
        };
        let receipt = if self.commands.is_some() {
            self.send(ToolCommand::Set {
                request_id: Some(id),
                name: name.clone(),
                definition: definition.clone(),
            })
            .map_err(|message| ToolError::new("disconnected", message))?;
            let (sender, receiver) = oneshot::channel();
            Some((sender, receiver))
        } else {
            None
        };
        let action = match definition {
            Some(definition) => {
                let previous = self.names.insert(
                    name.clone(),
                    Registration {
                        owner: owner.clone(),
                        definition,
                    },
                );
                OnReceipt::RevertOnFailure(previous)
            }
            // The worker publishes all accepted calls before its receipt.
            // Keep routing them to the original owner up to that point.
            None if receipt.is_some() => OnReceipt::RemoveOnSuccess,
            None => {
                self.names.remove(&name);
                return Ok(None);
            }
        };
        Ok(receipt.map(|(sender, receiver)| {
            self.changes.insert(id, (name, action, sender));
            receiver
        }))
    }

    fn owns(&self, commands: &RelayCommandSender) -> bool {
        self.commands
            .as_ref()
            .is_some_and(|current| current.same_connection(commands))
    }

    pub(super) fn interrupt_resolver_calls(&self) -> Result<(), String> {
        if self.commands.is_some() && (!self.names.is_empty() || !self.calls.is_empty()) {
            self.send(ToolCommand::CancelPending)?;
        }
        Ok(())
    }

    pub(super) fn retire(&mut self) {
        for call in std::mem::take(&mut self.calls).into_values() {
            call.cancel();
        }
        *self = Self::default();
    }
}

impl Call {
    fn cancel(self) {
        let mut queue = self.owner.queue.lock().expect("tool outbox");
        if let Some(index) = Outbox::queued(&queue, &self.id) {
            queue.remove(index);
        } else {
            queue.push_back(Outbound::Event(Notice::ToolCancel { call_id: self.id }));
            self.owner.ready.notify_one();
        }
    }
}

impl Client {
    pub(crate) fn tool_target(&self) -> Target {
        let lifecycle = self.0.lifecycle.lock().expect("worker lifecycle lock");
        Target {
            client: self.clone(),
            generation: lifecycle.generation.clone(),
            registry: lifecycle.tools.identity.clone(),
        }
    }

    fn tool_connection(
        &self,
        commands: &RelayCommandSender,
    ) -> Option<MutexGuard<'_, LifecycleControl>> {
        let lifecycle = self.0.lifecycle.lock().expect("worker lifecycle lock");
        lifecycle.tools.owns(commands).then_some(lifecycle)
    }

    pub(super) fn retire_tools(&self, commands: &RelayCommandSender) {
        if let Some(mut lifecycle) = self.tool_connection(commands) {
            lifecycle.tools.retire();
        }
    }

    pub(super) fn tool_event(
        &self,
        commands: &RelayCommandSender,
        event: ToolEvent,
        evaluation: Option<u64>,
    ) -> Result<(), String> {
        match event {
            ToolEvent::Changed { request_id, error } => {
                let Some(mut lifecycle) = self.tool_connection(commands) else {
                    return Ok(());
                };
                let tools = &mut lifecycle.tools;
                let (name, action, reply) = tools
                    .changes
                    .remove(&request_id)
                    .ok_or("worker acknowledged an unknown tool change")?;
                // A disconnected provider already withdrew its names. A new
                // owner may have claimed this one before the receipt arrived.
                if !reply.is_closed() {
                    match action {
                        OnReceipt::RemoveOnSuccess if error.is_none() => {
                            tools.names.remove(&name);
                        }
                        OnReceipt::RevertOnFailure(previous) if error.is_some() => {
                            tools.names.remove(&name);
                            if let Some(previous) = previous {
                                tools.names.insert(name, previous);
                            }
                        }
                        _ => {}
                    }
                }
                let _ = reply.send(error.map_or(Ok(()), Err));
            }
            ToolEvent::Call {
                call_id,
                request_json,
            } => {
                static NEXT_CALL: AtomicU64 = AtomicU64::new(1);
                let call = ToolCall::parse(&request_json)
                    .map_err(|error| format!("invalid worker tool call: {error}"))?;
                let Some(mut lifecycle) = self.tool_connection(commands) else {
                    return Ok(());
                };
                let tools = &mut lifecycle.tools;
                let evaluation =
                    evaluation.ok_or("worker requested a tool outside an evaluation")?;
                let Some(tool) = tools
                    .names
                    .get(&call.name)
                    .filter(|tool| tool.definition.registration == call.registration)
                else {
                    return tools.send(ToolCommand::Result {
                        call_id,
                        // Stale references fail locally. A valid call can lose
                        // its route in transit only when its owner disconnects.
                        result: ToolResult::Error(ToolError::disconnected()),
                    });
                };
                if tools.calls.len() >= MAX_PENDING_CALLS {
                    return tools.send(ToolCommand::Result {
                        call_id,
                        result: ToolResult::Error(ToolError::new(
                            "busy",
                            "Too many outstanding tool calls in this session",
                        )),
                    });
                }
                let id = format!("c{}", NEXT_CALL.fetch_add(1, Ordering::Relaxed));
                let event = Notice::ToolCall {
                    call_id: id.clone(),
                    evaluation_id: evaluation,
                    call,
                };
                let owner = tool.owner.clone();
                if tools
                    .calls
                    .insert(
                        call_id,
                        Call {
                            id,
                            owner: owner.clone(),
                        },
                    )
                    .is_some()
                {
                    return Err("worker reused a pending tool call ID".into());
                }
                owner.push(Outbound::Event(event));
            }
            ToolEvent::Cancel { call_id } => {
                if let Some(mut lifecycle) = self.tool_connection(commands)
                    && let Some(call) = lifecycle.tools.calls.remove(&call_id)
                {
                    call.cancel();
                }
            }
        }
        Ok(())
    }
}
