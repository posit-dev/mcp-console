# Internal integrator control channel

Applications can inspect and evaluate Console sessions through a local socket while an agent uses MCP.
This interface is experimental and has no compatibility guarantee; use the protocol matching the Console build.
The hidden `--control-socket` option is available on macOS/Linux, disabled by default, and unavailable on Windows.

Control and MCP requests for the same `session` share its worker, objects, requirements, and permissions.
Names select separate workers in the same registry and capacity pool.
The channel can use a configured runtime hidden from the model's tool schema, but cannot grant additional permissions.

## Start the socket

Pass `--control-socket PATH` to `mcp-console serve`.
The parent directory must already exist, belong to the current user, and have mode `0700`.
Console creates a mode-`0600` socket and refuses any existing path, including a stale socket.

```python
import json
from pathlib import Path
import socket
import tempfile

from mcp_console import MCPConsole

with tempfile.TemporaryDirectory(prefix="console-control-") as directory:
    path = str(Path(directory) / "control.sock")
    with MCPConsole(
        args=["serve", "--control-socket", path, "-c", "languages=[python]"]
    ) as console:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as control:
            control.connect(path)
            with control.makefile("rwb") as messages:
                request = {
                    "id": "setup",
                    "op": "evaluate",
                    "language": "python",
                    "code": "selected_region = 'North'",
                    "busy": "wait",
                    "wait_ms": 60000,
                    "record": False,
                }
                messages.write(json.dumps(request).encode() + b"\n")
                messages.flush()
                print(json.loads(messages.readline()))
        # Register Console tools while this MCPConsole connection remains open.
```

MCP owns the server lifetime.
Closing a control connection leaves the server running; MCP shutdown retires all workers, closes control connections, and removes the socket.
With inherited client permissions, a control evaluation returns `not_ready` until MCP has captured that authority.

## Send requests

Send one UTF-8 JSON object per newline-terminated frame, up to 1 MiB including its newline.
Each request requires a string `id` and an `op`.
Unknown fields, operations, and incorrect types are rejected.
Oversized or unterminated frames close the connection.
[server/control.rs](../src/server/control.rs) and [control/tools.rs](../src/server/control/tools.rs) own the schema.

