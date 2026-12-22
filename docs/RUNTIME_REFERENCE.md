# Language behavior

This page documents how R, Python, and SQL code behaves inside Console, including language helpers, SQL results, plots, and output.
The behavior applies whether you connect through an MCP client, R, or Python.
Start with [Sessions and languages](BUILTIN_RUNTIME.md) for a guided introduction.

Each [session](API.md#named-sessions) retains its globals, imports, options, database state, and unread input between cells.
Errors can leave earlier changes in place; restart or worker loss discards live language state.
Submit one complete cell at a time and collect its result before submitting the next.
The [`send` reference](API.md) owns polling, input, controls, and session lifetime.

[Languages and startup](RUNTIME_CONFIGURATION.md) covers interpreter selection, and [Package settings](PACKAGE_CONFIGURATION.md) covers preparation.
Language visibility changes tool fields, not the availability of a SQL provider.

## Memory guard

Console checks the worker process tree's resident memory every five seconds, including while the session is idle.
If its combined resident memory exceeds 90% of total physical host RAM, Console forcibly stops the worker.
The client receives a memory-limit banner with the observed usage and advice to use a smaller dataset or process data in chunks.
An idle session retains this explanation until the next call.
Live objects are lost, and replacement follows the ordinary worker cleanup and recovery rules.

The limit uses total physical RAM, not the RAM currently free, and is enabled without configuration.
Accounting includes the worker launcher and observable descendants; shared resident pages can be counted in more than one process.
The guard does not reserve memory or enforce a container's lower memory limit.
Allocations between checks, other applications, or descendants no longer observable in the process tree can still exhaust memory.
Package preparation runs separately and is outside this guard.
With the sandbox enabled, the native runner retains responsibility for descendant cleanup; `--no-sandbox` stops only the direct worker.

## R

R cells run in persistent global state with native console behavior.
Every visible top-level expression can autoprint.
The whole cell is parsed before evaluation, so a parse error runs none of it.
Evaluation or print errors preserve earlier effects and normally leave the worker usable.

R owns its normal startup files and workspace restoration; see [Native R startup](RUNTIME_CONFIGURATION.md#native-r-startup).
Console supplies transport, interrupt, graphics, and documentation output integration.
R event handlers, including `later` callbacks, can run while idle and produce output collected by a later call.

Use ordinary package-loading operations.
In managed implicit mode, reached missing-package loads can prepare dependencies without rerunning the cell.
A sandboxed R worker also has a temporary writable library; manual installations there last only for that worker and remain subject to permissions.

### Installed documentation

Use ordinary R help calls such as `?stats::lm`, `help("lm", package = "stats")`, `??lm`, or `help.search("linear models")`.
Help pages, search results, package indexes, and vignette listings print through Console's text output.
R retains its lookup and ambiguous-topic selection behavior; answer a selection prompt through `stdin`.

Capture a long page and print the lines you need:

```r
text <- capture.output(print(?stats::lm))
writeLines(text[80:120])
```

`vignette()` prints readable text from an installed HTML vignette, including its evaluated results.
The vignette object's rendered-artifact metadata selects the file; Console does not execute its source or render it again.
The text preserves document structure, code, simple tables, links, captions, and image alt text.
It omits scripts, styles, image pixels, and JavaScript-dependent content; linked assets are not fetched.
To inspect an original figure, locate the installed HTML with `file.path(x$Dir, "doc", x$PDF)` from the retained vignette object and inspect its image references.
Use client image tools or [ordinary plot capture](#plots-and-images) to inspect those figures.
Assignment stays quiet, so you can retain the ordinary vignette object and print it later.
Use `capture.output(print(vignette("topic", package = "pkg")))` to capture its text and print selected line ranges with `writeLines()`.

PDF-only, source-only, and other non-HTML vignettes retain the installed source view, labeled `Vignette source:`.
That view omits evaluated results and figures; source must be installed as UTF-8 or ASCII.
HTML contents must be UTF-8; conversion failures and missing source are errors.

Console installs text help and pager defaults after native R startup, once per worker.
Later changes to R options or print methods remain in effect until restart.
Custom pagers receive converted HTML through `file.show()` with its standard encoding behavior and `delete.file = TRUE`.
A pager that returns before reading the file must remove it after use.

## Python

Python cells execute in persistent `__main__.__dict__`; the final expression is displayed.
The whole cell is compiled before execution.
Ordinary exceptions print a traceback and leave the worker usable.
An uncaught main-thread `SystemExit` terminates the worker.

Console supplies `r` and `_console.sql_connection()` through Python's builtins; attaching reticulate may also bind `r` in `__main__`.
Other modules, such as `os`, `sys`, and `tempfile`, require imports.
Later setup and interrupt recovery preserve user bindings; restart creates a fresh workspace.

Startup hooks run before cells, and attaching reticulate later preserves the running interpreter and its objects.
The working-directory import entry follows `os.chdir()`.
Managed implicit mode can resolve reached missing imports; existing environments require preinstalled packages.

Console does not provide a notebook event loop.
Manage asynchronous work explicitly.
Background threads and subprocesses can produce raw output, but managed dependency resolution is restricted to the owning interpreter thread.
Prepare packages before starting such work.

## R and Python interoperability

Reticulate supplies the bridge; see the [language guide](BUILTIN_RUNTIME.md#r-and-python-interoperability) for data-transfer examples.

Python globals are available from R through `py$name`.
Attribute access attaches the bridge on demand; loading reticulate or reading its `py` proxy alone need not initialize it.
Conversion follows reticulate's rules.
Objects and proxies do not survive worker replacement.

Console attaches four R helpers in `tools:mcp-console`:

| Helper            | Reticulate function           | Purpose                                 |
| ----------------- | ----------------------------- | --------------------------------------- |
| `py_import()`     | `reticulate::import()`        | Import a Python module.                 |
| `py_eval()`       | `reticulate::py_eval()`       | Evaluate a Python expression.           |
| `py_run_string()` | `reticulate::py_run_string()` | Run Python statements.                  |
| `py_require()`    | `reticulate::py_require()`    | Inspect or declare Python requirements. |

These aliases preserve reticulate's arguments, return values, and conversion rules.
Import, evaluation, and execution use Console's shared Python interpreter and state.
Installing or inspecting the helpers does not initialize Python, and ordinary R definitions can mask them.

For help, use `help("import", package = "reticulate")` for `py_import()`.
The other helpers use their matching reticulate help topics, for example `help("py_run_string", package = "reticulate")`.

When reticulate provides `py_require()`, calling it without arguments returns the current R-side Python declarations.
Evaluated declarations can authorize preparation under managed Python's `explicit` and `implicit` policies.
The [`send` reference](API.md#python-declarations-from-r) owns acceptance, live changes, and restart requirements.

Ordinary Python does not need to attach reticulate, and R can run without Python.
Console can start the selected Python interpreter even when R cannot load reticulate or the installed version lacks the hooks Console uses for interoperability.
If [native R startup](RUNTIME_CONFIGURATION.md#native-r-startup) initializes Python first through an incompatible version of reticulate, Console cannot verify the running interpreter.
R remains usable.
To run Python cells, remove the call that initializes Python from R startup and restart the session.

With an incompatible version, calls to `py_import()`, `py_eval()`, and `py_run_string()` report a bridge error.
Accessing attributes or items through `r`, Console's `py` proxy, or `reticulate::py` reports the same error.

Console installs these checks after native R startup, so they also apply to later imports of `py`.
If R attaches reticulate or a package imports `py` during startup, those earlier bindings can retain reticulate's original behavior.
For example, with reticulate 1.46 and managed Python, reading `py$answer` through an earlier binding can return `NULL` even when `answer` exists in Python.

For managed Python, `py_require()`, when available, shows the requirements Console accepted but cannot change them.
If reticulate lacks `py_require()`, [inspect the requirements](API.md#inspecting-and-replacing-requirements) by sending `{"requirements":{"action":"get"}}`.

## SQL and DuckDB

Managed SQL uses one in-memory DuckDB connection and persistent catalog.
R owns the default through DBI when available; otherwise Python owns it through DB-API.
No setup cell is required.
Missing optional providers can be prepared on demand in managed sessions.
A user-selected connection can provide SQL without DuckDB.

Console supports DuckDB 1.x and 2.x.
The default package request is bare `duckdb`, so the selected R or Python package resolver chooses the release; Console does not pin a major version.

With R-owned DuckDB, unqualified names can refer to R global data frames; a table or view with the same name takes precedence.
Views can observe later rebinding of an R name.
To query a Python frame through this provider, first assign it to an R global.

In R DuckDB 2.0.1, querying a view over an R data frame fails with a missing-table error.
Use R DuckDB 2.0.0 for that workflow until a release fixes the [driver regression](https://github.com/duckdb/duckdb-r/issues/3089).

With Python-owned DuckDB, register frames explicitly:

```python
_console.sql_connection().register("measurements", frame)
```

Here `frame` is an existing Python data frame.
Python globals are not automatically scanned into the SQL catalog.
DuckDB CLI dot commands are not supported.
Use read-only attachment for databases outside writable sandbox paths.

### Select a native connection

R exposes `.console$sql_connection()` and Python exposes `_console.sql_connection()`:

| Argument                | Result                                                         |
| ----------------------- | -------------------------------------------------------------- |
| Omitted                 | Return the active connection, bridged when needed.             |
| DBI / DB-API connection | Select it for later SQL cells, including a bridged connection. |
| `NULL` / `None`         | Restore the session's managed default.                         |

Select SQLite from Python:

```python
import sqlite3

connection = sqlite3.connect(":memory:")
_console.sql_connection(connection)
```

Or from R:

```r
connection <- DBI::dbConnect(RSQLite::SQLite(), ":memory:")
.console$sql_connection(connection)
```

The latest selection controls SQL.
Either helper can retrieve or select a connection from either runtime through reticulate.
Retrieving it preserves the selection and any unread SQL result.
The connection keeps its native interface.

For a Python connection, R returns a reticulate proxy.
Select the Python `connection` above from R, call its methods, and convert the returned rows explicitly:

```r
.console$sql_connection(py$connection)
connection_proxy <- .console$sql_connection()
rows <- connection_proxy$execute("SELECT 42 AS answer")$fetchall()
reticulate::py_to_r(rows)
```

For an R DBI connection, Python returns an opaque handle (`PyCapsule`).
Pass it to R functions through `r`:

```python
_console.sql_connection(r.connection)
connection_handle = _console.sql_connection()
r["DBI::dbGetQuery"](connection_handle, "SELECT 42 AS answer")
```

The R function operates on the original DBI connection.
The handle has no DB-API methods.

For some drivers, reticulate converts `r.connection` to a Python value such as a list.
In that case, select the connection in R with `.console$sql_connection(connection)` first.
In Python, save `connection_handle = _console.sql_connection()` and use that handle for R calls or to select the connection again.

User connections remain user-owned.
Reset does not close them, commit their transactions, or discard the managed catalog.
Do not disconnect Console's managed connection.
A closed selected connection remains selected and reports its driver's errors until reset or reselection.

The driver owns SQL dialect, transaction behavior, and type mappings.
Console submits the complete source without retrying through another execution method.
Use DBI's statement interface directly from R when the driver requires it.

[Session startup source](RUNTIME_CONFIGURATION.md#session-startup-source) can select a connection before cells run.
Reset does not rerun that source; restart does and may repeat its side effects.

### Result previews

SQL previews show at most 20 rows and 12 columns, with long values shortened.
They do not count the complete result.
The whole-response text budget can shorten them further.
A preview is not a data export: fetch and save results explicitly when you need the complete dataset.

On a selected R DBI connection, list previews reflect the R values returned by the driver.
At each level, non-`NULL` elements must share an R type.
For lists with mixed types, such as DuckDB `[1::VARIANT, FALSE::VARIANT]`, use `DBI::dbGetQuery()` directly in R.

### Retrieve the last SQL result

After inspecting a SQL preview, retrieve its result in the connection's owning language:

```r
first <- .console$sql_last_result(n = 100)
rest <- .console$sql_last_result()
```

```python
first = _console.sql_last_result(n=100)
rest = _console.sql_last_result()
```

Retrieval starts at the beginning of the SQL result; each call consumes up to `n` successive rows.
Retrieved data includes every column and the complete values abbreviated or omitted from the preview, using the driver's type conversions.
The SQL is never replayed.

Omitting `n`, or passing `NULL` / `None`, materializes **all remaining rows** in memory.
A nonnegative whole number limits the rows fetched and materialized by that call; zero returns an empty result without advancing it.
There is no rewind operation.
After exhaustion, subsequent calls return empty results.
Column names, including duplicates, remain available for empty results; R data frames also retain their column types.

Return types follow the owning provider:

| Provider                                | Returned data                                                               |
| --------------------------------------- | --------------------------------------------------------------------------- |
| R DBI, including managed DuckDB         | A data frame using the driver's R column conversions                        |
| Python DB-API, including managed DuckDB | A dictionary with `rows` (native driver rows) and `columns` (ordered names) |

Managed DuckDB returns BIGINT and DECIMAL as numeric columns, which may lose precision; nested values become list or data-frame columns.
Configure driver type options when creating a [native connection](#select-a-native-connection), before selecting it for SQL cells.
For example, `DBI::dbConnect(duckdb::duckdb(), bigint = "integer64")` enables DuckDB's `bit64::integer64` columns.
Python retrieval requires no dataframe package.
If pandas is installed, `pandas.DataFrame(data["rows"], columns=data["columns"])` follows pandas' conversion rules.
Use the [R/Python bridge](#r-and-python-interoperability) to transfer retrieved data between languages.

Console fetches more rows on demand; database engines and drivers may buffer additional data internally.
The row limit bounds Console's retrieval, not those driver allocations or the size of individual values.
Returned data belongs to the caller and remains usable after cleanup or another SQL cell.

#### Result lifetime

Only the latest SQL cell's result is available, in its owning language.
Another SQL cell discards it before execution, even if the new SQL fails.
Selecting a connection, including the same connection or a reset, also discards it.
Calling the function when no result is available raises an error.

Cleanup is automatic on exhaustion, replacement, a fetch error or interrupt, and restart or worker loss.
Unrelated language errors and interrupts preserve an idle result.
Retrieval uses ordinary R/Python polling and interruption; an observation timeout does not cancel it.
Cleanup does not close a selected connection or commit or roll back its transaction.

Unread results can hold database resources and locks until exhaustion, replacement, or restart; dropping returned data does not discard unread rows.
Some drivers need an additional fetch to establish exhaustion.
Python DuckDB releases its native result when Console discards it, completing any pending writes without fetching their remaining rows.

Before using the connection directly from R or Python, finish retrieval or select the same connection again to discard unread rows.
For queries submitted directly through Python DuckDB 2.x, fetch until no rows remain (or use `fetchall()`) before other operations such as registering a frame on that connection.
Direct connection use while a result is pending is unsupported: it can invalidate the result without Console detecting the change.

## Plots and images

R's managed device returns PNG pages and finalizes open pages at cell end, including after language errors.
A later cell cannot add layers to a finalized plot.
Defaults are 800 × 600 pixels at 96 DPI.
Set persistent dimensions in inches and resolution:

```r
options(
  console.plot.width_in = 16,
  console.plot.height_in = 10.5,
  console.plot.dpi = 100
)
```

Explicit user devices are neither closed nor captured.
Native R startup happens before the managed device attaches, so its plots use R's native device.

Python displays a final-expression object as a PNG when its `_repr_png_()` method returns PNG bytes.
For example, a Pillow image can be the last expression in a cell.

```python
from PIL import Image

Image.open("table.png")
```

No matplotlib figure is needed for this display.
Assignment stays quiet, and successful image display updates `builtins._` to the displayed object.
If `_repr_png_()` returns `None`, the object uses ordinary text display.
Classes and objects that supply the method only through `__getattr__` keep their ordinary text display.
Other return types and errors raised by the method produce a normal cell traceback.
A custom `sys.displayhook` takes precedence over PNG display.

Python also captures open pyplot figures at cell end, including after an exception, and then closes them.
`plt.show()` captures immediately and closes figures; calling it is optional.
`plt.pause()` captures frames while keeping figures open.
`savefig()` does not suppress capture, but closing an unshown figure does.
Figures outside pyplot are not captured.

An inherited `MPLBACKEND` is respected; otherwise Console uses Agg.
Matplotlib configuration can be read from the host.
Cache writes use private storage in `sandbox.tempdir: managed`; other modes retain normal library cache selection.
These plot rules also apply across the reticulate bridge.

## Output and notices

Language warnings and errors are ordinary console output.
Preparation, transport, and protocol failures are MCP tool errors.
[MCP results](API.md#results) defines status notices and [Calls and session lifetime](API.md#calls-and-session-lifetime) defines readiness, replacement, and polling behavior.
[Output limits](API.md#output-limits) and [Recording reference](RECORDING_REFERENCE.md) describe previews, raw logs, and retention.

## Current limitations

Parallel cells require separate sessions.
Console provides no file-read/search tool.
[Recordings](RECORDING_REFERENCE.md) retain activity and output, but cannot restore live state.

Initialize R before starting background threads that access the native process environment; concurrent native environment access during R startup is unsupported.
Partial runtime initialization can require restart.

Platform enforcement and descendant cleanup have explicit [sandbox limits](SANDBOX_CONFIGURATION.md#supported-hosts-and-lifetime-limits).
[Open work](TODO.md) distinguishes unresolved engineering items from deliberately unsupported features.
