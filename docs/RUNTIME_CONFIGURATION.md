# Languages and startup

Choose an R installation or Python environment, control native R startup, and select a SQL connection before analysis begins.
[Sessions and languages](BUILTIN_RUNTIME.md) introduces the shared session.
[Package settings](PACKAGE_CONFIGURATION.md) covers startup packages and preparation policies; [Tool settings](TOOL_CONFIGURATION.md#model-visible-languages) controls which languages the model can use.

- [Disable R, Python, or SQL](#disable-languages).
- [Choose a Python environment](#python-environment-selection).
- [Choose an R installation](#r-executable-selection).
- [Control R startup files](#native-r-startup).
- [Select a SQL connection at startup](#session-startup-source).
- [Limit concurrent sessions](#session-limits).

Put these settings in a [configuration file](CONFIGURATION.md).
Relative interpreter paths use Console's launch directory, including when written in a global file; a leading `~` follows the shared [path rules](CONFIGURATION.md#paths).
Settings are captured when the server starts.
Open a new server connection to change them; restarting the runtime does not reload YAML.

## Disable R, Python, or SQL {#disable-languages}

All three are enabled by default.
Set `r.enabled`, `python.enabled`, or `sql.enabled` to `false` to skip that part of Console in every session, including after a restart.

For R alone, use

```yaml
python:
  enabled: false
sql:
  enabled: false
```

For Python alone, disable R and SQL instead.
You can also set the switches on the command line.

```sh
mcp-console serve -c r.enabled=false -c sql.enabled=false
```

SQL needs an enabled interpreter, even when SQL is the only visible source field.
This configuration runs SQL through Python even on a machine with R installed.

```yaml
languages: [sql]
r:
  enabled: false
```

With Python disabled, SQL uses R.
With both interpreters enabled, the [usual provider selection](RUNTIME_REFERENCE.md#sql-and-duckdb) applies.
With SQL disabled, Console skips its connection helpers, managed connections, and automatic DuckDB preparation.
You can still request and use database libraries directly from R or Python.

Console skips discovery, package preparation, and startup for a disabled interpreter.
It ignores installation hints such as `R_HOME`, the calling R installation, and `RETICULATE_PYTHON` for that interpreter.
Remove any explicit executable, Python candidate list or version constraint, and nonempty startup package list for it.
The [startup program](#session-startup-source) needs both SQL and its selected interpreter.
[Warmup](CLI.md#check-your-installation) reports `SKIP (disabled)` for each omitted check.

Use [`languages`](TOOL_CONFIGURATION.md#model-visible-languages) to hide a source field while keeping the provider available.
Use [package resolution](PACKAGE_CONFIGURATION.md#dependency-resolution-policies) to control how an enabled interpreter gets its packages.
For example, `r: {resolution: disabled}` runs R with its installed libraries.
These switches leave [sandbox permissions](SANDBOX.md) unchanged.
Submitted code can still run programs and use libraries within those permissions.

## Limit concurrent sessions {#session-limits}

Set `sessions.max` to limit live sessions on each MCP connection, including `default`:

```yaml
sessions:
  max: 4
```

The value must be a positive integer or `null`.
Omission and `null` mean unlimited; `1` allows only the default session.
The default session reserves a slot for the connection's lifetime, including when its startup fails.
Starting named sessions count toward the limit, and a restart that starts a replacement worker retains the slot.
A stopped named session releases its slot after worker cleanup, and can be started again when capacity is available.
Preparing requirements in a stopped named session occupies a slot until preparation cleanup finishes.
Calls that would exceed the limit fail without running their code; calls to existing live sessions remain available.
See [Named sessions](API.md#named-sessions) for creation, polling, and stopping workers.

## Choose a Python environment {#python-environment-selection}

<span id="python"></span>

Use an existing environment when you want to manage its packages yourself, or managed Python when you want Console to prepare the environment and packages.

The [Python field reference](CONFIGURATION.md#python-environment-selection) lists selection forms and defaults.

By default, Console uses the existing Python interpreter named by `RETICULATE_PYTHON` at launch or prepares managed Python.
Setting only `python: {enabled: true}` leaves the interpreter choice unchanged.
When specifying an environment, put `enabled` alongside `existing`, `managed`, or `first_available`.
With `languages: [r]` and no Python selection, Console skips Python preparation, even when `uv` is on `PATH`.
Python startup code (`startup.language: python`) still requests Python.
R package preparation can still use `uv` to run `ir`.

To use managed Python through reticulate while exposing only R to the model, set `python` to an empty mapping.

```yaml
languages: [r]
python: {}
```

### Use an existing environment

```yaml
python: .venv
```

Existing Python requires CPython 3.10 or newer with a usable shared embedding library.
Console itself needs no third-party Python packages; the standard library is sufficient for standard-library code.
Install the packages your analysis needs in the selected environment, such as pandas, Matplotlib, or `duckdb` for the [Python-owned SQL connection](RUNTIME_REFERENCE.md#sql-and-duckdb).
Console uses the environment as supplied and does not resolve or install its Python packages.

A virtual-environment directory must contain `pyvenv.cfg` and its ordinary `bin/python` or Windows `Scripts/python.exe`.
You can also select the Python executable directly; executable paths preserve virtual-environment identity and symlinks.
On Windows, select a real interpreter or virtual environment, not a Windows App Execution Alias.
Recognized Conda installations are unsupported.

Existing selections accept no package, version, or resolution settings.
An explicit selection overrides launch-time `RETICULATE_PYTHON`.
A broken environment fails rather than falling back to another interpreter.
The session's filesystem and network permissions still apply.

### Managed Python

```yaml
python:
  version: ">=3.12,<3.14"
```

Use a quoted version or constraint string; see the [Python field reference](CONFIGURATION.md#python-environment-selection).

The same fields are accepted under `python.managed` and in a managed fallback candidate.
For `packages` and `resolution` fields in these mappings, see [Package settings](PACKAGE_CONFIGURATION.md#startup-package-declarations).

Managed selection uses uv-managed CPython, rather than selecting a fallback interpreter on `PATH`.
It excludes versions older than CPython 3.10 before ranking available versions or applying constraints.
Without R, managed preparation requires `uv` on the execution host.

Flat and nested managed settings combine under the [configuration merge rules](CONFIGURATION.md#merge-rules); resolved output uses nested paths.
Changing one selection form does not remove incompatible fields inherited from an earlier layer; clear the earlier branch before replacing it when necessary.

### Try environments in order {#first-available-python}

```yaml
python:
  first_available:
    - existing: .venv
    - active_venv
    - managed:
        version: "3.13"
```

| Candidate        | Selection behavior                                                                                                                                                           |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `existing: PATH` | Use that executable or virtual environment when its path exists. An absent path advances to the next candidate; a present but unusable environment fails.                    |
| `active_venv`    | Use the incoming `VIRTUAL_ENV`. An unset or empty value advances to the next candidate; a supplied but unusable environment fails. The launcher must preserve this variable. |
| `managed: {...}` | Use managed Python with the settings above. This candidate must be last.                                                                                                     |

Only absence advances to the next candidate; a broken selection does not.
Exhausting the list is an error.

## Choose an R installation {#r-executable-selection}

<span id="r"></span>

By default, Console discovers an installed R from installation hints and `PATH`.
Select a particular installation with an executable path:

```yaml
r: /opt/R/bin/R
```

The scalar form expands to `r: {executable: PATH}` before configuration layers are merged.
Use a mapping to combine executable selection with startup settings:

```yaml
r:
  executable: /opt/R/bin/R
  vanilla: true
```

The [R field reference](CONFIGURATION.md#r-executable-selection) lists executable, package, and startup settings.

For `r.packages` and `r.resolution`, see [Package settings](PACKAGE_CONFIGURATION.md).

Select an executable or launcher, not an R installation directory, Rscript, or a command with arguments.
An explicit executable overrides installation hints and `PATH` discovery.
The [environment reference](ENVIRONMENT.md#server-paths-and-executable-discovery) covers discovery variables such as `R_HOME`.

Console retains the selected installation across runtime restarts.
If its captured executable or resources change incompatibly, start a new server connection.
Executables and the code they load are trusted inputs; selecting them does not make them immutable sandbox assets.

## Control R startup files {#native-r-startup}

R uses normal native startup by default: environment files, profiles, workspace restoration, `.First()`, and default-package attachment are R's responsibility.
Startup has the session's ordinary permissions.
Console passes `--quiet`, `--interactive`, and `--no-save`, and does not save a workspace at shutdown.

To request R's native `--vanilla` behavior:

```yaml
r:
  vanilla: true
```

This affects the session's R runtime.
Runtime discovery and dependency preparation remain profile-free, so worker `.Rprofile` and `.Renviron` files do not configure the separate resolver.
Use [resolver environment settings](ENVIRONMENT.md#where-to-set-variables) for preparation credentials or mirrors.
See [R startup and libraries](ENVIRONMENT.md#r-startup-and-libraries) for the recognized native variables.

Console attaches its bridges and managed graphics after native startup, so startup plots use R's native device.
A profile diagnostic that R survives does not make the session unusable.
If R fails initialization or is interrupted, fix the startup file externally and explicitly restart; ordinary calls do not retry initialization.
Edits to `.Rprofile` take effect on runtime restart because R reads the file again, even though YAML configuration remains captured for the server connection.

On Windows, if a Python site hook starts R, a call from an R profile back into Python can fail before Console has attached its bridge.
Move that call to the first cell after startup.

On Windows ARM64, reticulate 1.47.0 reports R's architecture as `Unknown` during native R startup and rejects even an explicitly selected ARM64 Python interpreter.
Move calls that initialize Python from `.Rprofile` or `.First()` into your first R cell.
If a default package initializes Python when loaded, remove it from R's default packages and load it in that cell.
A [Console R startup block](#session-startup-source) that selects a SQL connection can also run these calls.

## Select a SQL connection at startup {#session-startup-source}

<span id="session-startup"></span>

Without a `startup` setting, Console opens the managed DuckDB connection on the first SQL query or request for that connection.
Use startup source to create and select a different connection before the first SQL cell:

```yaml
startup:
  language: python
  code: |
    import sqlite3
    connection = sqlite3.connect(":memory:")
    _console.sql_connection(connection)
```

Both `language` and `code` are required; see the [startup field reference](CONFIGURATION.md#tools-and-sessions).

For R, use `language: r`, create a normal DBI connection, and select it with `.console$sql_connection(connection)`.
Python uses a DB-API connection and `_console.sql_connection(connection)`.
The program must finish with a usable, user-created connection selected on that same interpreter.
Retrieving or resetting the managed default does not satisfy startup.

Source runs after runtime helpers are available, once per worker, including after a restart.
It is captured when the server launches; the encoded startup configuration, including escaping, is limited to 32 KiB.
It is not automatically echoed as a submitted cell, but emitted output and errors are visible.
Startup code has ordinary session permissions and can have side effects.

Failure or interruption withholds SQL until explicit restart.
Console does not fall back to managed DuckDB or automatically replay failed startup source.
Restart can repeat earlier side effects.
After successful startup, resetting the connection restores managed DuckDB without rerunning the source.
See [SQL connections](RUNTIME_REFERENCE.md#select-a-native-connection) for connection ownership and reset behavior.
