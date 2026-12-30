# Architecture

The server owns session state that survives worker replacement.
Each worker owns its interpreters, objects, and SQL connections.
The native runner enforces OS permissions and owns its process-tree cleanup contract.

This page describes the boundaries contributors must preserve.
For observable behavior, use the [public interface](API.md), [language reference](RUNTIME_REFERENCE.md), and [sandbox permissions](SANDBOX_CONFIGURATION.md).

## Process layout

| Path                   | Processes                                                  |
| ---------------------- | ---------------------------------------------------------- |
| Dependency preparation | Server → native runner → resolver → package tools          |
| Code execution         | Server → sandbox frontend → native runner → relay → worker |

All processes run on the execution host.
Remote placement belongs to the client or deployment tooling.
`--no-sandbox` removes native enforcement and cleanup, while retaining server/worker separation.

The frontend verifies the pinned companion before launching it.
On Unix it becomes the runner through `exec`; on Windows it waits for the runner.
The relay owns only the direct worker.
It must not compete with the runner for native supervision, managed temporary storage, or descendant cleanup.
Windows preparation uses the pinned MXC companion and per-operation Jobs for resolver retirement.

## Ownership

| Owner             | Responsibility                                                                                                 |
| ----------------- | -------------------------------------------------------------------------------------------------------------- |
| Server            | MCP admission, logical sessions, generations, accepted requirements, response delivery, and recording.         |
| Preparation owner | Runtime discovery and materialization, including cleanup before publishing results.                            |
| Native runner     | Native policy, managed temporary storage, and descendant retirement.                                           |
| Relay             | Worker descriptors, stream forwarding, interrupts, and direct-child reaping.                                   |
| Worker            | Interpreter initialization, evaluation, managed input, semantic output, SQL state, and environment activation. |

The [server-relay](RELAY_PROTOCOL.md) and [relay-worker](WORKER_PROTOCOL.md) interfaces are private JSONL protocols.
Interactive stdin and native stdout/stderr are separate streams.
Each stream preserves its own order; observation order across streams does not establish a global chronology.

### Integrator control

The optional Unix [control channel](INTEGRATOR_CONTROL.md) uses the same registry, permissions, and lifecycle owners as MCP.
MCP connection closure owns shutdown; control clients cannot keep the server alive or grant more permissions.

An ordinary control evaluation uses the same admission and preparation boundaries as an MCP cell, but retains its own result owner through socket disconnection.
MCP cannot claim that result, and pre-existing MCP output stays with MCP.
Inspection and subscriptions copy bounded views without consuming output, acknowledging delivery, or blocking producers.

