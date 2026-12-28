# Recording reference

Console retains calls, notes, source, input, requirements, output, and artifacts on the execution host, without redaction.
For reading a recording, retrieving omitted output, or making a report, see [Recordings and reports](RECORDING.md).

## Storage and retention

Console chooses the recording directory once at launch, even with `--no-config`.
If `.agents/console` is a directory in the launch directory, Console uses `.agents/console/sessions/<run-id>/`.
Otherwise it uses `~/.agents/console/sessions/<run-id>/`.
Set `MCP_CONSOLE_HOME` to replace that fallback Console directory.
Console creates no directories to make this choice.
Creating or removing `.agents/console` between launch and activation does not change it.
There is no aggregate quota or automatic cleanup, so remove old recordings deliberately.

## Recording activation

The first received MCP `tools/call` targeting `send`, or a request on the optional [integrator control channel](INTEGRATOR_CONTROL.md), activates a recording for the Console process.
Notes, polls, input, controls, rejected submissions, and requests cancelled before execution all activate recording.
Initialization, tool discovery, pings, startup output, and startup failure alone do not create a persistent recording.

Console retains preceding protocol traffic and startup text/images temporarily.
The activating request publishes that prelude in its observed order with its original timestamps.
If the process exits without either kind of request, Console discards the temporary capture.
The recording retains the process start time separately from publication time.
Restarts and automatic worker replacement create numbered sessions within that same recording.
Named sessions share this recording; each worker lifetime receives its own number, independently of the public `session` name.
Worker-start events retain the name so concurrent sessions and their replacements can be distinguished.
Each cell gets a log file when execution starts, even if it produces no text output.

| Path within the recording                                                           | Contents                                                                  |
| ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| `capture/events.jsonl`                                                              | Protocol, lifecycle, and capture events.                                  |
| `capture/sessions/NNN/startup.txt`                                                  | Text observed before the first cell.                                      |
| `capture/sessions/NNN/cell-CCC.txt`                                                 | Text observed while cell `CCC` executes.                                  |
| `capture/sessions/NNN/cell-CCC-post.txt`                                            | Text observed after cell `CCC` and before the next cell.                  |
| `capture/sessions/NNN/startup-III.png`, `cell-CCC-III.png`, `cell-CCC-post-III.png` | Numbered images in the corresponding interval; non-PNG images use `.bin`. |
| `sessions/session-NNN/session.qmd`                                                  | Notes, source, and dependency metadata for worker lifetime `NNN`.         |
| `sessions/session-NNN/session.md`                                                   | Notes, submitted code, output previews, and cell completion.              |
| `sessions/session-NNN/images/`                                                      | Retained session images for relative links in the report.                 |
| `transcript.md`                                                                     | Readable calls, results, and links to retained output.                    |

## Readable transcript and session documents

`transcript.md` records calls, notes, source, results, polls, input, controls, and worker session boundaries, with links to session bundles and retained output.
Notes appear as prose before any source in the same call; the journal retains the original `note` string in that call's arguments.
Its Console process metadata and the journal's `recording_started` event retain the executable's version, including the Git revision for development builds when available.
It preserves response previews and omission notices while leaving routine protocol and lifecycle details in the journal.
Results describe response assembly; local transport delivery is recorded separately in `capture/events.jsonl`.

### Session bundles

A worker's first recorded source or note starts its bundle.
If a worker produces images but never gets a recorded source or note, its retained images stay in raw capture only.
The first applicable `send` reply includes the planned absolute host paths for the directory, source, and report.
A standalone note to the default session receives these paths even while Console is preparing its built-in worker.
Console reserves the number for that session's next actual worker, so another session can start first with a different number.
If the worker never starts, the planned files never appear.
A note to an unopened named session waits for its next worker without starting one.
Its notice comes with a later reply, as does the notice for source still awaiting worker selection.
A recorded immediate integrator evaluation already has a worker at dispatch.
An MCP poll for that session can announce the bundle while the evaluation is still running.
A poll across sessions can carry several notices, each with its session name.
Console retires each notice after successful local delivery and retries it on a later applicable reply if delivery fails.
Cancellation can race with bytes already visible to a client.
The first applicable reply includes all pending locations, even across recorded restarts.
These notices are outside the output preview limit, so replies can grow if an integrator repeatedly restarts without polling or a client keeps cancelling delivery.

The notice does not wait for the files to appear or guarantee that writing will succeed.
The writer updates both documents during the session.
A reader can see an update in progress, and copying an active directory can capture different stages of the recording.
The paths grant no permission to read the host filesystem.

