# Run Console as a Jupyter kernel

`mcp-console kernel` runs one R, Python, or SQL session through the standard Jupyter channels.
Use a TCP connection file from the kernel manager and select the source language at launch.
Set `"interrupt_mode": "message"` in the kernelspec for portable interruption, including on Windows.
On Unix, the transport also forwards `SIGINT` to the active execution and ignores it while idle.

```sh
mcp-console kernel \
  --language python \
  --jupyter-python /path/to/jupyter/bin/python \
  --connection-file /path/to/connection.json \
  --config-file /path/to/console.yaml
```

Install `jupyter_client` and `pyzmq` in the Python environment that runs the transport.

```sh
uv venv /path/to/jupyter
uv pip install --python /path/to/jupyter/bin/python 'jupyter-client>=8,<9' 'pyzmq>=25,<28'
```

These dependencies are also available through the `mcp-console[jupyter]` package extra.
`--jupyter-python` selects the transport interpreter.
It defaults to `python3` on Unix and `python` on Windows.
The transport runs in Python's isolated mode (`-I`), which excludes the working directory, the user site directory and `PYTHONPATH` from its import path.
This interpreter runs outside the workload sandbox and is independent of the R, Python, or SQL runtime selected in Console configuration.
It does not prepare workload packages or execute submitted source itself.

`--language` is required and accepts `r`, `python`, or `sql`.
Every execution uses that language for the lifetime of the process.
Console receives complete cells unchanged, without a language prefix, custom metadata or package requirements fields.
The selected language must be enabled and available under the launch configuration.
A SQL kernel retains the supporting runtimes needed by its configured SQL provider.

Use the ordinary [startup configuration](RUNTIME_CONFIGURATION.md), [package settings](PACKAGE_CONFIGURATION.md), [sandbox policy](SANDBOX_CONFIGURATION.md), and [recording settings](RECORDING_REFERENCE.md).
`--config-file` names a file and `--config KEY=VALUE` overrides an individual setting.
This example selects an existing Python environment.

```yaml
python: /path/to/environment/bin/python
sandbox:
  profile: workspace
```

The kernel opens the Jupyter transport before preparing interpreters and packages.
Execution waits for necessary preparation and returns a standard execution error if preparation fails.
Ordinary code can trigger package preparation according to Console's existing policies.
There is no Jupyter package-management extension.
The transport starts one native Console controller outside the workload sandbox.
The worker executes the submitted code under the configured sandbox policy.
The controller retires its workers and settles recordings if the transport exits and closes its pipes.

## Launch through Kallichore

Kallichore creates the connection file and replaces `{connection_file}` in the launch arguments.
Use its existing session API with `interrupt_mode: "message"`.
Start an installed Kallichore with a bearer-token file.

```sh
kcserver --port 8080 --token /path/to/kallichore-token
```

The examples below use `http://127.0.0.1:8080` and assume `KALLICHORE_TOKEN` contains that token.
Replace the executable, configuration, working-directory, and username values in `session.json`.

```json
{
  "session_id": "example",
  "display_name": "Console Python",
  "language": "python",
  "username": "user",
  "input_prompt": ">>> ",
  "continuation_prompt": "... ",
  "session_mode": "console",
  "startup_environment": "none",
  "working_directory": "/path/to/project",
  "env": [],
  "argv": [
    "/path/to/mcp-console",
    "kernel",
    "--language",
    "python",
    "--jupyter-python",
    "/path/to/jupyter/bin/python",
    "--connection-file",
    "{connection_file}",
    "--config-file",
    "/path/to/console.yaml"
  ],
  "interrupt_mode": "message",
  "protocol_version": "5.3"
}
```

Create and start the session.

```sh
curl --fail-with-body \
  -H "Authorization: Bearer $KALLICHORE_TOKEN" \
  -H 'Content-Type: application/json' \
  -X PUT --data-binary @session.json \
  http://127.0.0.1:8080/sessions

curl --fail-with-body \
  -H "Authorization: Bearer $KALLICHORE_TOKEN" \
  -X POST http://127.0.0.1:8080/sessions/example/start
```

Wait for the session to become ready on Kallichore's existing channel connection or inspect `GET /sessions/example`.
Save the following request as `execute.json`.

```json
{
  "code": "answer = 6 * 7\nprint(answer)"
}
```

Submit the saved request to the session.

```sh
curl --fail-with-body \
  -H "Authorization: Bearer $KALLICHORE_TOKEN" \
  -H 'Content-Type: application/json' \
  --data-binary @execute.json \
  http://127.0.0.1:8080/sessions/example/execute
```

A second request containing `{"code":"print(answer)"}` sees the same object.
Text appears in standard `stream` messages and images in `display_data` messages.
A language error such as `raise ValueError('example')` produces a structured Jupyter error and an error execution reply.
The request stays active until the underlying operation finishes, even across Console observation timeouts.

The controller can queue up to 16 MiB of live streams, images, and results, including message overhead.
Long executions can stream more as the adapter drains the queue.
If a single publication or the backlog exceeds this limit during execution, Console requests an interrupt, omits further live output for the cell, and reports `OutputLimitExceeded`.
Native process streams cannot identify the writing thread.
Console attributes output to the active request when it receives it, or to the previous request between cells.
An overflow attributed to a completed request is reported on its stderr without interrupting a later request.
Silent cells bypass this queue.