A dedicated control connection can expose [application tools to Python](INTEGRATOR_CONTROL.md#call-application-tools-from-python).
The [server](../src/worker_client/tools.rs) owns registration lifetimes and routes calls to the application, which authorizes and executes them.
The [worker](../src/worker/tools.rs) owns local lookup and wakes Python callers through the sideband.
The control socket stays in the server.

Immediate execution has a separate result owner.
R runs on its owning thread at an event boundary; Python runs on a background thread.
Neither path takes the ordinary cell's managed output.
Native process streams cannot identify their writing thread and retain foreground attribution.
Preparation admission remains held until the immediate request completes.
Restart or failure settles that request against its original worker connection.

## Startup and runtime ownership

The server captures configuration once.
The connection retains the first successful built-in runtime discovery, including interpreter inspections and the resolver's initial bootstrap choices.
An overlapping start can finish its own discovery with a different result.
Later starts, including retries, open a private resolver under the connection's captured authority and resume those choices.
The [startup cache](../src/worker_client/environment/startup.rs) belongs to that discovery and matches the normalized declaration, including which defaults are optional.
Overlapping attempts run independently.
The cache retains package selections and interpreter metadata from the first attempt that prepared the full declaration.
Errors and skipped defaults stay local to the session.
Each session applies cached selections to its own environment and bootstraps its private resolver on demand.
Each session owns its startup, failure delivery, cancellation, requirements, and worker.
The default session prelaunches in the background; named sessions enter the registry on their first code call or explicit control `create`.
MCP initialization, discovery, and pings do not wait for runtimes.

The connection's capacity pool reserves a slot for the default session.
Startup, preparation, and replacement retain their session's slot independently of request cancellation.
Stopping a named worker preserves its registry entry and accepted requirements.
Capacity cannot be released while either preparation or execution still owns resources.

With `inherit_codex`, the first `send` captures client authority in transport request order before any preparation or execution process starts.
Cancellation cannot let a later request choose the policy.
An untranslatable permission rejects the whole client profile; fallback permissions cannot widen a selected profile.
The captured policy survives retries and worker replacement.
See the [sandbox adapter](../src/server/sandbox.rs) for translation rules.

Transport readiness connects services before interpreter bootstrap.
Early code can reserve the ordinary evaluation slot, but there is no cell queue and an admitted cell is never replayed.
Cancelling a wait does not cancel shared startup.
Changed requirements wait for built-in R bootstrap before replacing an unused worker, because native R initialization cannot safely be retried in place.

Initial discovery failure permits an explicit restart, or a later code call to a named session, only after all relevant owners confirm cleanup.
After discovery succeeds, each session can retry its startup packages on a later cell.
Until preparation succeeds, the configured declaration is available for inspection but cannot satisfy an unchanged requirements request.
Once configured startup or native R initialization may have run, another attempt requires explicit restart.
A later successful stage cannot erase earlier missing cleanup evidence.

### Worker

One coordinator serializes ordinary interpreter initialization and cells on one thread.
R affinity, CPython thread-state/GIL ownership, and reentrant cross-language callbacks constrain this design.
Signal handlers mark state and wake waits; they do not enter interpreters.
Do not hold locks or mutable state borrows across reentrant calls.

R and Python are peer runtimes.
Console owns CPython bootstrap and services; reticulate provides compatibility and conversion.
Bridge attachment must use the running interpreter.
Late R initialization can mutate the process environment while native threads exist; this remains [open work](TODO.md#runtime-and-resource-limits).

SQL connections and retained results stay in their owning runtime.
Actual R capability selects the default managed provider independently of language visibility or initialization order.
Attaching a runtime must not replace a user-selected connection.
Reticulate exposes the active connection as a Python proxy in R or an opaque R handle in Python.
The getter preserves unread rows.
Selecting a bridged connection delegates validation and result invalidation to its owner.
Providers retain bounded preview rows and one native result, fetch on demand, and invalidate before cleanup or connection replacement.
Driver buffering and conversion details belong in [the SQL implementations](../src/sql/), including the managed DuckDB Arrow adapter in [bridge.R](../src/sql/bridge.R).
The [language reference](RUNTIME_REFERENCE.md#retrieve-the-last-sql-result) owns consumption and lifetime rules.

## Generations and operations

Evaluations, input, controls, resolver callbacks, and candidates retain the generation that admitted them.
Old work must never reach a replacement.
Automatic recovery can reuse a generation, so connection identity also fences follow-up work and activation receipts.

A cell has one admission owner before a worker exists.
It records pending, dispatched, or withheld source separately from worker entry.
Terminal worker receipts or generation failure settle execution; observation deadlines and output delivery do not.
An admitted cell owns its startup result, even if the worker never receives its code.
If eager startup fails before a cell is admitted, the session holds the error in the same operation slot.
Delivery releases the slot and cancellation returns the response to its owner.
Admission never depends on the contents of an output interval.
The [send reference](API.md#operations) owns combined control-and-cell ordering.

Restart prepares changed requirements before retiring the worker.
Failure before acceptance preserves the previous declaration and worker; failure after retirement cannot restore live state.
An established default-session worker can recover once automatically without replaying code or input.
Named workers wait for another code or nonempty-input call after cleanup.
Interrupt selection retains its original resolver, startup, or worker target through acknowledgment; it cannot retarget a later operation.

## Preparation and activation

The resolver materializes environments under the separate [preparation policy](PACKAGE_CONFIGURATION.md).
It publishes results only after process and I/O cleanup.
The server owns accepted declarations; materialization alone does not accept one.

When a worker requests a dependency, its dispatcher starts the resolution in a scoped task.
The calling interpreter thread waits for the reply while the dispatcher continues to process output, tool calls and lifecycle events.
Completion returns to that connection's event queue.
Only the dispatcher can send the reply and retain a candidate.
Retirement joins outstanding resolution work before a replacement can use the session.

A live candidate becomes accepted only after the worker validates and activates it and the server receives the matching current-generation receipt.
Accepted activation survives a later import or cell error.
Stale or unaccepted candidates do not.
Explicit changes and runtime callbacks share environment-change ownership so an older resolution cannot overwrite a newer declaration.

Mixed-language changes can have separate acceptance points.
Package installation, cache writes, and site hooks are not transactional.
A stopped named session can accept prestart preparation without rewriting its retired worker's recording.
Unresolved activation failures still require explicit restart.

## Retirement and cancellation

Each launch has one retained retirement operation shared by restart, EOF, startup failure, and recovery.
Later requests observe it without renewing deadlines, resending controls to old PIDs, or joining the same tasks independently.

Retirement closes admission, requests shutdown, bounds command/output handling, settles owned I/O, and obtains the owning runner's cleanup evidence.
Blocked writes, inherited descriptors, or partial frames must not prevent retirement.
Aborting a partial command ends that transport; a control cannot be inserted into its bytes.

Physical cleanup, protocol settlement, and output delivery are distinct outcomes.
Available output is drained within bounds even if cleanup fails.
Graceful worker shutdown runs R finalizers and device cleanup; only runner-managed storage has an additional temporary-storage retirement guarantee.

The recovery barrier requires direct-launcher reaping and settled I/O.
Runner loss can still allow replacement without confirming descendant or private-storage cleanup.
Pipe EOF, forced launcher termination, and a suppressed diagnostic do not prove native cleanup.
These [lifetime limits](SANDBOX_CONFIGURATION.md#supported-hosts-and-lifetime-limits) remain part of the supported boundary.

Connection closure stops registry admission and retires every session's startup, preparation, and execution resources under one shutdown deadline.
It also bounds MCP delivery and drains already-received transport input before settling responses.
Recording finalization has a separate filesystem constraint described below.

## Output and delivery

Each session owns an ordered output tape and finite response cuts.
The server applies text/image budgets and notices.
One recoverable response stays owned until local delivery or cancellation settles it.
Failed delivery returns the complete claimed region to its session; aggregate polls settle or restore every session's claim together.
Polling cannot continue after its call is cancelled.

Cancelled delivery can race with bytes already visible to the client, so recovery does not guarantee exactly-once observation.
A journaled result proves response assembly; a successful local write still does not prove client acknowledgment.

### Recording ownership and failures

One connection-wide journal records protocol traffic, calls, results, and actual worker lifetimes.
Logical names, generation IDs, and recording worker numbers have different purposes.
Output, images, notes, source associations, and requirement metadata retain their original worker owner through replacement and delayed publication.
Source association identifies the submission by worker and call ID.
Before cell entry, failure diagnostics follow the submission because the current output interval can still belong to a previous cell.
For a private submission, only the worker owns the public exit and state-loss notices.
At cell entry the evaluation switches to the cell's output interval.
The evaluation keeps that owner through restart settlement, even if its worker has failed and automatic replacement has begun.
Failures keep their first assigned owner as they pass through the evaluation and the response.
For example, a restart can send stdin to a replacement, so Console binds a transport failure to the worker handling stdin.
The output tape closes the worker's interval at exit and keeps its identity for retirement diagnostics until the next launch.
If a new submission discovers an idle worker's exit, the tape still identifies the worker that lost state.
The call reporting a transport failure determines its visibility independently of the last cell's recording preference.
Later relay output belongs to the connection.
Each control notice carries its origin through composition and delivery recovery.
Console assigns poll headings, progress, and terminal banners to the connection when it builds the reply.
The session report uses the cell end event for completion, so it needs no history of polls or retries.
Worker output and input prompts keep their interval even if their text matches a banner.
For startup failures, the acquisition recorded by `startup_failed` also identifies the worker for the diagnostics, including a restart without a cell.
Only fixed exit and state-loss notices can pass through a private result to either readable document.
An early validation or preparation rejection carries the submission's call ID and worker through polling and delivery recovery.
A blocking admission owns the pending source even if its observer cancels.
It hands the source to the evaluation on admission or assigns the rejected submission and its error together before combining the rejection with any output from an interrupted cell.
Until that handoff, the session's output tape can recover the rejection even if the caller cancels during interrupt grace.
A source admission is not evidence that the worker entered the cell.

Before serving requests, the connection waits up to 5 seconds for a helper thread to choose its recording paths.
The helper owns no recording state, so a late result cannot publish files or hold up shutdown.
On timeout the recording queue starts disabled.
A separate thread writes the diagnostic through its own stderr handle to avoid holding the shared stderr lock.
Only the writer publishes the temporary capture on the first activating request.

The queue assigns a bundle when visible source or a note first belongs to a worker.
A standalone note without a worker retains its logical name and acquisition boundary.
When the built-in default worker is already scheduled, the first reply can reserve a recording number for the pending note under the queue lock.
Only that name's next actual worker takes the reservation, even across failed discovery and retry.
Acquisition still owns the worker event and document creation.
The next applicable MCP reply claims the planned paths without opening files or waiting for the writer.
Notice claims share response delivery and cancellation with output claims but recover independently.
Each undelivered notice retains only a recording number and a shared session name.
Recorded restarts can accumulate notices until the next successful delivery.
Cancelling each successive reply can cause quadratic total serialization work because every retry includes all applicable paths.
The journal includes the marked blocks and offsets output references past them.
Result ranges distinguish call results from process output and from diagnostics with their own worker or submission.
The journal marks process output, combined control totals, and polling status as `connection_only`.
These ranges and unowned aggregate errors stay in the connection transcript.
When one omission total spans intervals, `omission_at` identifies where a gap appears without assigning that total to an individual worker.
Console records each gap between retained fragments, including gaps on both sides of a retained image.
An immediate evaluation has no foreground interval, so its gaps use `"omission_at": "call"`.
When compaction removes an entire interval or prompt, its position and owner stay with the ordered preview.
A zero-width range marks a gap when its combined notice appears elsewhere in the reply.
The preview tracks visibility separately for retained logs and images so a shared omission notice can give its totals without exposing a private file path in either document.
Recovery keeps the combined totals and every gap in surviving output.
An integrator can restart workers indefinitely without an MCP poll.
Before response assembly, positions with no surviving content share a 16 KiB allowance per pending preview, in output order.
Once the response is assembled, cancellation can release these positions because the journal already records them.

The bounded capture queue carries every recording operation, including output-file bytes and images, to one writer thread.
Worker dispatch, retirement, handlers, and replies queue operations and do not perform recording I/O.
Four waits on the writer remain, each bounded at 5 seconds: creating an output file, pacing a producer of output text or images behind a large backlog, pacing request intake behind queued request operations, and assembling a reply whose omission notice names retained files.
Output pacing blocks the producer's thread, which can hold the session's output state, and intake pacing delays every later request, including cancellation, so both continue only while the writer makes progress.
The writer derives the connection transcript and the per-worker QMD and Markdown report from the same events.
None of these documents is an interpreter checkpoint.
It copies eligible image bytes into the bundle before publishing relative links.
Until the first recorded source or note, an anonymous file holds the worker's retained startup images under the same interval limits.
This avoids reopening raw paths that submitted code could replace.
The writer releases the file when it publishes the bundle or the worker retires without one.
Bundle writes and final permission changes use a pinned recording directory.
An anonymous spool holds preview text by output interval so a late result can update an earlier section.
The writer keeps a report handle per active worker and resumes at the last copied byte of each section, even when different sessions interleave their output.
It rewrites only the affected suffix when earlier sections change.
Retirement releases the handle.
A late result for a retired worker rebuilds its report from the spool without reopening the managed file.
It replaces QMDs atomically.
Live report updates can be visible in progress.
Reported capture failures disable recording without stopping computation; projection failures can leave the journal and raw files usable.
The [recording reference](RECORDING_REFERENCE.md#recording-failures) owns retention limits, file layout, and the visible effects of a slow writer.

Finalization waits for the writer after worker retirement and transport settlement.
The integrator's `recording` request also waits for the writer so that its reply covers the request.
Neither wait is bounded: an indefinitely blocked filesystem operation can keep the process alive at shutdown because fail-open error handling cannot cancel that OS operation ([RT-6](TODO.md)).
Local capture algorithms and identity rules belong in [transcript.rs](../src/transcript.rs) and its modules.

## Policy extensions and compatibility

[policy_extensions.sbpl](../src/sandbox/policy_extensions.sbpl) owns Console's macOS allowances and their evidence.
Removing an allowance requires a regression through the actual sandboxed workload and selected companion version.
A host resolver success is not worker-sandbox evidence.
Keep rule-specific rationale beside the rule; track unresolved review in [TODO](TODO.md#sandbox-and-platforms).

## Where to look in source

| Concern                             | Entry points                                                                                                                                |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| MCP admission and presentation      | [server/arguments.rs](../src/server/arguments.rs), [server/presentation.rs](../src/server/presentation.rs)                                  |
| Configuration capture               | [config/](../src/config/), [settings/](../src/settings/)                                                                                    |
| Session startup and generations     | [server/startup.rs](../src/server/startup.rs), [server/sessions.rs](../src/server/sessions.rs), [worker_client.rs](../src/worker_client.rs) |
| Evaluation and integrator ownership | [worker_client/evaluation.rs](../src/worker_client/evaluation.rs), [worker_client/integrator.rs](../src/worker_client/integrator.rs)        |
| Interpreter coordination            | [worker/coordinator.rs](../src/worker/coordinator.rs), [python.rs](../src/python.rs), [sql.rs](../src/sql.rs)                               |
| R graphics publication              | [r_graphics.rs](../src/r_graphics.rs), [r_graphics.c](../src/r_graphics.c)                                                                  |
| Preparation and activation          | [resolver/preparation.rs](../src/resolver/preparation.rs), [worker_client/environment/](../src/worker_client/environment/)                  |
| Native launch and relay             | [sandbox.rs](../src/sandbox.rs), [worker_client/process.rs](../src/worker_client/process.rs), [worker_relay.rs](../src/worker_relay.rs)     |
| Recording and projections           | [transcript.rs](../src/transcript.rs), [transcript/](../src/transcript/)                                                                    |

Follow these owners into their modules.
[Boundary tests](../tests/boundaries/README.md) provide executable evidence.
Recognized user environment variables belong in the [environment reference](ENVIRONMENT.md); private transport and activation markers are not configuration or proof of enforcement.

## Developer terms

| Term                         | Meaning                                                                                                              |
| ---------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| Logical session              | A named registry entry with retained configuration, requirements, and worker ownership.                              |
| Generation                   | The admission and callback identity fencing lifecycle operations; automatic recovery can replace a worker within it. |
| Sideband                     | Private JSONL commands and semantic events, separate from interactive stdin and native streams.                      |
| Candidate / activation       | A proposed environment and the step making it usable by the worker; server acceptance is separate.                   |
| Retirement / cleanup receipt | Stopping an owned resource and confirming its owner's cleanup contract, beyond stream closure.                       |
| Output cut                   | A finite response boundary in observed output.                                                                       |
| Execution host               | The environment where Console and its files and processes run.                                                       |