`session.md` groups output previews by the worker and interval that produced the output, even when a later poll collected it.
It includes input prompts, errors, omissions, and relative links to retained images returned in those previews.
When a cell ends, the report records whether Console confirmed completion, even if the cell produced no output.
Console keeps poll headings, elapsed time, phase, and status lines such as `[running; poll with an empty send]`, `[waiting for stdin]`, and `[done]` in `transcript.md`.
If the code itself prints one of those lines, it appears in the report like any other output.
If an interrupt rejects new code while an earlier submission is still running, the rejection appears under the new code.
If a worker fails during startup, its report includes the collected failure even when the bundle contains only a note.
If the worker accepts a submission but exits before starting the cell, the report shows the exit diagnostics under that submission.
Exit diagnostics and restart notices about an interrupted evaluation stay with the original worker, even when the same reply includes the replacement's first result.
If the replacement fails to accept input sent with the restart, that error belongs to the replacement.
When one notice spans several intervals, each report marks its own gaps.
The reply and connection transcript give the combined totals and file locations, which can refer to several workers.
If many restarts accumulate before a poll, the pending preview can lose individual markers for notices it has discarded entirely.
Their counts still contribute to the combined totals.
Submissions without a numbered cell include immediate evaluations and rejected code.
A returned image that could not be retained gets a placeholder.
Console neither runs user code to build the report nor expands the full logs into it.
The report describes assembled responses.
A cancelled reply and its retry can both appear.
See the connection transcript and capture for other sessions, raw logs, and output that was never collected.

Each `sessions/session-NNN/session.qmd` contains notes and source associated with that actual worker lifetime, including failed and rejected source, with error-permitting chunk options.
Ordinary notes retain their Markdown and HTML.
A note containing recognized metadata delimiters, executable code syntax, or Quarto shortcodes is wrapped as a whole in a `{verbatim}` chunk so it remains an example rather than changing document settings or executing code.
Documents with notes select the Quarto engine from recorded source cells, so examples in notes do not change it: `knitr` for R, `jupyter` for Python or SQL without R, and `markdown` without source.
This fallback covers common notebook annotations; it does not sanitize arbitrary Markdown or HTML, and Quarto may still preprocess shortcodes or inline syntax inside verbatim examples.
The journal and Markdown transcript retain the original note text.

### Source association

Source admitted before worker acquisition stays pending until its worker is known, even if an initial response has already returned.
If the first cell's requirements replace an unused prewarmed worker, only the replacement's QMD contains that cell.
If an explicit restart cancels the cell before preparation selects a worker, its source and any accompanying note stay in the journal and Markdown transcript only.
A validation-rejected restart leaves its source with the surviving addressed worker.
A note submitted with source follows that source's worker association, including across a restart.
Without source, a note belongs to the selected logical session's worker when the call is received, or waits for that session's next actual worker if none exists.
Notes can create a bundle for a worker that receives no source.
Notes and submissions follow original call order in both documents, with each note before any source from the same call, even when source association is delayed.
A failed acquisition does not create a session, and a session without source or notes has no document paths to announce.
Source and notes without a worker association remain in the journal and Markdown transcript.

### Requirements and omitted operations

QMD metadata records the owning session's accepted R and Python declarations, Python version and cutoff constraints, and DuckDB extension additions.
Retained R requirements carry into replacement sessions; rejected additions do not change metadata, and replacement declarations do not rewrite the retiring session's document.
The original working directory is descriptive metadata rather than an execution root.
QMDs omit results, images, input, polls, and control wrappers.
Existing recordings are not migrated or rewritten.

An integrator evaluation can set `record: false` to omit its source, result, and associated output from the transcript and session documents, including image links and copies in the bundle.
Public diagnostics about worker exit, state loss, or a failure to retire the worker during restart still appear in the transcript and the retiring worker's report.
Inspection requests on that channel also stay out of those documents.
Their journal events and raw capture remain retained under the same limits and failure behavior.
Immediate integrator images use `capture/sessions/NNN/call-CCC-III.png`, where `CCC` is the call ID and `III` is the image number within that request.
Their image-event owner identifies the session and call, without a cell or interval; each request has its own image retention budget using the limits below.

## Output intervals

Each actual worker session numbers executed cells from `001`.
Notes, polls, input, controls, and rejected source do not create cells.
Source remains in the journal and documents even when it does not execute.

Output belongs to the interval in which Console observes it:

- `startup`: before the first cell begins, including the entire lifetime of a worker that executes no cells.
- `cell-NNN`: while that cell executes.
- `cell-NNN-post`: after the cell ends and before the next begins.

The final interval includes shutdown output.
A later poll can return output from several intervals or sessions without changing its ownership.
Console does not infer which computation caused background output or impose chronology across independent streams.

Every executed cell has a text file, including silent cells.
Startup and post-cell text files are created only when text arrives.
One file retains each interval's raw text, up to 1 GiB, even when text and images alternate.
Each retained image has its own numbered file in that interval; PNGs use `.png`, and other emitted image formats use `.bin`.
Raw images have a separate budget per startup, cell, or post-cell interval, and per immediate integrator request: 64 MiB of decoded image data, 4,096 files, and 64 KiB of MIME metadata.
An image is saved whole only if it fits the remaining raw budget.
The response preview has its own limits: images omitted from a preview can still be saved, and images that exceed the raw budget can still appear in a response.
Console retains emitted text and images, not arbitrary files written by submitted code.
The journal retains output observed before worker acquisition or after worker termination in process-output events.
The connection transcript shows any returned process output.
Worker reports exclude it even when the next cell collects it.
Omission notices for that output reference the capture journal.

