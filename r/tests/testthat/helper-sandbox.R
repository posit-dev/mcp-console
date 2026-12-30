sandbox_test_binary <- function() {
  binary <- Sys.getenv("MCP_CONSOLE_TEST_BINARY")
  skip_if(!nzchar(binary), "Set MCP_CONSOLE_TEST_BINARY to the checkout binary")
  normalizePath(binary, mustWork = TRUE)
}

sandbox_test_python <- function() {
  command <- if (.Platform$OS.type == "windows") "python" else "python3"
  path <- Sys.which(command)
  skip_if(!nzchar(path), "Existing Python test requires a Python interpreter")
  unname(path)
}

sandbox_test_r <- function() {
  file.path(R.home("bin"), if (.Platform$OS.type == "windows") "R.exe" else "R")
}

# Successful tool results are ContentToolResult wrappers; requirements
# responses stay plain ContentText. Extract the text of either.
result_text <- function(result) {
  if (S7::S7_inherits(result, ellmer::ContentToolResult)) {
    result <- result@value
  }
  if (is.list(result)) {
    expect_length(result, 2L)
    expect_bundle_notice(result[[1L]])
    result <- result[[2L]]
  }
  result@text
}

inspect_requirements <- function(send) {
  deadline <- Sys.time() + 600
  text <- result_text(send(requirements = list(action = "get"), timeout_ms = 0))
  while (endsWith(text, "[worker starting]")) {
    remaining <- as.numeric(difftime(deadline, Sys.time(), units = "secs"))
    stopifnot(remaining > 0)
    # This is the public readiness poll. Each call waits for startup rather
    # than parsing a pending notice as a JSON requirements declaration.
    text <- result_text(send(
      requirements = list(action = "get"),
      timeout_ms = as.integer(1000 * min(60, remaining))
    ))
  }
  jsonlite::fromJSON(text)
}

require_sandbox_execution <- local({
  results <- new.env(parent = emptyenv())
  function(binary) {
    if (.Platform$OS.type != "windows") {
      return(invisible(NULL))
    }
    result <- results[[binary]]
    if (is.null(result)) {
      directory <- tempfile("mcp-console-mxc-probe-")
      stopifnot(dir.create(directory))
      on.exit(unlink(directory, recursive = TRUE), add = TRUE)
      result <- processx::run(
        binary,
        c(
          "sandbox",
          "--no-config",
          "--",
          normalizePath(
            file.path(Sys.getenv("SystemRoot"), "System32", "cmd.exe"),
            mustWork = TRUE
          ),
          "/d",
          "/c",
          "echo MXC probe executed"
        ),
        wd = directory,
        env = c("current", MCP_CONSOLE_HOME = file.path(directory, "home")),
        error_on_status = FALSE,
        timeout = 30000
      )
      if (result$status == 0L) {
        stopifnot(
          trimws(result$stdout) == "MXC probe executed",
          !nzchar(result$stderr)
        )
      } else {
        # Only unavailable MXC permits skipping; policy, installation, and
        # workload errors must still fail acceptance.
        if (
          result$status != 1L ||
            nzchar(result$stdout) ||
            !grepl(
              "MXC is unavailable on this executor;",
              result$stderr,
              fixed = TRUE
            )
        ) {
          stop(result$stderr)
        }
      }
      results[[binary]] <- result
    }
    if (result$status != 0L) {
      if (Sys.getenv("MCP_CONSOLE_TEST_REQUIRE_MXC") == "1") {
        stop(result$stderr)
      }
      skip(trimws(result$stderr))
    }
    invisible(NULL)
  }
})

with_sandbox_directory <- function(code) {
  directory <- tempfile("mcp-console-sandbox-test-")
  stopifnot(dir.create(directory))
  old <- setwd(directory)
  old_home <- Sys.getenv("MCP_CONSOLE_HOME", unset = NA_character_)
  Sys.setenv(MCP_CONSOLE_HOME = file.path(directory, "console"))
  on.exit(
    {
      if (is.na(old_home)) {
        Sys.unsetenv("MCP_CONSOLE_HOME")
      } else {
        Sys.setenv(MCP_CONSOLE_HOME = old_home)
      }
      setwd(old)
      unlink(directory, recursive = TRUE)
    },
    add = TRUE
  )
  force(code)
}

with_console_config_probe <- function(
  code,
  fixture = "console-config-probe.R"
) {
  skip_on_os("windows")
  directory <- tempfile("mcp-console-mcp-probe-")
  stopifnot(dir.create(directory))
  on.exit(unlink(directory, recursive = TRUE), add = TRUE)
  path <- file.path(directory, "console probe")
  record <- file.path(directory, "argv")
  fixture <- normalizePath(test_path("fixtures", fixture))
  writeLines(
    c(
      "#!/bin/sh",
      paste(
        "exec",
        shQuote(file.path(R.home("bin"), "Rscript")),
        "--vanilla",
        shQuote(fixture),
        shQuote(record),
        '"$@"'
      )
    ),
    path
  )
  Sys.chmod(path, "0755")
  code(path, record)
}
