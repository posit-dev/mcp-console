# Build a Shiny app with ellmer

This [Shiny app](../examples/shiny-ellmer/app.R) lets visitors use R to explore the 336,776 flights scheduled to leave New York City in 2013.
[ellmer](https://ellmer.tidyverse.org/) talks to the model, Console runs its R code, and [shinychat](https://posit-dev.github.io/shinychat/r/) displays the results.

Try **Traffic** to plot monthly flight counts.
Then ask the assistant to reuse the counts it saved.

> Using `monthly`, which month had the most flights per day?

You should get July, with 29,425 scheduled departures, about 949 per day.
Expand **R code** below a result to see how it was calculated.
**New chat** starts over with an empty workspace.

<figure>
<img class="img-fluid border rounded" src="images/shiny-flights.png" alt="The chat shows a bar chart of scheduled departures by month and a control to reveal the R code." width="520">
<figcaption>Console drew this plot in R. The model response is scripted.</figcaption>
</figure>

## Run locally

Save [app.R](../examples/shiny-ellmer/app.R) and [requirements.txt](../examples/shiny-ellmer/requirements.txt) in a directory called `shiny-ellmer`.
The app uses R for both Shiny and the analysis.
The Python wheel supplies the Console executable and its sandbox companion.
To [run without Python](#run-without-python), save just `app.R`, install the R packages in step 1 and use the standalone archive.

**Use a dedicated account with access only to files you are willing to share.** The [read-only sandbox](SANDBOX.md) allows host file reads.
The app blocks some credential paths and its recordings, restricts networking and gives evaluated code private temporary space for writes.
Separate sessions keep R objects independent, but do not isolate files readable by the same account.
Review the paths in `private` before running the app.

1. Install the R packages in the library you will publish from.
   Use shinychat 0.5.0 or later.
   The `mcp.console` package brings in ellmer, and `nycflights13` supplies the flights, airlines, airports, planes and weather tables.

   ```r
   install.packages("pak")
   pak::pak(c(
     "github::posit-dev/mcp-console/r@v0.4.0",
     "bslib",
     "coro",
     "htmltools",
     "later",
     "nycflights13",
     "promises",
     "rsconnect",
     "shiny",
     "shinychat",
     "withr"
   ))
   ```

2. From the directory containing `shiny-ellmer/`, create a virtual environment alongside the app.
   Use CPython 3.11 or newer with a [shared Python library](RUNTIME_CONFIGURATION.md#use-an-existing-environment).
   If you plan to publish, choose a Python version available on Posit Connect.
   These commands use Python 3.13 on macOS or Linux.

   ```sh
   python3.13 -m venv .venv
   .venv/bin/python -m pip install -r shiny-ellmer/requirements.txt
   ```

3. Set `ANTHROPIC_API_KEY` in the environment that starts Shiny.
   Keep credentials outside the app directory.
   Anthropic receives messages, tool calls and results, including plots.
4. Start R in the same parent directory.
   The app looks for `mcp-console` beside the Python interpreter you select.

   ```r
   Sys.setenv(RETICULATE_PYTHON = file.path(getwd(), ".venv/bin/python"))
   shiny::runApp("shiny-ellmer")
   ```

## How the pieces fit together

Create the chat inside Shiny's `server` function so each browser session gets a separate conversation.
On the first question the app calls [`console_tools()`](https://posit-dev.github.io/mcp-console/r/reference/console_tools/) and registers the tools with that chat.
Each chat starts its own Console server and reuses the connection for later questions.
The model can use `session` to open a separate R workspace within that chat, `stdin` to answer an R prompt, and `note` to annotate the [recording](RECORDING.md).

The [configuration](R.md#choose-the-workspace-and-settings) exposes only R, skips native R startup files and uses preinstalled packages.
The worker gets Shiny's library paths through `R_LIBS`.
If you change datasets, reference the new package in the app so `rsconnect` can discover it, and update the system prompt to describe the data.

The app streams ellmer content and runs tool calls sequentially so each cell can use the preceding cell's results.
On disconnect, the app asks ellmer to cancel the stream.
Ellmer checks for cancellation when the next chunk arrives.
The app releases the chat and its tools once the turn settles.
Console records notes, code, input and output without redaction under the Shiny process's temporary directory.
Those files can outlive an individual chat.

## Deploy on Posit Connect

Connect can install Console from `requirements.txt` with the app.
Your administrator doesn't need to install Console on each host.
If the server only provides R, follow [Run without Python](#run-without-python).
For the Shiny for Python example with chatlas, see [Deploy a Shiny app on Posit Connect](PYTHON.md#deploy-a-shiny-app-on-posit-connect).

### Check the server

These steps assume a Linux server with local execution and a [publishing account configured in R](https://docs.posit.co/connect/user/publishing-r/).
Check that the host allows [Console's Linux sandbox](LINUX_COMPATIBILITY.md#host-and-container-setup), including unprivileged user namespaces.
Connect needs a compatible version of R and access to the R package sources, including the GitHub repository for `mcp.console`.
For the wheel, Connect also needs CPython 3.11 or newer with a [shared Python library](RUNTIME_CONFIGURATION.md#use-an-existing-environment) and access to `mcp-console` on PyPI.
By default, Connect [matches the major and minor versions](https://docs.posit.co/connect/admin/python/#python-version-matching) of the interpreter in `.venv` (3.13 in this example).

### Publish from R

From the directory containing `shiny-ellmer/` and `.venv/`, give [rsconnect](https://rstudio.github.io/rsconnect/reference/deployApp.html) the local Python interpreter and both app files.
The R client depends on reticulate, so rsconnect can describe [both environments](https://docs.posit.co/connect/how-to/deploy-r-content-that-uses-python-with-reticulate/index.html) in the deployment manifest.

```r
rsconnect::deployApp(
  appDir = "shiny-ellmer",
  appFiles = c("app.R", "requirements.txt"),
  python = file.path(getwd(), ".venv/bin/python"),
  appName = "nyc-flights",
  launch.browser = FALSE
)
```

Connect sets `RETICULATE_PYTHON` to the interpreter in the app's environment.
Leave `MCP_CONSOLE_BIN` unset so the app uses the executable installed there.

### Configure and check the app

Open the content's [Runtime settings](https://docs.posit.co/connect/user/content-settings/) before inviting viewers.

- Attach an [Anthropic integration](https://docs.posit.co/connect/user/oauth-integrations/) or set `ANTHROPIC_API_KEY` as a content environment variable.
  If the integration uses Connect's AI Gateway, leave its injected key and base URL in place.
- Start with **Max connections per process** set to 1.
  Model responses stream asynchronously, but a Console tool call can block other visitors in the same Shiny process.
  Size **Max processes** for the memory and CPU available.

Restrict access to the intended viewers.
Open the app and try **Traffic** and the follow-up above.
That checks the provider, the sandbox, the restored data package and the persistent R session.
If the greeting loads but the first question fails, check the Connect logs.
Console starts on the first question.

## Run without Python

Use the same `app.R`, R packages and model credentials as in [Run locally](#run-locally).
On macOS or Linux, extract the [Console 0.4.0 standalone archive](https://github.com/posit-dev/mcp-console/releases/tag/v0.4.0) outside the app directory.
Keep `bin/`, `libexec/` and `share/` together.
Check that `uv` is absent from the Shiny process's `PATH`.
When Console 0.4.0 finds `uv`, it tries to prepare Python over the restricted network.
The [development version](RUNTIME_CONFIGURATION.md#python-environment-selection) skips this step for R-only sessions.

For local use, select the standalone executable before starting Shiny.
`MCP_CONSOLE_BIN` takes precedence over `RETICULATE_PYTHON`.

```r
Sys.setenv(MCP_CONSOLE_BIN = "/path/to/bin/mcp-console")
shiny::runApp("shiny-ellmer")
```

For Connect, check the [Linux sandbox and R requirements](#check-the-server) and ask your administrator to extract the archive on each execution host.
The content account needs to execute `bin/mcp-console` and the helpers in `libexec/`.
Publish only `app.R` and disable Python detection for this deployment.

```r
withr::with_options(
  list(rsconnect.python.enabled = FALSE),
  rsconnect::deployApp(
    appDir = "shiny-ellmer",
    appFiles = "app.R",
    appName = "nyc-flights",
    launch.browser = FALSE
  )
)
```

Set `MCP_CONSOLE_BIN` in the content's Runtime settings to the server path, such as `/opt/mcp-console/bin/mcp-console`.
Then [configure and check the app](#configure-and-check-the-app).
