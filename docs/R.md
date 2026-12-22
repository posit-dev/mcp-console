# Use Console from R

The `mcp.console` package adds Console's persistent R, Python, and SQL workbench to an ellmer chat.
The client runs in your R session; the agent's analysis runs in Console.
For a complete Shiny app and instructions for deploying it to Posit Connect, see [Build a Shiny app with ellmer](SHINY.md).

## Add Console to a chat

Install the package, including its declared development dependencies on ellmer and S7:

```r
pak::pak("github::posit-dev/mcp-console/r")
```

By default, Console's worker and package resolver inherit the calling R session's environment, including any provider keys.
The [read-only sandbox](SANDBOX.md#default-permissions) also lets the worker read files your account can read.

The following example turns off inheritance, skips R startup files and blocks the worker from reading ellmer's configuration directory, which can contain saved credentials.
Passing an explicit `config` skips global and project configuration files.

The example creates ellmer's directory if needed.
On Linux, the worker may be able to read credentials in a directory created after launch.
Using the absolute path keeps the rule in effect when Console starts in a different directory.

```r
library(ellmer)
library(mcp.console)

ellmer_dir <- tools::R_user_dir("ellmer", "config")
if (!dir.exists(ellmer_dir)) {
  stopifnot(dir.create(ellmer_dir, recursive = TRUE, mode = "0700"))
}
ellmer_dir <- normalizePath(ellmer_dir, mustWork = TRUE)

config <- ConsoleConfig(
  inherit_environment = FALSE,
  environment = c(HOME = path.expand("~"), PATH = Sys.getenv("PATH")),
  r = list(vanilla = TRUE),
  sandbox = list(filesystem = list(deny = ellmer_dir))
)

chat <- chat_openai()
tools <- console_tools(config = config)
chat$register_tools(tools)
chat$chat("Explore mtcars with Console. Keep the data for follow-up.")
```

With inheritance off, supply an absolute `HOME` for the [default package cache](ENVIRONMENT.md#cache-and-data-locations) and a `PATH` where child processes can find tools such as `uv`.
Add other private files or directories to `deny`, including any `.Renviron` files that contain keys.
The [package resolver](PACKAGE_CONFIGURATION.md#preparation-permissions) has separate permissions and can still read these files by default.

The tools share one Console connection.
Keep them available while the chat is using them.
`console_tools()` discovers every advertised tool without requiring a particular name.
For dependent calls through `chat$chat_async()`, select `tool_mode = "sequential"`.

The first reply for a [session bundle](API.md#session-bundle-paths) includes a separate text object with planned source and report paths on the Console host.
The files may still be in progress.
When a requirements inspection includes this notice, the complete JSON declaration follows it in a separate text object.

`console_tools()` uses Console on `PATH` or launches the latest published release through `reticulate::uv_run_tool()`.
If the executable rejects an option such as `deny_if_exists`, [check which version the R package uses](../r/README.md#select-console).

## Choose the workspace and settings

Pass `project` to select the directory where Console starts.
The directory must already exist.
Relative paths in Console use this directory without changing the calling R session's working directory.

To allow ordinary project writes while keeping the credential restrictions above, choose the `workspace` profile before launching Console.
In the chat example, replace `tools <- console_tools(config = config)` with these two lines.

```r
config@sandbox@profile <- "workspace"
tools <- console_tools(config = config, project = "/path/to/project")
```

Continue with `chat$register_tools(tools)` as above.
Network access is configured separately.

Without an explicit `config`, as in `console_tools(project = "/path/to/project")`, Console discovers global and project configuration files.
`ConsoleConfig()` accepts named fields or a parsed mapping, such as `ConsoleConfig(yaml12::read_yaml("config.yaml"))`.
Use `load_console_config(global_file = ..., project_file = ..., overrides = ...)` to combine selected sources once before launch.
[Configure a Console session](https://posit-dev.github.io/mcp-console/r/articles/configuration/) covers file selection, defaults, and inspecting, editing, saving, and reusing settings.
The [R API](https://posit-dev.github.io/mcp-console/r/reference/) documents the complete configuration interface.

## Work with the session

The shared guides explain [sessions and languages](BUILTIN_RUNTIME.md), [packages and environments](REQUIREMENTS.md), [sandbox capabilities](SANDBOX.md), and [recordings and reports](RECORDING.md).
These describe the same workbench your agent uses from R.

[Build a data assistant](BUILD.md#build-a-data-assistant) shows how to change the descriptions, languages, and parameters the agent sees.
For a complete analysis example, see [Giving an agent an R session](https://posit-dev.github.io/mcp-console/r/articles/autonomous-report/).
