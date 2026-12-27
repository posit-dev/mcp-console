# mcp.console

Add a persistent, sandboxed R, Python, and SQL workbench to an [ellmer](https://ellmer.tidyverse.org/) chat.

By default, the agent's code can read environment variables and host files, including saved credentials.
[Use Console from R](https://posit-dev.github.io/mcp-console/r-guide/#add-console-to-a-chat) shows how to limit inheritance and block reads of ellmer's configuration directory.

```r
pak::pak("github::posit-dev/mcp-console/r")

library(ellmer)
library(mcp.console)

chat <- chat_openai()
chat$register_tools(console_tools())
chat$chat("Explore mtcars with the console. Keep the data for follow-up.")
```

The tools share one server connection; keep them reachable while the chat is using them.
For dependent calls through `chat$chat_async()`, select `tool_mode = "sequential"`.

Install the ellmer and S7 development dependencies declared in `DESCRIPTION` with pak/remotes; `R CMD INSTALL` alone does not process `Remotes`.

## Select Console

`console_tools()` uses `mcp-console` on `PATH`, falling back to the latest published release through `reticulate::uv_run_tool()`.
Updating the R package leaves an installed executable unchanged.
If you have an executable on `PATH`, check its version from R before launching it.

```r
binary <- Sys.which("mcp-console")
system2(binary, "--version")
tools <- console_tools(path = binary)
```

Use `path` to select an executable or `version` to select a published release.
The arguments are mutually exclusive.
Pass the same choice to `load_console_config()` and `console_tools()`.

Console 0.4.0 and some older development builds report `deny_if_exists` and `read_only_if_exists` as unknown fields even when the R package accepts them.
To use these options, [build Console from the same revision as the R package](https://posit-dev.github.io/mcp-console/build_from_source/) and select it with `path`.
These [conditional rules](https://posit-dev.github.io/mcp-console/sandbox_configuration/#protect-only-existing-paths) skip paths absent at launch, even if created later.
Use `deny` or `read_only` to prevent the worker from creating missing paths inside a writable directory.
Both work with 0.4.0.
On Linux, a denied path outside the worker's writable directories may still be readable if it first appears after launch.

See [supported platforms](https://posit-dev.github.io/mcp-console/clients/#supported-platforms) for installation requirements.

## Session configuration

With no `config` argument, `console_tools()` loads trusted global and project settings.
Pass a `ConsoleConfig()` to use explicit settings and skip file discovery:

```r
config <- ConsoleConfig(
  r = list(packages = "dplyr"),
  python = ".venv",
  sandbox = list(profile = "workspace", network = "api.example.com")
)
tools <- console_tools(config, project = "/path/to/project")
```

The project and existing Python environment must already exist.
Relative paths use `project`, without changing the caller's working directory.
When R is enabled, Console uses the calling R installation unless `r.executable` selects another.
Console uses the installed packages in an existing Python environment.
To skip R, Python, or SQL, set `enabled = FALSE` in its configuration, for example `ConsoleConfig(python = list(enabled = FALSE))`.

To load files once and edit the result, use `load_console_config()`:

```r
config <- load_console_config(overrides = list(r = list(packages = "dplyr")))
print(config)
tools <- console_tools(config)
```

<span id="discover-configuration-once"></span> <span id="inspect-and-edit-configuration"></span> <span id="existing-callers"></span>

[Configure a Console session](https://posit-dev.github.io/mcp-console/r/articles/configuration/) explains discovery, permissions, editing, and saved settings.
[Giving an agent an R session](https://posit-dev.github.io/mcp-console/r/articles/autonomous-report/) walks through an unattended report.
Both are also installed package vignettes.

## Behavior and safety

Built-in worker permissions allow host reads and private temporary writes, with no worker networking.
The example above adds project writes and access to one hostname.
Dependency preparation has independent permissions and may download packages.
`ConsoleConfig(sandbox = FALSE)` runs with host permissions and lacks the native runner's descendant-cleanup guarantee.
Read [Sandbox and capabilities](https://posit-dev.github.io/mcp-console/sandbox/) before granting more access.

The returned list follows the server's advertised tools and schemas.
For a direct call, select the tool by name, for example `tools$send(r = "1 + 1")`.
See the [send reference](https://posit-dev.github.io/mcp-console/api/) for requirement changes, polling, and controls.

Garbage collection of the last tool requests shutdown and waits up to 15 seconds before forcibly stopping the server process; that fallback does not prove descendant cleanup.
The [R reference](https://posit-dev.github.io/mcp-console/r/reference/) documents the three package functions and their arguments.
The [Console guides](https://posit-dev.github.io/mcp-console/readme/) cover the shared runtime and workflows.
