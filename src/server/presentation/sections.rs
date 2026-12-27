//! Named prose sections; selection belongs to the captured presentation profile.
//! Each section owns its text. The caller supplies spaces and paragraph breaks.

pub(super) fn builtin_summary(languages: &str) -> String {
    format!(
        "\
        Persistent {languages} REPL for calculations, data exploration and analysis, database \
        queries, debugging, simulations, and plots."
    )
}

pub(super) const REUSE: &str =
    "Reuse objects across calls to inspect results, test hypotheses, and compare approaches.";

pub(super) const DISPLAY: &str = "Results display automatically; supported plots return as images.";

pub(super) const SEND_ORDERING: &str = "\
    Run one cell at a time per session; collect its result before more code. \
    Sessions can run concurrently. \
    Use `control=\"interrupt\"` to interrupt. \
    An error can leave earlier changes in place. \
    Poll without code; do not resubmit. \
    Empty calls poll all sessions; supply `session` to select one.";

pub(super) const POLLING: &str = "\
    Use `timeout_ms=300000` for a long poll of one \
    session; it returns early on completion or input. \
    Avoid repeated short polls such as `timeout_ms=1000`. \
    Defaults: `timeout_ms=60000` (60 seconds), `requirements.action=\"add\"`.";

pub(super) const POLLING_DEFAULT_TIMEOUT: &str = "\
    Calls wait up to 60 seconds; a targeted poll returns early on completion or input. \
    Expiry leaves work running. \
    Default: `requirements.action=\"add\"`.";

pub(super) const OUTPUT: &str = "\
    Execution previews, including status and omission notices, keep the head and tail within 8 KiB. \
    Images have separate limits. \
    A separate notice gives planned session bundle paths on the Console host.";

pub(super) const CUSTOM_CAPABILITIES: &str = "\
    Language fields describe the configured interface; \
    evaluation, display, SQL, and sharing depend on the worker. \
    Console does not supply built-in runtime packages, import hooks, or a default SQL connection. \
    Managed requirements need compatible worker callbacks; Python requirements are unavailable.";

pub(super) const CUSTOM_SELECTED_CAPABILITIES: &str = "\
    Language fields describe the configured interface; evaluation, \
    display, connections, and sharing depend on the worker. \
    Console does not supply built-in runtime packages, \
    import hooks, or a default database connection. \
    Managed requirements need compatible worker callbacks; \
    registry package preparation is unavailable.";

pub(super) const CUSTOM_SWITCHING: &str =
    "Switch languages when useful, using the worker's capabilities.";

pub(super) const SQL_SELECTION: &str = "\
    For databases and structured files, consider DuckDB \
    SQL first for inspection, joins, and aggregation.";

pub(super) const R_SELECTION: &str =
    "Use R for vectorized data and string operations, statistics, and plots.";

pub(super) const PYTHON_SELECTION: &str =
    "Use Python when its libraries or format-specific parsing simplify the task.";

pub(super) const SWITCHING: &str = "\
    Choose whichever language makes each step easiest to \
    express, even when earlier steps used another language.";

pub(super) fn bridge_workflow(languages: &str) -> String {
    format!(
        "\
        Switch between {languages} cells, reusing results through the \
        language bridges, or use reticulate within an R cell to \
        combine R expressions with Python objects and function calls. \
        For example, read a specialized format with a Python library, then continue with an R data \
        frame to transform or summarize the data, fit a statistical model, or make a plot."
    )
}

pub(super) const SQL_FILES: &str =
    "DuckDB can query CSV, Parquet, JSON/JSONL file globs, and databases via extensions.";

pub(super) const CUSTOM_R: &str = "Evaluate one complete R cell in the custom worker.";

pub(super) const CUSTOM_PYTHON: &str = "Evaluate one complete Python cell in the custom worker.";

pub(super) const CUSTOM_SQL: &str = "\
    Evaluate one complete SQL cell; the custom worker \
    supplies the connection, dialect, and display.";

pub(super) const R_RUNTIME: &str = "\
    Evaluate one complete R cell in persistent global state. \
    Visible top-level expressions autoprint; leave the primary result last. \
    Load CRAN packages normally through `library()`, `require()`, `requireNamespace()`, \
    `loadNamespace()`, `::`, or `:::`; managed sessions prepare missing packages on first use. \
    Avoid availability probes or `install.packages()`. \
    `?pkg::topic` and `help.search()` print installed help; `vignette()` prints rendered HTML text \
    or labeled UTF-8/ASCII source for other formats. \
    Capture long documentation with `text <- capture.output(print(?pkg::topic))`, \
    then print line ranges with `writeLines()`.";

