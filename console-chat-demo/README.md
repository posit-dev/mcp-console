# Console Chat

A Shiny for Python demo of a data analysis agent with MCP Console.
Each visitor gets a separate chatlas conversation and sandboxed Console, with persistent R, Python and SQL.
One server process can serve several visitors at once.

Ask a question in plain English.
The agent writes and runs code to join and filter data, draw plots, fit models, and present selected rows or summaries.
It can pass results between R, Python and SQL and build on earlier work; its code and output are visible in the chat.
The starter questions demonstrate the agent's SQL summaries, R plots and Python models.
Each answer offers **Visualize**, **Investigate**, and **Model**, with small language badges: one R, one Python, and one SQL choice.
Visualize alternates R and Python; Investigate uses SQL; Model uses the other language.
The agent starts with a SQL cell, retains a focused query result as a named R data frame, and reuses it from Python through `r.`.
The prompt keeps joins and SQL summaries in SQL cells, including for Python modeling questions.
The buttons describe the analytical task; the agent handles data preparation.
Plots appear inline in the chat, with captions and figures in the order the cell produced them.
**Format code** changes only the displayed code, using Air, Ruff or SQLGlot; it does not change what runs.
If SQL formatting would change the query's DuckDB tokens, the app shows the original SQL.
**Table views** lets you browse the five source tables and named views the agent creates.
Its **Full screen** control expands the table to fill the window; **About the demo** remains the opening tab.
**Download report** exports Quarto source and the Parquet data in a zip.