Wait for a response before sending another request on that connection, except on a dedicated [Python tool connection](#call-application-tools-from-python).
Use another connection for inspection while an evaluation waits or runs.
Responses carry the same `id` and either `result` or an `error` with `code` and `message`.
Malformed requests use `id: null`.
IDs correlate requests; they do not deduplicate execution.

```json
{"id":"state","op":"status"}
{"id":"state","result":{"state":"idle","idle":true,"evaluation":null}}
```

Except for `sessions`, operations accept a `session` string, defaulting to `default`; `create` and `close` require it explicitly.

| Operation      | Fields beyond `id`, `op`, and `session`                                                 | Purpose                                                                     |
| -------------- | --------------------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| `sessions`     | None                                                                                    | Inspect names, lifecycle states, and typed-output worker identities.        |
| `create`       | None                                                                                    | Configure a named session lazily.                                           |
| `close`        | None                                                                                    | Stop a non-default worker while retaining its name and requirements.        |
| `status`       | None                                                                                    | Inspect current state and ordinary evaluation identity.                     |
| `output`       | None                                                                                    | Read retained typed output.                                                 |
| `preview`      | None                                                                                    | Read pending text/images without collecting them.                           |
| `requirements` | None                                                                                    | Inspect accepted declarations, preparation state, and runtime requirements. |
| `manifest`     | None                                                                                    | Read the accepted requirements declaration alone.                           |
| `prepare`      | `requirements` with `action: "add"` (the default)                                       | Prepare additions without executing a cell or restarting.                   |
| `recording`    | None                                                                                    | Get existing recording and projection paths.                                |
| `evaluate`     | `language`, `code`; optional `execution`, `busy`, `wait_ms`, `record`, `include_output` | Run an ordinary or immediate evaluation.                                    |
| `subscribe`    | Optional `format`: `preview` (default) or `events`                                      | Receive replacement snapshots on a dedicated connection.                    |
| `stdin`        | `evaluation_id`, `input`                                                                | Send input to the identified active evaluation.                             |
| `interrupt`    | `evaluation_id`                                                                         | Interrupt that evaluation.                                                  |
| `restart`      | None                                                                                    | Retire and replace the selected worker.                                     |
| `add_tool`     | `name`, `description`, optional `metadata`                                              | Expose an application tool in Python and dedicate the connection.           |
| `update_tool`  | `name`, `description`, optional `metadata`                                              | Replace the description and metadata.                                       |
| `remove_tool`  | `name`                                                                                  | Withdraw a tool from Python.                                                |

`language` is `r`, `python`, or `sql`; `code` is a string.
Control can use interpreters hidden by `languages`.
The [runtime switches](RUNTIME_CONFIGURATION.md#disable-languages) apply to both modes of `evaluate` and to `prepare`.
Evaluation and preview results contain `resultType: "complete"`, `content`, and `isError`.
Language diagnostics remain in content; `isError` marks server/worker operation failures.
Evaluations also return `execution_error`: null or a bounded object containing `ename`, `evalue`, and `traceback`, with `truncated: true` when shortened.
Admission failures use the outer `error` field.
Source owns runtime-specific error classification.

Use `status.evaluation.id` for input and interrupts.
Stale IDs are rejected so delayed controls cannot affect a successor.
Startup input is unsupported through this channel.
MCP controls for the same name still affect the shared session.

### Sessions and preparation

`sessions` observes without starting workers or collecting output.
Entries contain `name`, `state`, and `worker_id`; states are `starting`, `running`, `waiting_for_stdin`, `idle`, or `stopped`.
Stopped names remain reusable.

If eager startup or the launch of an MCP cell fails, MCP owns the pending error.
The control socket rejects `restart`, `prepare`, and evaluation until MCP delivers that error.
Cancelling the MCP poll leaves the error pending.

`create` uses captured configuration and normal preparation/capacity admission, leaving interpreter startup to the first ordinary cell.
A new name returns `{"session":"analysis","state":"stopped","worker_id":0}`.
Creating an existing name does not clear state or requirements.
Ordinary evaluation can also create a name; inspection and immediate execution cannot and return `unknown_session`.

`close` waits for retirement before releasing capacity and preserves pending MCP output and accepted requirements.
Closing `default` is rejected.
`restart` waits for retirement and replacement startup, returns `accepted` and the new `worker_id`, and clears runtime objects.
Rebuild application setup for that identity.
Control restart starts a replacement for every name; MCP restart without code leaves a named worker stopped.
Both operations continue after admission if the socket disconnects, and private evaluations still settle with their original callers.

`prepare` returns `not_ready` until configuration and client authority are available.
It then requires idle admission with no pending evaluation, bootstrap, or immediate request; otherwise its result is `status: "busy"`.
A stopped named session can accept prestart preparation after confirmed retirement.
Once admitted, it continues after disconnection.
Results use `prepared`, `restart_required`, `busy`, or `failed` and include `worker_id`, `requirements`, `prepared`, and `runtime_requirements`.
These describe the accepted state, including partial activation after a mixed-language failure.
Failure messages are bounded and mark truncation.
Replace/reset remain MCP operations.

`requirements` and `manifest` do not prepare packages or run code.
Their declarations and the one returned by `prepare` omit disabled fields just like [MCP inspection](API.md#requirements).
They return `not_ready` before configuration is available.
Declarations are not package inventories or lockfiles.
Control receipts do not collect pending MCP output or shared preparation diagnostics.

`recording` returns absolute `directory`, `markdown`, and `qmd` paths plus a `worker_id`.
The `qmd` path points to the selected worker's `session.qmd` beside its `session.md` report and is null until that worker has recorded source or notes.
Unavailable projections produce `projection_unavailable`.
This request waits for the recording writer and leaves [bundle notices](API.md#session-bundle-paths) for the MCP client.
Like other control requests, it activates recording.
Its `worker_id` is the recording's global identity, distinct from the per-name typed-output identity used by other operations.

## Call application tools from Python

Use a session the application controls.
Any code in that session can try to call a tool.
The application discovers tools, validates arguments, checks permission for **each call**, and runs the tool.
Console keeps the socket outside the worker sandbox.
The MCP tool list and `send` arguments stay the same.

### Register a tool

Open a separate control connection.
For an existing session named `deps`, send the first line and wait for the second.

```jsonl
{"id":"1","op":"add_tool","session":"deps","name":"read","description":"Read a text file. Pass path as a keyword argument."}
{"id":"1","result":{"added":"read"}}
```

The first successful `add_tool` dedicates this connection to tool commands and results for one session.
Only this connection can update, remove, or answer calls to its tools.
Use another connection for other control operations.
Registration does not start Python.
With `python.enabled=false`, Console rejects registration with `invalid_request` and leaves the connection available for other requests.
Hiding Python with `languages` or disabling SQL leaves application tools available.
If Python is running, Console installs `tools` before replying and rejects a conflict with an existing user variable.
If a Python startup hook defines `tools` after registration, Console preserves the variable and reports a warning in the session output.
To install the registered tools, move or delete that variable and send `update_tool` for one of them.

Python can inspect `dir(tools)`, `help(tools.read)`, `tools.read.__doc__`, and `tools.read.metadata` locally.
Descriptions are text.
Metadata is an optional JSON value and defaults to `None`.
Use `tools["exact-name"]` for names that are invalid Python identifiers or collide with attributes.

### Answer calls while a cell runs

Keep reading the socket while waiting for MCP responses.
For example, submit this ordinary `send` request over MCP.

```json
{
  "session": "deps",
  "python": "items = tools.read(path='items.txt').splitlines()\nlen(items)"
}
```

Console sends the first line on the control socket.
After authorizing and running the call, the application writes the second line.

```jsonl
{"event":"tool_call","call_id":"c1","evaluation_id":17,"name":"read","args":[],"kwargs":{"path":"items.txt"}}
{"event":"tool_result","call_id":"c1","value":"apple\npear\n"}
```

Python receives the complete string.
The cell displays `2` and retains `items` for later cells.
The display budget applies to what the cell outputs.
A timeout observing the cell leaves the call running.
Polling observes the same evaluation.

A call blocks the calling thread and releases the GIL while it waits.
Calls from different threads can overlap and finish in any order.
Other Python threads can keep calling tools while an import waits for package resolution.
A session can have up to 64 outstanding calls.
Additional calls raise `_console.ToolError` with code `busy` until a slot opens.
`args` preserves positional arguments and `kwargs` contains keyword arguments.
Tool calls require an active ordinary cell.
The thread running an immediate control evaluation cannot call tools directly.
Other threads, including work submitted to a thread pool, use the active ordinary cell's `evaluation_id` regardless of who started them.
Use that ID to correlate calls.
It does not establish which code made the call.

Echo the opaque `call_id`, unique on this connection, in exactly one `tool_result`.
There is no acknowledgment.
Console ignores late or duplicate answers.
An invalid envelope, such as one with two `call_id` fields, gets an `invalid_request` error and leaves the calls pending.

Pass JSON values, using string keys for objects, lists for arrays, and `None` for `null`.
Python rejects unsupported types and nonfinite numbers.
The application receives JSON numbers and decides how to represent them in its own runtime.
The 1 MiB frame limit includes the envelope and newline.
An oversized call fails with `message_too_large`.
An oversized incoming frame closes the connection and fails outstanding calls with that code.

For a denial or execution failure, replace `value` with `error`.

```jsonl
{"event":"tool_result","call_id":"c1","error":{"code":"denied","message":"Read was not approved"}}
```

Python raises `_console.ToolError` with `name`, `code`, and `message` attributes.
On interrupt or cell completion, Console wakes blocked callers and discards calls still waiting to be sent.
It finishes any frame in progress and sends a cancellation for each outstanding call it sent.
An interrupted foreground call raises `KeyboardInterrupt`.
Background callers receive `_console.ToolError` with code `cancelled`.

```jsonl
{"event":"tool_cancel","call_id":"c1"}
```

### Change the available tools

Commands and results take effect in wire order.
Calls can arrive between command replies.
For example, suppose `find` is already registered and Python runs this cell.

```python
name = tools.find(query="list issues")
tools[name](repo="demo")
```

To answer the `find` call with ID `c2`, the application can send these lines together.
The next Python line can immediately call the newly registered tool.

```jsonl
{"id":"2","op":"add_tool","session":"deps","name":"list_issues","description":"List issues for a repository."}
{"event":"tool_result","call_id":"c2","value":"list_issues"}
```

`add_tool` requires a new, nonempty name.
`update_tool` replaces the description and metadata of an existing tool.
Omitting metadata clears it.
`remove_tool` withdraws the name.
A rejected command leaves the catalog unchanged.

```jsonl
{"id":"3","op":"update_tool","session":"deps","name":"read","description":"Read UTF-8 text.","metadata":{"example":"tools.read(path='items.txt')"}}
{"id":"3","result":{"updated":"read"}}
{"id":"4","op":"remove_tool","session":"deps","name":"read"}
{"id":"4","result":{"removed":"read"}}
```

Keep accepting calls for `read` until you receive the successful `removed` reply.
Console sends no more `tool_call` events for that registration after the reply.
You can still answer earlier calls by `call_id`, even if you register a new `read`.

Aliases such as `alias = tools` see changes immediately.
After removal, calling a saved function raises `_console.ToolError` with code `unknown_tool`, even if the application reuses the name.

On disconnect, Console delivers complete results already received, withdraws that connection's tools and fails the remaining calls with `disconnected`.
Data already returned to Python remains available.
Worker replacement withdraws all tools in the session.
If preparation for a replacement fails or is interrupted, the current worker keeps its tools and pending calls.
Tool commands still queued for the old worker fail with `worker_changed`.
Send fresh `add_tool` commands on the same connection to register tools for the new worker.

## Choose how to handle a busy worker

Ordinary evaluations default to `execution: "serial"`:

| Policy                     | Behavior                                                                                                 |
| -------------------------- | -------------------------------------------------------------------------------------------------------- |
| `busy: "reject"` (default) | Return `busy` if admission is unavailable; omit `wait_ms`.                                               |
| `busy: "wait"`             | Require integer `wait_ms` from 0 through 4294967295; return `timeout` if admission misses that deadline. |

The deadline covers startup and admission, not execution.
Pending MCP output can hold admission until the MCP client collects it.
Use `busy: "wait"` after an MCP response because local delivery acknowledgment may still be settling.
Waiting does not reserve queue position; replacement invalidates a wait for the old worker.

Disconnection before admission cancels submission.
After admission, evaluation continues and remains privately owned: its result does not become MCP output, although it can change objects later agent calls observe.

### Opt in to immediate execution

`execution: "immediate"` runs a short private R or Python request in the existing worker.
SQL is unsupported.
It requires `busy: "reject"` and no `wait_ms`.
Initialize the requested interpreter and prepare dependencies through ordinary cells first.
Only one immediate request can be outstanding per worker; it cannot prepare packages or request managed stdin.

| Runtime | Execution and constraints                                                                                                                                                                                                                        |
| ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| R       | Reenters the owning thread at an event checkpoint, including `Sys.sleep()`. Cannot preempt native code that does not service R events. Returns `busy` while a non-R ordinary cell is admitted, or an admitted R cell has not entered the worker. |
| Python  | Uses a background thread and requires the GIL. Native code holding the GIL can delay it. Background Python must not call R.                                                                                                                      |

Ordinary admission continues while immediate R runs, but dispatch waits for R to return and remains cancellable.
Keep private requests short and tolerate `busy`; they cannot take precedence over an already admitted ordinary cell.
A restart can fail admitted immediate work; it never replays it on the replacement.

Immediate R evaluates in the global environment while preserving ordinary REPL history, `.Last.value`, task callbacks, and foreground warning/error state.
Private errors do not invoke ordinary `options(error)`.
An uncaught interrupt remains pending for the foreground after private cleanup.
Integrators remain responsible for safe concurrent object access and for interrupts their code catches.

After initializing Python:

```json
{
  "id": "ui",
  "op": "evaluate",
  "language": "python",
  "execution": "immediate",
  "code": "print(2 + 2)"
}
```

Managed output belongs to the private result, including Python thread cleanup.
Native stdout/stderr and child output cannot identify a writing thread and retain foreground attribution.
Graphics state is shared; immediate calls do not close foreground devices or automatically finalize plots.
Explicit images retain their call/worker owner without creating an ordinary numbered cell interval.

## Inspect state and pending output

`status` reports ordinary cell ownership, not immediate work.
Its current state can describe startup, preparation, evaluation, input, completion, pending delivery, restart, shutdown, failure, or idle.
Inspection can return `busy` if state cannot be read immediately.
The response does not reserve the worker.

`preview` reads bounded pending content, including partial terminal lines, without consuming output, acknowledging delivery, or changing omission accounting.
A preview never waits for the recording writer.
Its omission notice includes a warning described in [Recording failures](RECORDING_REFERENCE.md#recording-failures) only if recording has stopped or a backlog that a reply's bounded wait gave up on remains.
Output already claimed by a response writer may no longer be visible there.

### Subscribe to pending output

Send `{"id":"ghost","op":"subscribe"}` on a dedicated connection.
After `{"id":"ghost","result":{"subscribed":true}}`, frames use this shape:

```json
{
  "id": "ghost",
  "event": "preview",
  "result": {
    "resultType": "complete",
    "content": [{ "type": "text", "text": "working…" }],
    "isError": false
  }
}
```

Replace the displayed content with each snapshot, including an empty one after collection.
A new snapshot is also sent when the recording writer changes an omission notice about retained files, even if the worker emits no output.
Slow readers can miss coalesced changes or output already collected by MCP.
Subscriptions retain only the latest change and never block output producers.
Close the connection to unsubscribe; use other connections for requests.

### Inspect typed output

`output` returns bounded history captured before terminal rendering and MCP assembly.
It survives ordinary MCP polling/collection and is retained only while the control listener is enabled.
[output/events.rs](../src/worker_client/output/events.rs) owns its exact serialized shape and retention constants.

Snapshots include `worker_id`, `first_sequence`, `next_sequence`, omission counts, `evaluations`, and `events`.
Evaluation descriptors carry identity, origin, language/source, execution mode, control request/recording call associations, settlement state, confirmed entry, and bounded error information.
`complete` means settled, including failure or cancellation before entry; it does not acknowledge MCP delivery.
`started` distinguishes admission from actual ordinary execution.

Each event carries `sequence`, nullable `evaluation_id`, and its type:

| Types                                                               | Payload                                  |
| ------------------------------------------------------------------- | ---------------------------------------- |
| `stdout`, `stderr`                                                  | Decoded raw process text.                |
| `output`, `diagnostic`                                              | Managed console text.                    |
| `notice`                                                            | Server-generated information.            |
| `image`                                                             | Encoded `data` and `mimeType`.           |
| `execution_error`                                                   | Structured error and retained traceback. |
| `evaluation_admitted`, `evaluation_started`, `evaluation_completed` | Evaluation lifecycle.                    |
| `omission`                                                          | An image too large for history.          |

Text preserves terminal controls and partial lines.
Raw bytes are incrementally decoded with replacement for invalid UTF-8; this is not a byte-for-byte recording.
Sequences reflect observation order, without cross-stream chronology.
Output between ordinary admission and completion carries that evaluation ID; idle output has null identity.
Native output from immediate work retains foreground attribution.

Replacement increments the selected name's `worker_id` and clears its history.
Identify output by session name plus worker ID; different names can share a number.
Evaluation IDs increase across the server; sequences belong to each output owner.
Retention is limited to 512 events, 64 KiB of text/error payloads, 8 MiB of encoded images, and 32 evaluation descriptors.
Descriptors bound source to 8 KiB and request IDs to 512 bytes, with truncation flags.
Evicting a descriptor also evicts its events.
Expose omission counters; a retained tail is not complete output.

Subscribe with `{"id":"output","op":"subscribe","format":"events"}` for these snapshots under `event: "output"`.
Subscriptions follow the selected name across replacement.
Named frames include `session`; omission means `default`.
Both inspection and subscription return replacement snapshots, not event batches.
Reconcile by identities/sequences rather than appending the same output twice.

`include_output: true` on evaluation adds `evaluation_id` and `output` to its response.
Serial results filter shared history to that evaluation, while bounds and omission counts still describe the whole history.
Immediate results use a private tape visible only to the requester.
Ordinary `record: false` calls omit their observed interval/source from shared history as well as document projections.

## Select recording projections

Control calls/results enter the journal; ordinary evaluations also retain source, execution boundaries, raw output, and images.
Immediate calls retain private request/result ownership.
The journal records tool registration commands and replies.
For callbacks, it records the tool name and identifiers on the call and the call ID on the result.
Code and displayed output can still contain arguments or returned data.
Subscription snapshots are not individually journaled; output inspection records an identity/omission receipt instead of duplicating its payload.
[Recording limits and failure rules](RECORDING_REFERENCE.md) still apply.

`record` defaults to true.
`record: false` omits an evaluation's call, result, and associated output from the transcript and session bundle, including image links and portable image copies.
Journal events and raw capture remain available.
Inspection does not add entries to those human-readable documents.
This setting does not hide objects from later code or add data isolation.

Output attribution follows observed cell/post-cell intervals.
Background native output arriving after private completion can enter idle output and later MCP responses, or a later cell's interval.
Keep instrumentation synchronous or give background work separately owned streams when it must stay out of agent responses.

## Try the Shiny fixture

The [Shiny fixture](../tests/fixtures/control_shiny/README.md) demonstrates chat, shared transcripts, variable inspection, direct code submission, subscriptions, and immediate R/Python execution.
