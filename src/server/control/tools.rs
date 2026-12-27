use serde::Deserialize;
use serde_json::value::RawValue;
use serde_json::{Value, json};
use tokio::sync::{mpsc, watch};

use super::{ConsoleServer, default_session, failure};
use crate::server::sessions::Sessions;
use crate::transcript::{ProtocolMessage, Transcript};
use crate::worker_client::tools::{Change, Notice, Outbound, Provider, Target};
use crate::worker_protocol::{ToolError, ToolResult};

pub(super) struct Connection {
    session: String,
    pub(super) tools: Provider,
}

pub(super) enum Frame {
    Control(super::Request),
    Command(Command, Target),
    Result { id: String, result: ToolResult },
    Rejected(Value),
}

#[derive(Deserialize)]
struct Header {
    op: Option<String>,
    event: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Reply {
    event: String,
    call_id: String,
    #[serde(default, deserialize_with = "json_text")]
    value: Option<String>,
    #[serde(default, deserialize_with = "json_text")]
    error: Option<String>,
}

impl Frame {
    fn invalid(error: serde_json::Error) -> Self {
        Self::Rejected(failure(Value::Null, "invalid_request", error.to_string()))
    }

    pub(super) fn parse(bytes: &[u8], sessions: &Sessions) -> (Self, ProtocolMessage) {
        // Route by the envelope alone. Decode the original bytes with the
        // selected schema so duplicate fields never pick a caller or command.
        let parsed = match serde_json::from_slice::<Header>(bytes) {
            Ok(Header {
                event: Some(event), ..
            }) if event == "tool_result" => {
                return match serde_json::from_slice::<Reply>(bytes) {
                    Ok(reply) => reply.into_frame(),
                    Err(error) => (
                        Self::invalid(error),
                        json!({"event":"invalid_tool_result"}).into(),
                    ),
                };
            }
            Ok(Header { op: Some(op), .. })
                if matches!(op.as_str(), "add_tool" | "update_tool" | "remove_tool") =>
            {
                // A slow peer can leave commands queued across a restart.
                // Select the catalog before recording receipt or waiting for space.
                serde_json::from_slice::<Command>(bytes).map(|command| {
                    match sessions.select(&command.session, false) {
                        Ok(startup) => {
                            Self::Command(command, startup.runtime().worker.tool_target())
                        }
                        Err(reason) => {
                            Self::Rejected(failure(json!(command.id), "unknown_session", reason))
                        }
                    }
                })
            }
            _ => serde_json::from_slice(bytes).map(Self::Control),
        };
        match parsed {
            // Only validated requests may be recorded in full. In particular,
            // never fall back to raw bytes for a malformed tool result.
            Ok(frame) => (
                frame,
                ProtocolMessage::Raw(
                    serde_json::from_slice(bytes).expect("validated control frame"),
                ),
            ),
            Err(error) => (
                Self::invalid(error),
                json!({"error":"invalid_request"}).into(),
            ),
        }
    }
}

impl Reply {
    fn into_frame(self) -> (Frame, ProtocolMessage) {
        let id = self.call_id;
        let receipt = json!({"event": self.event, "call_id": id});
        let result = match (self.value, self.error) {
            (Some(value), None) => ToolResult::Value(value),
            // Serde also decodes structs from positional arrays.
            (None, Some(error)) if error.starts_with('{') => ToolResult::Error(
                serde_json::from_str(&error)
                    .unwrap_or_else(|reason| ToolError::new("invalid_result", reason.to_string())),
            ),
            (None, Some(_)) => ToolResult::Error(ToolError::new(
                "invalid_result",
                "Expected an error object with code and message",
            )),
            _ => ToolResult::Error(ToolError::new(
                "invalid_result",
                "Expected exactly one of value and error",
            )),
        };
        (Frame::Result { id, result }, receipt.into())
    }
}

#[derive(Deserialize)]
pub(super) struct Command {
    id: String,
    #[serde(default = "default_session")]
    session: String,
    name: String,
    #[serde(default, deserialize_with = "json_text")]
    metadata: Option<String>,
    #[serde(flatten)]
    change: Change,
}

fn json_text<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<String>, D::Error> {
    <&RawValue>::deserialize(deserializer).map(|value| Some(value.get().to_owned()))
}

impl Connection {
    pub(super) async fn open(
        server: &ConsoleServer,
        connection: &mut Option<Self>,
        command: Command,
        target: Target,
    ) -> Value {
        if let Err(error) = server
            .interface
            .enabled
            .require(crate::cell::Language::Python)
        {
            return failure(json!(command.id), "invalid_request", error);
        }
        if server.inheritance.enabled() && !server.inheritance.captured() {
            return failure(
                json!(command.id),
                "not_ready",
                "waiting for MCP client permissions",
            );
        }
        let provider = Self {
            session: command.session.clone(),
            tools: Provider::new(&target),
        };
        let response = provider.change(command, target).await;
        if response.get("result").is_some() {
            *connection = Some(provider);
        }
        response
    }