pub(super) const R_BRIDGE: &str = "Access Python globals through `py$name`.";

pub(super) const R_SQL: &str = "\
    `.console$sql_connection()` returns the active native DBI connection for DBI/dplyr, or a \
    reticulate proxy for another runtime's connection. \
    Call proxy methods with `$` and convert their results with `reticulate::py_to_r()`. \
    Select a user-owned DBI connection or bridged DB-API connection \
    for SQL cells with `.console$sql_connection(connection)`; \
    restore managed DuckDB with `.console$sql_connection(NULL)`.";

pub(super) const R_SQL_NATIVE: &str = "\
    `.console$sql_connection()` returns the active DBI connection. \
    Select a DBI connection with `.console$sql_connection(connection)`. \
    Restore managed DuckDB with `.console$sql_connection(NULL)`.";

pub(super) const R_SQL_RESULTS: &str = "\
    Never disconnect the managed connection; restore it before disconnecting a selection. \
    After R-owned SQL, `.console$sql_last_result(n = 100)` returns a data \
    frame of up to n successive rows, including the original preview first, \
    without re-executing SQL; omit n to materialize all remaining rows. \
    Column types and precision follow the database driver. \
    Cleanup is automatic on exhaustion, replacement, or retrieval failure.";

pub(super) const R_PLOTS: &str = "\
    Default-device plots return as PNGs and finalize at cell \
    end, including after errors; draw each plot in one cell. \
    Explicit devices are not captured. \
    Set persistent dimensions in inches and DPI with \
    `options(console.plot.width_in = ..., console.plot.height_in = ..., console.plot.dpi = ...)`.";

pub(super) const R_SCRIPT: &str = "\
    For a reusable R script, include imports, data inputs, and `#| packages:`/`#| r-version:` \
    metadata for `ir run script.R`, which starts without live Console objects.";

pub(super) const PYTHON_RUNTIME: &str = "\
    Evaluate one complete Python cell in persistent `__main__` state. \
    The final visible expression autoprints; leave the primary result last.";

pub(super) const PYTHON_EXPLICIT: &str = "\
    Declare dependencies with `requirements.python` before \
    importing them; preparation can accompany the cell. \
    Import names may differ from distribution names.";

pub(super) const PYTHON_IMPLICIT: &str = "\
    Import packages normally; managed sessions prepare missing PyPI distributions on first import. \
    Import names may differ from distribution names.";

pub(super) const PYTHON_FIXED: &str = "\
    Only startup dependencies are prepared; later `requirements.python` \
    changes and automatic import preparation are disabled.";

pub(super) const PYTHON_INSTALLED: &str =
    "Use installed packages in the selected environment; `requirements.python` is unavailable.";

pub(super) const PYTHON_BRIDGE: &str = "Access R globals and call functions through `r.name`.";

pub(super) const PYTHON_SQL: &str = "\
    Select a user-owned DB-API connection or bridged DBI connection \
    for SQL cells with `_console.sql_connection(connection)`; \
    restore managed DuckDB with `_console.sql_connection(None)`.";

pub(super) const PYTHON_SQL_NATIVE: &str = "\
    `_console.sql_connection()` returns the active native Python connection. \
    Select a DB-API connection with `_console.sql_connection(connection)`. \
    Restore managed DuckDB with `_console.sql_connection(None)`.";

pub(super) const PYTHON_SQL_RESULTS: &str = "\
    After Python-owned SQL, `data = _console.sql_last_result(n=100)` retrieves \
    up to n successive native rows, including the original preview first, \
    without re-executing SQL; omit n to materialize all remaining rows. \
    It returns a dictionary with `rows` and ordered `columns`, without requiring pandas. \
    Optional `pandas.DataFrame(data[\"rows\"], columns=data[\"columns\"])` \
    conversion follows pandas' type rules. \
    Cleanup is automatic on exhaustion, replacement, or retrieval failure; connections stay open.";

pub(super) const PYTHON_SQL_R: &str = "\
    For R-owned DuckDB, bind Python frames to an R name through `r` before querying. \
    `_console.sql_connection()` returns the active native \
    Python connection, or an opaque R DBI handle. \
    Pass that handle to R functions, for example \
    `r['DBI::dbGetQuery'](_console.sql_connection(), 'SELECT 42 AS answer')`.";

pub(super) const PYTHON_SQL_BRIDGED: &str = "\
    `_console.sql_connection()` returns the active native Python connection, or an opaque bridged \
    handle for another runtime's connection. \
    Pass bridged handles back to that runtime's functions.";

pub(super) const PYTHON_SQL_FRAMES: &str = "\
    To query frames on Python-owned DuckDB, register them with \
    `_console.sql_connection().register(name, frame)` (globals are not scanned).";

