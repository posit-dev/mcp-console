library(shiny)
library(shinychat)
library(mcp.console)

options(shiny.sanitize.errors = TRUE)

binary <- Sys.getenv("MCP_CONSOLE_BIN")
python <- Sys.getenv("RETICULATE_PYTHON")
use_wheel <- !nzchar(binary) && !python %in% c("", "managed")
if (use_wheel) {
  # Console starts in tempdir(). Resolve the directory, keeping Python's symlink.
  bin <- normalizePath(dirname(python), mustWork = TRUE)
  python <- file.path(bin, basename(python))
  binary <- file.path(bin, "mcp-console")
} else if (!nzchar(binary)) {
  binary <- Sys.which("mcp-console")
}
if (!nzchar(binary) || file.access(binary, 1) != 0) {
  stop(
    "Install mcp-console in the selected Python environment or set MCP_CONSOLE_BIN."
  )
}

# Keep all chats' recordings under the Shiny process's temporary directory.
recordings <- file.path(tempdir(), "console")
dir.create(recordings, mode = "0700", showWarnings = FALSE)
stopifnot(dir.exists(recordings))
private <- c(
  recordings,
  "/opt/rstudio-connect/mnt/job",
  "/opt/rstudio-connect/mnt/app-data",
  file.path(getwd(), ".Renviron"),
  path.expand(c(
    "~/.Renviron",
    "~/.ssh",
    "~/.aws",
    "~/.config",
    "~/.netrc",
    "~/.agents",
    "~/.azure",
    "~/.kube",
    "~/.npmrc",
    "~/.git-credentials"
  ))
)
disabled <- list(enabled = FALSE)
config <- ConsoleConfig(
  languages = "r",
  # Reuse the wheel's environment so Console 0.4.0 won't prepare another one.
  python = if (use_wheel) python,
  r = list(vanilla = TRUE, resolution = "disabled"),
  cache = list(directory = tempdir()),
  inherit_environment = FALSE,
  resolver = list(sandbox = list(network = FALSE)),
  environment = c(
    PATH = Sys.getenv("PATH"),
    HOME = path.expand("~"),
    # Skip reticulate's optional Python environment setup on R-only hosts.
    RETICULATE_USE_MANAGED_VENV = "no",
    R_LIBS = paste(.libPaths(), collapse = .Platform$path.sep)
  ),
  sandbox = list(
    profile = "read_only",
    network = FALSE,
    filesystem = list(deny = normalizePath(private[file.exists(private)]))
  ),
  tool = list(
    description = paste(
      "Run one R cell at a time per session. Plots appear inline.",
      "Reuse the same session for follow-ups. Omit code to poll.",
      "Only installed packages are available. There is no network access."
    ),
    parameters = list(requirements = disabled, timeout_ms = disabled)
  )
)

ui <- bslib::page_fillable(
  title = "NYC flights",
  theme = bslib::bs_theme(primary = "#11695E"),
  fillable_mobile = TRUE,
  tags$style("#chat { min-height: 0; --shiny-tool-card-max-height: none; }"),
  div(
    class = "d-flex align-items-center justify-content-between border-bottom pb-2",
    div(
      class = "d-flex align-items-center gap-2",
      icon("plane-departure"),
      strong("NYC flights"),
      span("2013", class = "text-muted")
    ),
    # Reload in the browser so a pending response can't delay a new chat.
    tags$button(
      type = "button",
      class = "btn btn-default btn-sm",
      onclick = "window.location.reload()",
      icon("plus"),
      "New chat"
    )
  ),
  chat_ui(
    "chat",
    greeting = sprintf(
      r"(## Explore flights from New York City

The data cover %s scheduled departures from JFK, LaGuardia and Newark in 2013. Ask a question, inspect the R code and build on the results.

- <span class="suggestion submit" title="Traffic">Plot flight counts by month. Save the counts as `monthly`.</span>
- <span class="suggestion submit" title="Delays">Which routes had the longest median arrival delays?</span>
- <span class="suggestion submit" title="Weather">Were departures from JFK later on windy days?</span>)",
      format(nrow(nycflights13::flights), big.mark = ",")
    ),
    placeholder = "Ask about flights, delays or weather…",
    footer = "Anthropic receives your messages and R output, including plots.",
    allow_attachments = FALSE,
    enable_cancel = FALSE,
    tool_grouping = "none",
    show_history = FALSE
  )
)

# A cell can interleave printed output and plots. Keep table spacing intact.
output_html <- function(value) {
  if (is.list(value)) {
    tagList(lapply(value, output_html))
  } else if (inherits(value, "ellmer::ContentText")) {
    tags$pre(value@text)
  } else if (inherits(value, "ellmer::ContentImageInline")) {
    tags$img(
      class = "img-fluid",
      alt = "R plot",
      src = paste0("data:", value@type, ";base64,", value@data)
    )
  }
}

request_detail <- function(label, text) {
  if (length(text) && nzchar(text)) {
    tags$details(tags$summary(label), tags$pre(text))
  }
}

# Customize the display without changing what ellmer sends back to the model.
show_results <- coro::async_generator(function(stream) {
  for (item in await_each(stream)) {
    if (inherits(item, "ellmer::ContentToolResult")) {
      args <- item@request@arguments
      item@extra$display <- tool_result_display(
        open = TRUE,
        title = if (is.null(args$session)) {
          "R output"
        } else {
          paste("R output ·", htmltools::htmlEscape(args$session))
        },
        html = output_html(item@value),
        show_request = FALSE,
        footer = tagList(
          request_detail("Note", args$note),
          request_detail("Control", args$control),
          request_detail("R code", args$r),
          request_detail("R input", encodeString(args$stdin, quote = '"'))
        )
      )
    }
    yield(item)
  }
})

server <- function(input, output, session) {
  chat <- ellmer::chat_anthropic(
    system_prompt = r"(
      Answer questions about NYC flights in 2013. Use send to compute answers
      with R and the nycflights13 package. Use nycflights13::flights, airlines,
      airports, planes and weather. Join weather by origin and time_hour.
      Delays are minutes. Explain how you handle missing times and cancellations.
      Use base R graphics and keep named results for follow-up questions.
      Report only results you verified. Keep your explanations short.
    )"
  )
  controller <- ellmer::stream_controller()
  turn <- NULL

  observeEvent(input$chat_user_input, {
    if (!length(chat$get_tools())) {
      # The configuration above selects the environment explicitly.
      tools <- withr::with_envvar(
        c(
          MCP_CONSOLE_HOME = recordings,
          ANTHROPIC_API_KEY = NA,
          RETICULATE_PYTHON = NA
        ),
        console_tools(config, project = tempdir(), path = binary)
      )
      chat$register_tools(tools)
    }

    response <- chat$stream_async(
      !!!input$chat_user_input,
      stream = "content",
      tool_mode = "sequential",
      controller = controller
    )
    turn <<- chat_append("chat", show_results(response))
    turn
  })

  session$onSessionEnded(function() {
    controller$cancel()
    if (!is.null(turn)) {
      # ellmer needs its history until the stream settles. Both the history
      # and the result can hold tools, whose finalizers shut down Console.
      release <- function(...) {
        chat <<- NULL
        turn <<- NULL
        later::later(gc)
      }
      promises::then(turn, release, release)
    }
  })
}

shinyApp(ui, server)