The interface builds on [querychat](https://posit-dev.github.io/querychat/py/)'s chat and data-view workflow.
Console handles code execution, persistent state, cross-language access, plot capture and sandbox enforcement.
Chatlas handles the model and tool calls.
Its conversation history supplies report prose; Console records the executed cells.
The app adds code formatting, table views, follow-up choices and portable report setup.
The app uses public Console tools; it does not need the [Shiny fixture's](../tests/fixtures/control_shiny/README.md) private control socket.

## Run locally

Use macOS or Linux, Python 3.13, R, and the Console binary built from this checkout with its matching native companion.
The installed Console must support `sessions.max` and the current tool configuration.
Older installed binaries can report an unknown configuration field.

The default session uses preinstalled R packages, including `DBI` and `duckdb` at startup.
From this directory, install the R packages in a library visible to the account running the app.

```sh
Rscript -e 'install.packages(readLines("deploy/r-packages.txt"), repos = "https://cloud.r-project.org")'
mkdir -p .runtime/tmp
export TMPDIR="$PWD/.runtime/tmp"
export UV_CACHE_DIR="$PWD/.runtime/uv-cache"
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python -B run.py --binary ../target/release/mcp-console --warmup
.venv/bin/python -B run.py --binary ../target/release/mcp-console --renviron ~/.Renviron
```

Open <http://127.0.0.1:8000>.
The launcher reads only `ANTHROPIC_API_KEY` from the specified file; it does not execute the file or copy the key to disk.
Alternatively, set `ANTHROPIC_API_KEY` in the server environment and omit `--renviron`.
The model is `claude-opus-5-5` through chatlas's `ChatAnthropic()` with low reasoning effort.
`ANTHROPIC_BASE_URL` routes requests through a gateway, such as the one [Posit Connect](#deploy-on-posit-connect) supplies.
Use `--r /path/to/R` when R is not on `PATH`.

The bundled [nycflights13](https://github.com/tidyverse/nycflights13) data (CC0) describe scheduled flights from Newark, JFK and LaGuardia in 2013, including cancellations:

| Table    |    Rows |
| -------- | ------: |
| flights  | 336,776 |
| weather  |  26,115 |
| planes   |   3,322 |
| airports |   1,458 |
| airlines |      16 |

The agent's runtime has access to five read-only Parquet files, one per table, in `data/nycflights13/`; [data/nycflights13.R](data/nycflights13.R) regenerates them.
Clients share these files.
Console's startup code creates a DuckDB connection, `nyc` in R, with a view for each table.
SQL and dbplyr scan the files as needed; Console starts in `data/`, where `nycflights13/` is available for direct reads.
Opening another session does not load another full copy of the dataset into RAM.
The OS file cache is shared, while queries, collected results and user-created objects still use memory per session.

The Table views tab uses another read-only DuckDB connection over the same Parquet files.
Its queries run in the app process with access limited to those five files and configuration locked.
It cannot see objects created inside Console.
The app shares previews of up to 1,000 rows per source table; each agent-created view retains at most 5,000 rows for that viewer.
Grid filters apply to the displayed preview; ask the agent to filter the full dataset.
Reusing a view title replaces that view, and earlier named views remain selectable.

Objects and managed temporary files persist until the browser disconnects, work is stopped, or a new session starts.
The export uses Console's recorded QMD source and adds an R setup chunk to open the bundled Parquet files.
It selects knitr even for SQL-only or Python-only conversations, because the setup uses R.
When you render the report, each SQL cell runs once in DuckDB.
The report keeps the final statement's result in memory and displays up to ten rows.
R cells can retrieve that result with `.console$sql_last_result()` and Python cells can reuse the named R data frame.
If the SQL cell fails or returns no result, the helper raises an error.
If you fetch a result in batches with `.console$sql_last_result(n)`, later batches can have different R row names and pandas indexes in Console and the report.
Console fetches rows from the driver as needed, while the report slices the full result in memory.
Use an explicit key column to identify rows or `.iloc` to select by position within an ordered batch.

Named sessions and restarts produce separate documents (`analysis.qmd`, `analysis-2.qmd`, etc.); render each separately to preserve their independent state.
Table-view queries appear as notes, not executable chunks.
After each answer, the app waits up to five seconds for Console to record it before offering the download.
If the recording falls behind, you can keep chatting and the app checks again after the next answer.
Review the code and prepare its packages before rendering; files created by the agent are not bundled.
Other Console-specific helpers may need adapting for a standalone report.
Download the report before ending the session.

## Concurrent sessions

Run one server process.
Shiny's nonblocking chat stream lets other clients progress while one client waits for a model or executes code.
Each Shiny session creates its own chatlas conversation on the first question.
The app opens an MCP stdio connection and registers Console's `send` tool with chatlas using `Tool.from_mcp()`.
The handshake and tool discovery have a 30-second deadline.
Disconnect, Stop and New session close both the connection and the conversation, even during startup.
Chatlas tool callbacks track analysis state, and ShinyChat renders the returned image objects directly.
Display metadata controls the output cards without changing the results sent to the model.
There is no app-managed pool, slot reuse or conversation limit; configure connection limits in the hosting service.
The model and tool loop has a three-minute deadline per turn, or ten minutes with dynamic packages, and a maximum of sixteen tool calls.

Console manages the sandboxed processes and their temporary storage.
The app removes each conversation's configuration, recordings and package cache after the connection closes.

## Sandbox boundary

Evaluated code uses Console's `read_only` profile with managed temporary storage.
There is no workspace write grant; use R's `tempdir()` or Python's `tempfile` for temporary files.
Direct networking is restricted.
Console starts from an explicit configuration file, clears inherited worker environment variables, and starts R with `--vanilla`.
The server's API key is never passed to Console.
The agent can use all Console tool parameters, including SQL, named sessions, interactive input and, in dynamic sessions, explicit package requests.
Each client can run up to four Console sessions.

By default, sessions use prepared packages, so startup does no package preparation.
Python runs in the app's own environment, which includes the analysis packages in `requirements.txt`.
R uses its installation's libraries and any library in the server's `R_LIBS`; Console's R package preparation is disabled.
Package requests fail in these sessions.

The **Allow package installs** checkbox applies to the next session.
Console then prepares a managed Python environment and R dependencies separately for that client, and accepts explicit requests for additional packages.
Preparation has its own sandbox and can download packages from configured sources; package installation and builds can run code, so use trusted packages and sources.
Each client has its own preparation cache, which is removed when the client disconnects; cold starts can take minutes and substantial disk space.
On the tested macOS host, a client cache reached roughly 1 GiB.
`--warmup` checks R, Python and SQL with prepared packages on the deployment host.

**Deploy on a dedicated service account and a clean filesystem containing only the intended runtime and app files.** Console's read-only base permits host-file reads.
This app denies its private configuration and recordings, common credential paths, and every path supplied with `--private-path`.
Separate Console processes keep each visitor's variables independent.
The app does not add filesystem isolation between clients: temporary files and package caches readable by the service account may also be readable by another client.
Use separate service accounts or containers when mutually untrusted users need that boundary.
It does not discover arbitrary secrets elsewhere on a developer's machine.
Do not mount home directories, production databases, cloud credentials, or unrelated application data into the service.
Create and identify private paths before starting the server; filesystem policy is captured at launch.
A missing explicit `--private-path` is a startup error.

The native runner also constrains subprocesses and retires their process trees.
Use host/container resource limits for CPU, memory, process count, and disk capacity.
The model receives prompts and the tool output it requests, including data and plots.
Treat the model provider as a recipient of that data.

The app has no authentication or billing controls.
Place it behind an authenticated HTTPS reverse proxy with WebSocket support and an appropriate idle timeout.
Bind to loopback unless the deployment network supplies that boundary.

## Deploy

Install the app and pinned Python requirements on a Linux host supported by Console's native sandbox.
Install R, `uv`, and a complete Console build from this revision, including its verified companion, under `/opt/mcp-console`.
Keep runtime executables and packages unwritable by evaluated code.
Copy the app's source files to `/srv/console-chat-demo`, excluding `.runtime` and `.venv`, create its virtual environment, and give the dedicated service account ownership of `.runtime`.
Install the [R packages](deploy/r-packages.txt) as in [Run locally](#run-locally) and make sure the service account can load them with `R --vanilla`.
Set `R_LIBS` in the service environment if you use a separate library.
Check runtime preparation with `run.py --warmup` as that account.

[deploy/console-chat.service](deploy/console-chat.service) is a systemd template for one server process with service-level resource limits.
It reads the API key from `/srv/console-chat-secrets/anthropic.env` and explicitly denies that directory to evaluated code and dependency preparation.
Set that file to mode `0600`, restrict access to the service account, and configure the HTTPS/authentication proxy separately.
The service template is intended for a host/VM; containers must permit the native Linux sandbox's required namespaces and syscalls.
If native sandbox setup fails, fix the host configuration; the app does not retry without enforcement.

## Deploy on Posit Connect

On a Connect server with native execution, the app runs as Shiny content.
Console's bubblewrap sandbox needs Connect to permit unprivileged user namespaces; the app does not run without enforcement.
Build the Linux wheel for this revision with a manual run of the Release workflow, which does not publish.
Stage a copy of the app's source files without `.runtime`, `.venv`, `tests`, and `deploy`.
From the staged directory, download the wheel for your Connect server's architecture.
This example uses x86-64.

```sh
gh run download RUN_ID --name pypi-x86_64-unknown-linux-gnu --dir wheels
```

Add the wheel's relative path, such as `wheels/mcp_console-VERSION-py3-none-manylinux_2_28_x86_64.whl`, to the staged copy of `requirements.txt`.
Use `rsconnect` to create and deploy the manifest.

```sh
uvx --from rsconnect-python rsconnect write-manifest shiny --entrypoint app:app .
python3 PATH/TO/console-chat-demo/deploy/r_manifest.py manifest.json 4.6.1
uvx --from rsconnect-python rsconnect deploy manifest -n SERVER manifest.json
```

Connect installs the Python requirements into the app's environment, including the `mcp-console` and `uv` executables.
[deploy/r_manifest.py](deploy/r_manifest.py) adds the packages in [deploy/r-packages.txt](deploy/r-packages.txt) and their dependencies, as Ubuntu 22.04 binaries from a fixed Package Manager snapshot.
Connect restores them for the requested R version and exposes them through `R_LIBS`, which prepared sessions use.
[.python-version](.python-version) makes the manifest accept any Python 3.13 release the server provides.
Use an R version that the server provides.

Then configure the content:

- Attach an Anthropic integration that uses environment variables.
  When Connect's LLM gateway serves it, Connect injects `ANTHROPIC_BASE_URL` and an ephemeral `ANTHROPIC_API_KEY`; the provider key never enters the content.
- Set `CONSOLE_CHAT_R` to the R executable for the manifest's R version, such as `/opt/R/4.6.1/bin/R`.
  Connect does not put R on Python content's `PATH`.
- Set `CONSOLE_CHAT_RUNTIME` to a directory under `/tmp`, which Connect keeps local and private to each process, instead of the shared, networked app directory.
- Set **Max connections per process** and **Max processes** according to the host's CPU, memory and disk capacity.
- Set `CONSOLE_CHAT_DYNAMIC_PACKAGES=0` to hide the **Allow package installs** checkbox.
  On a fresh Connect host, a dynamic session's first package preparation took about three and a half minutes.
- Set `CONSOLE_CHAT_PRIVATE_PATHS` to a JSON list of Connect paths that evaluated code must not read: `["/opt/rstudio-connect/mnt/job", "/opt/rstudio-connect/mnt/app-data"]`.
  The job directory holds the content's Connect session token.

Connect authenticates viewers, so leave access restricted to the intended users.
Each viewer's sessions still share the server's model budget and host resources.

## Validate

```sh
uv pip install --python .venv/bin/python -r requirements-dev.txt
CONSOLE_CHAT_BINARY="$PWD/../target/release/mcp-console" \
  .venv/bin/python -B -m pytest --basetemp=.runtime/pytest
```

The process tests use a dummy API key and exercise persistent R/Python state, concurrent execution, protected recordings and credentials, read-only working directories, managed temporary writes, and cleanup after disconnect or cancellation against real Console processes.
Browser checks and live model validation are described in [VALIDATION.md](VALIDATION.md).