## Capture events and completion

`capture/events.jsonl` records one JSON object per event, including MCP and integrator requests and responses, MCP notifications, canonical calls/results, worker lifetimes, dependency selections, and references to output logs and images.
MCP protocol events reference the canonical send call/result records instead of duplicating their payloads.
Events preserve observation timestamps and sequence numbers and identify the session, cell, and interval explicitly.
Text events give byte ranges in the interval log so text/image ordering can be reconstructed.
Each retained image has an `image_retained` event with its owner, artifact ID, and file path relative to the recording directory.
An `image_omitted` event records an image rejected by the raw retention budget; it has no file to locate.
For an image returned without raw retention, the result record has `retained: false` and no file reference; it does not duplicate the image data in the journal.
Result records associate fragments of the assembled response with their observed intervals, preserving previews, prompts, errors, omission notices, and image references.
A response assembly event and a completed local transport write are separate observations.
Neither proves that the client acknowledged the response or that a model read it.

Worker events record actual start, readiness, and termination.
The `cell_started` event associates a call with its executed cell; accepted source that is withheld before execution remains in `tool_call` without a cell event or log.
A restart request does not itself establish a session; a failed preparation or launch that never acquires a worker has no session number.
Interrupting a surviving worker stays in its session.
The journal can help inspect a recording with scripts or investigate a failed call.
Its format may change between Console releases.

### File completion

Completed managed files become read-only while retaining their existing privacy permissions.
Cell logs close at their cell boundary; startup and post-cell logs stay writable until their next boundary.
Images become read-only after writing.
The journal, Markdown transcript, and both session documents remain writable until worker output, queued capture, source associations, result writers, and transport settlement can no longer update them.
Directories remain writable while Console needs them.
These permissions protect against accidental edits; abrupt termination can leave files writable.

Returned paths refer to the Console host.
Session bundle notices use absolute paths.
For retained output, project paths are normally relative to the launch directory and fallback paths are absolute.
A long-location notice may instead name a path relative to the selected Console directory.

### Recording failures {#recording-failures}

Recording can fail or fall behind while computation continues.
A notice identifies files or artifacts that are unavailable or only partially retained; do not assume all output was saved.

Console waits up to 5 seconds at launch to choose the recording directory.
If the lookup times out, Console reports the failure on stderr and continues without recording for the rest of the process.
It gives no recording path and ignores any late result.

A background writer publishes and updates the recording, so recording files can trail the replies that describe them.
Replies do not wait for the writer, except when an omission notice names retained files: the reply waits up to 5 seconds for the writer to reach them.
If the writer is still behind, the notice gives the same path and adds `recording writer stalled; retained files may be missing or incomplete`.
If the writer is still behind on the recording's first write, there is no directory yet, so the omission notice gives no log path and adds `recording writer stalled; retained files are not yet published` instead; later notices give the path once the writer resumes.
The files are completed if the writer resumes.
While the backlog remains, later replies with such notices carry the same warning without waiting again.
If recording has stopped, the notice gives the same path and adds `recording stopped; retained files may be missing or incomplete` because output still queued for the writer when it stopped was discarded.
Integrator previews and preview subscriptions do not wait for the writer.
Their omission notices include these warnings only if recording has stopped or a backlog that a reply's bounded wait gave up on remains.
Before the writer publishes the recording, their notices omit the path and say `retained files are not yet published`; a preview subscription sends a new snapshot with the path when the recording is published.

A failed write to an output file is reported by the first reply that waits for the writer and still holds output from that file.
A reply that shows the file's output in full does not report the failure.
In both cases, the file's `cell_output` or `session_output` event records the retained and discarded byte counts.

Creating an output file is limited to 5 seconds.
A creation that takes longer is reported as a file that was not created.
Until the creation returns, later output files are not created either, and it can leave an empty file behind.

When the backlog exceeds 16 MiB or 512 operations, output text and images wait for the writer, slowing a worker that produces them faster than they can be recorded to the writer's pace.
Console also waits before reading the next MCP message or integrator request when 64 operations, or 16 MiB of operations, without output text or images are queued, slowing a burst of requests to the writer's pace.
Queued output text and images do not count toward that bound, so a worker flooding output does not delay the request that interrupts it.
If the writer completes no operation for 5 seconds while output, images, or the next request wait for it, or if its backlog reaches 1,024 operations or 64 MiB excluding queued output text and images, Console disables recording, reports the failure on stderr, and continues to receive MCP traffic.
The writer prints the report after its current filesystem call returns.
Shutdown still waits for the writer without a limit ([RT-6](TODO.md)).

The recording journal and generated file formats are not independently versioned APIs.
Implementation and failure-handling details belong in [Architecture](ARCHITECTURE.md#output-and-delivery).