Read IOPub alongside shell replies.
If a connected subscriber stops reading, the separate IOPub queue can fill.
Console holds the blocked message and subsequent status updates in order.
If more live output arrives for the active cell, Console requests an interrupt and reports `OutputLimitExceeded`.
A slow subscriber can delay the next cell for all frontends until it catches up or disconnects.
Shutdown allows a bounded wait for delivery, so a queue that stays full through exit can lose pending messages.

A structured execution error has a separate 1 MiB allowance for its name, value and traceback.
Console marks truncated errors in the execution reply and the corresponding IOPub error.
Recording retains its [own limits](RECORDING_REFERENCE.md).

Interrupt a running execution with `POST /sessions/example/interrupt`.
The control channel targets the active preparation or execution.
After interrupting a running cell, the next cell can use the surviving session.
If a cell exits the interpreter, the in-memory objects are lost.
Normally, the next cell starts a replacement worker with its own input policy.
If configured startup code may already have run, even successfully, or R initialization did not finish, restart the kernel explicitly.
If runtime discovery fails or is interrupted, the kernel retains the discovery error until restart.
A later cell can retry package preparation after successful discovery.
Console does not automatically replay submitted cells or configured startup code.

Disconnecting `/sessions/example/channels` leaves the kernel and its objects alive.
Reconnect through the same endpoint to continue using them.
Some output produced during a disconnection may be missing.
`POST /sessions/example/restart` with `{}` shuts down the old kernel process and launches a replacement with the same arguments.
The replacement reads its startup configuration again.
The new session has no previous in-memory objects or live requirements declarations.
To shut down, send a standard Jupyter `shutdown_request` with `{"restart":false}` on the control channel.
After the kernel exits, `DELETE /sessions/example` removes the stopped session from Kallichore.
Both shutdown paths settle Console recordings before exit.
Output from worker finalizers retains the last cell's request ID and silent policy.
The kernel replies to the requesting client on the control channel and broadcasts the shutdown reply on IOPub for other connected clients.
If native cleanup fails, the shutdown reply includes the diagnostic and the kernel exits with a nonzero status.

## Input and execution flags

Kallichore's REST and MCP execution collector sets `allow_stdin: false`.
A managed read raises a language error immediately.
If the cell handles that error, execution can continue.
An unhandled read error fails the cell.
For interactive input, use Kallichore's existing `/sessions/{id}/channels` interface and a standard Jupyter `execute_request` with `allow_stdin: true`.
Reply to `input_request` with `input_reply` on the stdin channel using the requesting client's identity.
When the reply includes a parent ID, it must match the prompt.
A parentless reply applies to the current prompt, so a client that sends a delayed answer after receiving another prompt should include the parent ID.
Each reply answers one prompt.
An empty reply supplies a blank line.
Python receives the whole value and R reads the first line.
If an interrupt cancels the read before the worker consumes the answer, Console discards it.
For Python `input()`, a reply containing only the end-of-transmission character (U+0004) raises `EOFError` for that read.
There is no separate input endpoint.

`silent: true` suppresses execution output and does not advance the execution count.
`store_history: false` also leaves the execution count unchanged.
These flags do not disable Console's audit recording.
Startup input follows the execution request's `allow_stdin` policy too.
If startup requests disabled input, Console withholds the initiating cell and reports the error.
Only Console's managed reads can request input.
Direct reads from the worker's stdin do not produce a Jupyter prompt.

Completion returns no matches, inspection returns `found: false`, and completeness returns `unknown`.
Source-only history supports tail and range requests for executions with `store_history: true` and `silent: false`.
History search and output history return an unsupported error.
User expressions receive a per-expression unsupported error.
Python expression values from its default display hook and SQL previews use `text/plain` execution results.
Custom Python display hooks and redirected stdout retain their ordinary behavior.
R native REPL printing remains stream output.
Each successful execution ends with an `execute_reply`.
This entry point does not provide a language server, debugger, Positron extensions, per-cell language selection, or requirements arguments.
The existing MCP entry points remain available.

## Run the integration checks

The [Kallichore harness](../tests/kallichore.py) starts an isolated, authenticated Kallichore server and exercises its existing REST and WebSocket interfaces.
It requires a built Console executable, an unmodified `kcserver`, and a Python environment containing Matplotlib.

```sh
uv run tests/kallichore.py \
  --kallichore /path/to/kcserver \
  --binary /path/to/mcp-console \
  --python /path/to/environment/bin/python
```

The harness uses temporary workspaces and Console homes, leaves the sandbox enabled, and checks session creation, ordinary source, persistent objects, text, PNG output, structured errors, stdin, execution flags, interruption, reconnect, restart, process retirement, and recordings.
It also checks a managed startup package and a preparation failure.
Its server launch uses Kallichore's Unix handshake socket, so this harness runs on macOS and Linux.
Pass `--config /path/to/console.yaml` to exercise a specific startup configuration instead of the generated existing-Python configuration.

The [direct Jupyter harness](../tests/jupyter_kernel.py) checks standard wire behavior independently of Kallichore, including the R and SQL source languages, raw output beyond preview limits, and controller retirement after the transport exits.
Consult each script's `--help` for its arguments.

The runnable harness targets unmodified Kallichore and its [session API](https://github.com/posit-dev/kallichore/blob/b1dd9c5a6ea800a6695a562ab2bfa4e70d422ea1/kallichore.json).
The transport uses `jupyter_client` for Jupyter message signing and serialization and `pyzmq` for the channels.
The tests report the protocol version advertised by the installed `jupyter_client`.
The optional Jupyter dependencies do not change the native executable's existing MCP entry points.
The [Jupyter messaging specification](https://jupyter-client.readthedocs.io/en/stable/messaging.html) defines the standard channels and messages.