    pub(super) async fn serve(
        &self,
        received: &mut mpsc::Receiver<Frame>,
        write: &mut super::FrameWriter,
        recording: &Transcript,
        closing: &mut watch::Receiver<bool>,
        disconnect: &mut watch::Receiver<bool>,
    ) {
        // Keep dispatching input in wire order, even during blocked writes.
        let mut input = std::pin::pin!(self.receive(received));
        loop {
            let frame = tokio::select! {
                biased;
                _ = closing.changed() => break,
                _ = disconnect.changed() => break,
                _ = &mut input => break,
                frame = self.tools.next_frame() => frame,
            };
            let (bytes, id) = match frame {
                Outbound::Reply { response, .. } => {
                    let id = response["id"].clone();
                    let mut bytes =
                        serde_json::to_vec(&response).expect("control response serialization");
                    bytes.push(b'\n');
                    recording.protocol("server_to_integrator", response);
                    (bytes, Some(id))
                }
                Outbound::Event(event) => {
                    let Some(bytes) = self.encode(event, recording) else {
                        continue;
                    };
                    (bytes, None)
                }
            };
            let delivered = tokio::select! {
                _ = &mut input => false,
                delivered = write.send(&bytes, closing, disconnect) => delivered,
            };
            if let Some(id) = id {
                recording.delivery(&id, None, delivered);
            }
            if !delivered {
                break;
            }
        }
    }

    async fn receive(&self, received: &mut mpsc::Receiver<Frame>) {
        while let Some(frame) = received.recv().await {
            let response = match frame {
                Frame::Result { id, result } => {
                    self.tools.answer(&id, result);
                    continue;
                }
                Frame::Command(command, target) => self.change(command, target).await,
                Frame::Control(request) => failure(
                    json!(request.id()),
                    "invalid_request",
                    "This connection is dedicated to tools",
                ),
                Frame::Rejected(response) => response,
            };
            self.tools.queue_reply(response).await;
        }
    }

    fn encode(&self, event: Notice, recording: &Transcript) -> Option<Vec<u8>> {
        let mut bytes = serde_json::to_vec(&event).expect("tool event serialization");
        bytes.push(b'\n');
        let receipt = match event {
            Notice::ToolCall {
                call_id,
                evaluation_id,
                call,
            } => {
                if bytes.len() > super::MAX_FRAME {
                    self.tools
                        .answer(&call_id, ToolResult::Error(ToolError::too_large()));
                    return None;
                }
                json!({"event":"tool_call", "call_id":call_id, "evaluation_id":evaluation_id, "name":call.name})
            }
            Notice::ToolCancel { call_id } => json!({"event":"tool_cancel", "call_id":call_id}),
        };
        recording.protocol("server_to_integrator", receipt);
        Some(bytes)
    }

    async fn change(&self, command: Command, target: Target) -> Value {
        let Command {
            id,
            session,
            name,
            metadata,
            change,
        } = command;
        let action = match change {
            Change::Add { .. } => "added",
            Change::Update { .. } => "updated",
            Change::Remove if metadata.is_some() => {
                return failure(
                    Value::Null,
                    "invalid_request",
                    "remove_tool does not accept metadata",
                );
            }
            Change::Remove => "removed",
        };
        if name.is_empty() {
            return failure(json!(id), "invalid_request", "Tool name must not be empty");
        }
        if session != self.session {
            return failure(
                json!(id),
                "wrong_session",
                "This connection belongs to another session",
            );
        }
        match self
            .tools
            .change(target, name.clone(), change, metadata)
            .await
        {
            Ok(()) => json!({"id": id, "result": {action: name}}),
            Err(error) => json!({"id": id, "error": error}),
        }
    }
}