pub(super) const PYTHON_PLOTS: &str = "\
    `matplotlib.pyplot.show()` returns open figures as PNGs immediately and closes them. \
    At cell end, even after errors, remaining open figures \
    return as PNGs and close; `show()` is optional. \
    Closing an unshown figure suppresses capture.";

pub(super) const PYTHON_R_PLOTS: &str = "R plots through `r` follow the R plot rules.";

pub(super) const SQL_RUNTIME: &str = "\
    Evaluate one complete SQL cell through the active connection. \
    Managed DuckDB keeps a persistent catalog. \
    Results are bounded table previews that abbreviate \
    long text cells; query focused subsets or aggregates.";

pub(super) const SQL_FETCH: &str = "\
    Retrieve data without replay through `.console$sql_last_result(n = 100)` or \
    `_console.sql_last_result(n=100)` in the connection's owning language.";

pub(super) const SQL_ROWS: &str = "\
    Each call consumes successive rows, starting with the \
    original preview; omit n to materialize all remaining rows. \
    Cleanup is automatic on exhaustion, another SQL cell, \
    connection selection, or a retrieval error or interrupt. \
    A partially consumed result can hold database resources and locks. \
    Before direct connection use, finish retrieval or \
    select that connection again to discard unread rows.";

pub(super) const SQL_TRANSFER: &str = "Transfer retrieved data using the existing language bridge.";

pub(super) const SQL_DRIVER: &str = "The selected driver supplies its own SQL dialect and types.";

pub(super) const SQL_R: &str = "\
    With R-owned managed DuckDB, query R data frames by name; DuckDB tables/views take precedence. \
    Use DBI from an R cell for commands requiring the statement interface.";

pub(super) const SQL_OPERATIONS: &str = "\
    Managed conveniences/extensions apply only to DuckDB. \
    Read JSON/JSONL file globs as tables, including \
    nested fields, with `read_json('data/*.json*')`. \
    Read SQLite with `ATTACH 'path' AS name (TYPE sqlite, READ_ONLY)`. \
    With a sandbox, attach existing DuckDB databases outside \
    writable paths using `ATTACH 'path' AS name (READ_ONLY)`. \
    Use `SHOW TABLES`, `DESCRIBE`, `SUMMARIZE`, or `EXPLAIN`; CLI dot commands are not supported.";

pub(super) const TIMEOUT: &str = "\
    Wait for output for up to this many milliseconds (default 60,000). \
    Use `timeout_ms=300000` with `session` for a long poll; it \
    returns early when that session finishes or needs input. \
    An empty call without session polls all sessions concurrently \
    within this budget and can wait for other busy sessions. \
    Avoid repeated short polls such as `timeout_ms=1000`. \
    `0` returns without waiting for completion. \
    Expiry returns available output while work continues. \
    This is a wait budget, not cancellation or a whole-call deadline: preparation and control can \
    exceed it; standalone preparation has no timeout.";

pub(super) const CONTROL: &str = "\
    Apply control before same-call stdin/code. \
    `interrupt` requests a cooperative interrupt and cancellation \
    of dependency preparation, preserving live state. \
    A following cell runs only if prior work stops.";

pub(super) const RESTART: &str = "\
    `restart` discards live interpreter, database, debugger, and \
    unread-input state; same-call stdin/code go only to the replacement.";

pub(super) const RESTART_SELECTED: &str = "\
    `restart` discards live state, including debugger and unread \
    input; same-call stdin/code go only to the replacement.";

pub(super) const STDIN: &str = "\
    Send stdin alone to answer an active read, prompt, or debugger. \
    UTF-8 text is queued exactly; no newline is added, so \
    line input normally needs a trailing `\\n`. \
    Empty text queues nothing. \
    With a cell, input queues before code; an already waiting read \
    may consume it first, including while interrupted work unwinds. \
    Unread input can satisfy later reads; restart discards it.";

pub(super) const CLIENT_PROFILE: &str = "\
    The sandbox base comes from Codex metadata on the first \
    send, or the configured fallback (default: read_only). \
    Missing metadata is silent; malformed metadata warns on server stderr. \
    Explicit Console permissions apply to the selected base. \
    Full access disables Console's sandbox. \
    Reconnect to change client permissions. \
    Package preparation has separate permissions unless \
    sandboxing is disabled; use only trusted dependencies.";

pub(super) const NO_SANDBOX: &str = "\
    Evaluated code runs without a sandbox, with the server's \
    permissions, including filesystem and network access. \
    Package preparation may execute installation or build code; use only trusted dependencies.";
