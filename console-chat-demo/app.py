"""A session-scoped Shiny interface to Console and chatlas."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

import duckdb
import sqlglot
from chatlas import ContentToolRequest, ContentToolResult
from chatlas.types import ContentImageInline
from runtime import DATA, MODEL, TABLES, Catalog
from runtime import Session as AnalysisSession
from shiny import App, Inputs, Outputs, Session, reactive, render, req, ui
from shinychat.types import ToolResultDisplay
from yaml12 import format_yaml

HERE = Path(__file__).resolve().parent
LANGUAGES = {"r": "R", "python": "Python", "sql": "SQL"}
LOG = logging.getLogger(__name__)


def sql_tokens(code: str) -> list[bytes]:
    """Keep DuckDB's spelling of literals, operators and comments."""
    source = code.encode()
    tokens = duckdb.tokenize(code)
    result = []
    for index, (start, kind) in enumerate(tokens):
        end = tokens[index + 1][0] if index + 1 < len(tokens) else len(source)
        token = source[start:end].rstrip()
        if kind in (duckdb.token_type.keyword, duckdb.token_type.identifier):
            token = token.lower()
        result.append(token)
    return result


async def formatted(language: str, code: str) -> str:
    """Code in the formatter's style, or unchanged when it does not parse."""
    if language == "sql":
        try:
            pretty = ";\n\n".join(
                sqlglot.transpile(code, read="duckdb", write="duckdb", pretty=True)
            )
        except (sqlglot.ParseError, sqlglot.TokenError):
            return code
        # SQLGlot can rewrite DuckDB syntax, e.g. IN [0, NULL] to IN (0, NULL).
        return pretty if sql_tokens(pretty) == sql_tokens(code) else code
    command = {
        "r": ["air", "format", "--no-configuration", "--stdin-file-path", "cell.R"],
        "python": ["ruff", "format", "--isolated", "--stdin-filename", "cell.py", "-"],
    }[language]
    # The formatters ship in this environment's bin directory.
    process = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).parent / command[0]),
        *command[1:],
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await process.communicate(code.encode())
    return stdout.decode().rstrip("\n") if process.returncode == 0 else code


def fenced(language: str, code: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", code)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{code}\n{fence}"


async def cell(arguments: dict) -> str:
    """Markdown for a send call's note and code, as written and formatted.

    The Format code switch chooses a version with CSS, so it also applies to
    earlier messages without re-rendering them.
    """
    note = arguments.get("note")
    parts = [note] if isinstance(note, str) and note else []
    for language, label in LANGUAGES.items():
        code = arguments.get(language)
        if isinstance(code, str) and code:
            pretty = await formatted(language, code)
            versions = (
                [("code-written", code), ("code-formatted", pretty)]
                if pretty != code
                else [("", code)]
            )
            parts += [
                f'<div class="code-cell {kind}" data-language="{label}">\n\n'
                f"{fenced(language, text)}\n\n</div>"
                for kind, text in versions
            ]
    # Options such as a named session or a timeout explain how the code ran.
    options = {
        key: value
        for key, value in arguments.items()
        if key not in (*LANGUAGES, "note") and value is not None
    }
    if options:
        parts.append(fenced("yaml", format_yaml(options, width=None)))
    return "".join(f"\n\n{part}\n\n" for part in parts)


def create_app(
    binary: Path,
    root: Path,
    private_paths: tuple[Path, ...] = (),
    r: Path | None = None,
    offer_dynamic: bool = True,
) -> App:
    """Create one web server; each browser gets its own Console and chat.

    `offer_dynamic` shows the checkbox that lets a session prepare packages.
    """
    root = root.resolve()
    private_paths = tuple(path.resolve(strict=True) for path in private_paths)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    catalog_files = tempfile.TemporaryDirectory(prefix="catalog-", dir=root)
    catalog = Catalog(Path(catalog_files.name) / "tables.duckdb")
    # Small previews are shared by all viewers; full tables stay in Parquet.
    originals = {}
    for table in TABLES:
        [(total,)] = catalog.connection.execute(
            f"SELECT count(*) FROM {table}"
        ).fetchall()
        originals[table] = {
            "title": table,
            "rows": total,
            "query": f"FROM {table}",
            "data": catalog.connection.execute(f"FROM {table} LIMIT 1000").df(),
        }
    choices = {
        name: f"{name} · {item['rows']:,} rows" for name, item in originals.items()
    }
    suggestions = [
        (
            "SQL",
            "Which airlines have the longest delays?",
            (
                "Which carriers have the worst departure delays from each New York "
                "airport? Use SQL, and account for how many flights each carrier operates."
            ),
            "The agent joins tables and compares groups.",
        ),
        (
            "R",
            "How do delays change through the year?",
            (
                "Use R and ggplot2 to plot the average departure delay for each day "
                "of 2013. Explain the seasonal pattern and the worst days."
            ),
            "The agent plots patterns with ggplot2.",
        ),
        (
            "Python",
            "Can weather help predict a delay?",
            (
                "Join flights to weather in SQL, then use Python to model how "
                "visibility, precipitation and wind relate to departure delays. "
                "Explain the limits."
            ),
            "The agent combines a SQL join with a Python model.",
        ),
    ]
    greeting = ui.TagList(
        ui.div("An agent with R, Python and SQL", class_="welcome-heading"),
        ui.p(
            "Ask a question in plain English. The agent writes and runs code to join "
            "and filter data, draw plots, fit models, and show selected rows or summaries. "
            "It can pass results between R, Python and SQL as the analysis develops.",
            class_="welcome-copy",
        ),
        ui.tags.ul(
            *[
                ui.tags.li(
                    ui.tags.button(
                        ui.span(language + " ", class_="starter-language"),
                        ui.strong(question + " "),
                        ui.span(description, class_="starter-detail"),
                        type="button",
                        class_="suggestion submit",
                        **{"data-suggestion": prompt, "data-runtime": language},
                    )
                )
                for language, question, prompt, description in suggestions
            ],
            class_="starter-prompts",
        ),
        ui.p(
            "Choose a question or ask your own. Follow-ups help you visualize, investigate, or model the data.",
            class_="welcome-copy",
        ),
    )
    app_ui = ui.page_fillable(
        ui.tags.head(
            ui.tags.link(rel="stylesheet", href="styles.css"),
            ui.tags.meta(name="color-scheme", content="light"),
        ),
        ui.tags.header(
            ui.div(
                ui.div(">_", class_="brand-mark", **{"aria-hidden": "true"}),
                ui.div(
                    ui.h1("Console Chat"),
                    ui.p("A data analysis agent with MCP Console"),
                ),
                class_="brand",
            ),
            ui.div(
                ui.span("R + Python + SQL", class_="runtime-badge"),
                ui.output_text("connection_status", inline=True),
                class_="header-status",
                **{"aria-live": "polite"},
            ),
            class_="app-header",
        ),
        ui.layout_columns(
            ui.card(
                ui.card_header(
                    ui.div(
                        ui.span("Your analysis", class_="section-title"),
                        ui.div(
                            ui.input_action_button(
                                "stop",
                                "Stop",
                                class_="btn-sm btn-quiet",
                                title="Stop the current work and discard this runtime and agent session",
                            ),
                            ui.input_action_button(
                                "reset", "New session", class_="btn-sm btn-quiet"
                            ),
                            ui.output_ui("export", inline=True),
                            ui.div(
                                ui.input_switch(
                                    "formatted_code", "Format code", value=True
                                ),
                                title="Format the displayed code for readability. The executed code is unchanged.",
                                class_="package-mode",
                            ),
                            ui.div(
                                ui.input_checkbox(
                                    "dynamic", "Allow package installs", value=False
                                ),
                                title="Applies to the next session. Packages are prepared in its own sandbox; startup can take minutes.",
                                class_="package-mode",
                            )
                            if offer_dynamic
                            else None,
                            class_="chat-actions",
                        ),
                        class_="section-bar",
                    )
                ),
                ui.chat_ui(
                    "chat",
                    greeting=greeting,
                    placeholder="Ask a question about the flights…",
                    height="100%",
                    width="100%",
                    show_history=False,
                    allow_attachments=False,
                    enable_cancel=False,
                ),
                ui.div(ui.output_text("session_info"), class_="session-info"),
                class_="chat-card",
                fill=True,
            ),
            ui.div(
                ui.navset_card_tab(
                    ui.nav_panel(
                        "About the demo",
                        ui.h2("New York flights, 2013"),
                        ui.p(
                            "The agent's runtime has access to five read-only Parquet files "
                            "from nycflights13: 336,776 scheduled flights from Newark, JFK "
                            "and LaGuardia in 2013, plus weather, aircraft, airports and airlines."
                        ),
                        ui.tags.table(
                            ui.tags.caption("Five Parquet files, one table per file"),
                            ui.tags.thead(
                                ui.tags.tr(ui.tags.th("Table"), ui.tags.th("Rows"))
                            ),
                            ui.tags.tbody(
                                *[
                                    ui.tags.tr(
                                        ui.tags.td(name),
                                        ui.tags.td(f"{item['rows']:,}"),
                                    )
                                    for name, item in originals.items()
                                ]
                            ),
                            class_="dataset-table",
                        ),
                        ui.p(
                            "The runtime exposes these files as table views. The agent can "
                            "join, filter and summarize them on demand. Sessions share the files "
                            "instead of loading a full copy into memory for each visitor. "
                            "Query results and objects the agent creates still use memory."
                        ),
                        ui.h3("The agent's workspace"),
                        ui.tags.ul(
                            ui.tags.li(
                                "The agent can run R, Python and SQL in one persistent workspace, "
                                "reuse earlier results and pass objects between languages."
                            ),
                            ui.tags.li(
                                "Each visitor gets a separate agent and sandboxed runtime. "
                                "Several people can work at once on one app server."
                            ),
                            ui.tags.li(
                                "The agent can use installed packages and temporary files. "
                                "The sandbox restricts file writes and networking."
                            ),
                            ui.tags.li(
                                "Each session has its own temporary directory. Other visitors "
                                "using the same service account may be able to read those files."
                            ),
                        ),
                        ui.p(
                            "The agent's code, output and plots appear in the chat. It can also "
                            "present selected rows or summaries in Table views. Download the "
                            "analysis as a Quarto report when you finish."
                        ),
                        value="about",
                    ),
                    ui.nav_panel(
                        "Table views",
                        ui.p(
                            "Ask the agent to show a subset of the data or a summary here. "
                            "Choose a source table or one of the views it has created."
                        ),
                        ui.input_select(
                            "table_view", "View", choices=choices, selected="flights"
                        ),
                        ui.output_ui("data_header"),
                        ui.output_data_frame("data_preview"),
                        ui.output_ui("data_caption"),
                        value="tables",
                    ),
                    id="inspection",
                    selected="about",
                    full_screen=True,
                ),
                ui.p(
                    "Questions, requested data and tool output are sent to the model provider. "
                    "Your session ends when you disconnect or choose New session.",
                    class_="privacy-note",
                ),
                class_="inspection-column",
            ),
            col_widths=(7, 5),
            class_="main-layout",
        ),
        title="Console Chat",
        fillable_mobile=True,
        class_="console-chat-app",
    )

    def server(input: Inputs, output: Outputs, session: Session) -> None:
        chat = ui.Chat("chat", history=False)
        status = reactive.value("Ready")
        identity = reactive.value("Your session starts with your first question")
        # The latest recorded report outlives a stopped session until the next
        # New session, like the messages it accompanies.
        reports = reactive.value({})
        # Keep the bounded previews returned by show_data, not full tables.
        views = reactive.value({})
        backend = None
        active: asyncio.Task | None = None
        maintenance: asyncio.Task | None = None
        failed = False
        ending = False

        def finished(task: asyncio.Task) -> None:
            nonlocal active
            if active is task:
                active = None

        async def reply(prompt: str):
            nonlocal backend, active, failed
            if ending or maintenance is not None:
                yield "The session is closing. Please wait before sending another question."
                return
            if failed:
                yield "Start a new session to continue after this error."
                return
            if active is not None:
                yield "Wait for the current analysis to finish before sending another question."
                return
            active = asyncio.current_task()
            # Stop can cancel ShinyChat while it delivers a yielded chunk.
            # The consumer task can finish before this generator is closed.
            active.add_done_callback(finished)
            try:
                if backend is None:
                    status.set("Starting")
                    with reactive.isolate():
                        dynamic = offer_dynamic and input.dynamic()
                    backend = AnalysisSession(
                        binary, root, catalog, dynamic, private_paths, r
                    )
                    await backend.start()
                    packages = "dynamic packages" if dynamic else "prepared packages"
                    identity.set(
                        f"{MODEL} · {packages}",
                    )
                status.set("Working")
                start = len(backend.chat.get_turns())
                async with contextlib.aclosing(backend.stream(prompt)) as stream:
                    async for chunk in stream:
                        if (
                            isinstance(chunk, (ContentToolRequest, ContentToolResult))
                            and (
                                chunk.name
                                if isinstance(chunk, ContentToolRequest)
                                else chunk.request.name
                            )
                            == "suggest_next"
                        ):
                            # Keep assistant messages on either side of the
                            # hidden tool in separate Markdown paragraphs.
                            if isinstance(chunk, ContentToolResult):
                                yield "\n\n"
                            continue
                        if isinstance(chunk, ContentToolRequest):
                            # Show the submitted code itself; the result card
                            # below holds the output.
                            # Chatlas can return argument errors to the model.
                            # Only format source that was actually supplied.
                            args = chunk.arguments
                            if isinstance(args, dict):
                                if chunk.name == "show_data":
                                    args = {"sql": args.get("query")}
                                async with backend.turn_timeout():
                                    display = await cell(args)
                                if display:
                                    yield display
                        elif (
                            isinstance(chunk, ContentToolResult)
                            and chunk.request.name == "show_data"
                        ):
                            if chunk.error is None:
                                with reactive.isolate():
                                    shown = chunk.extra
                                    key = "query:" + shown["title"]
                                    saved = {**views.get(), key: shown}
                                    views.set(saved)
                                    ui.update_select(
                                        "table_view",
                                        choices={
                                            **choices,
                                            **{k: v["title"] for k, v in saved.items()},
                                        },
                                        selected=key,
                                    )
                                    ui.update_navset("inspection", selected="tables")
                                # The panel's query runs outside Console, so the
                                # report keeps it as prose rather than a chunk.
                                async with backend.turn_timeout():
                                    await backend.send(
                                        note=f"**Shown in Table views:** {chunk.extra['title']}\n\n"
                                        + fenced("sql", chunk.extra["query"])
                                    )
                            chunk.extra = {
                                "display": ToolResultDisplay(
                                    title="Shown in Table views"
                                    if chunk.error is None
                                    else "Table query failed",
                                    show_request=False,
                                )
                            }
                            yield chunk
                        elif isinstance(chunk, ContentToolResult):
                            # Keep captions beside their plots, including when
                            # one cell emits several figures. Chatlas retains
                            # the original result for the model.
                            if isinstance(chunk.value, ContentImageInline):
                                yield chunk.value
                                continue
                            if isinstance(chunk.value, list):
                                for part in chunk.value:
                                    if isinstance(part, ContentImageInline):
                                        yield part
                                    else:
                                        yield (
                                            "\n\n" + fenced("text", str(part)) + "\n\n"
                                        )
                                continue
                            language = next(
                                (
                                    x
                                    for x in LANGUAGES
                                    if isinstance(chunk.request.arguments, dict)
                                    and isinstance(chunk.request.arguments.get(x), str)
                                ),
                                None,
                            )
                            # Display metadata leaves the model's rich result intact.
                            chunk.extra = {
                                "display": ToolResultDisplay(
                                    title=f"{LANGUAGES[language]} output"
                                    if language
                                    else "Console output",
                                    markdown=fenced("text", str(chunk.value)),
                                    show_request=False,
                                )
                            }
                            yield chunk
                        else:
                            yield chunk
                # Keep distinct assistant messages in separate Markdown paragraphs.
                answer = "\n\n".join(
                    turn.text.strip()
                    for turn in backend.chat.get_turns()[start:]
                    if turn.role == "assistant" and turn.text.strip()
                )
                try:
                    reports.set(await backend.reports(answer))
                except (TimeoutError, OSError):
                    LOG.exception("Could not collect the recorded report")
                    reports.set({})
                    yield "\n\nThe recording is incomplete. This report is unavailable."
                for kind, language, question in backend.suggestions:
                    label = {
                        "visualize": "Visualize",
                        "investigate": "Investigate",
                        "method": "Model",
                    }[kind]
                    next_prompt = f"Use {language} as the main language. {question}"
                    if kind == "visualize":
                        next_prompt += f"\n\nInclude a plot drawn in {language}."
                    # Suggestions are enhanced by ShinyChat's Markdown renderer.
                    # A raw HTML stream block would display an inert span.
                    yield (
                        "\n\n"
                        + str(
                            ui.tags.button(
                                ui.span(
                                    ui.span(label, class_="next-category"),
                                    ui.span(
                                        language,
                                        class_="next-language",
                                        title="Preferred language",
                                    ),
                                    class_="next-heading",
                                ),
                                ui.span(question, class_="next-question-text"),
                                type="button",
                                class_="suggestion submit next-question",
                                **{
                                    "data-suggestion": next_prompt,
                                    "data-runtime": language,
                                    "data-kind": kind,
                                },
                            )
                        )
                        + "\n\n"
                    )
                status.set("Ready")
            except asyncio.CancelledError:
                raise
            except Exception as error:
                LOG.exception("Analysis session failed")
                failed = True
                status.set("Error")
                if backend is not None:
                    await backend.close()
                    backend = None
                yield f"The analysis could not complete ({type(error).__name__}). Start a new session to retry."

        @chat.on_user_submit
        async def submit(prompt: str) -> None:
            # Shiny consumes this iterator in an ExtendedTask so startup and
            # model/tool calls do not block other interactions or clients.
            await chat.append_message_stream(reply(prompt))

        async def retire(clear: bool, disconnected: bool = False) -> None:
            nonlocal backend, failed, maintenance
            try:
                task = active
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                if backend is not None:
                    await backend.close()
                    backend = None
                failed = False
                if not disconnected:
                    if clear:
                        await chat.clear_messages(greeting=False)
                        reports.set({})
                        views.set({})
                        ui.update_select(
                            "table_view", choices=choices, selected="flights"
                        )
                        ui.update_navset("inspection", selected="about")
                    else:
                        message = (
                            "Stopped. This runtime and agent conversation were discarded. "
                            "Your next question starts a fresh session; the earlier messages remain here for reference."
                        )
                        await chat.append_message(message)
                    identity.set("A new session starts with your next question")
                    status.set("Ready")
            except Exception:
                failed = True
                LOG.exception("Could not close analysis session")
                if not disconnected:
                    status.set("Error")
                    await chat.append_message(
                        "Could not close the session. Try New session again."
                    )
                else:
                    raise
            finally:
                maintenance = None

        @reactive.effect
        @reactive.event(input.stop)
        def stop() -> None:
            nonlocal maintenance
            if maintenance is None:
                status.set("Stopping")
                maintenance = asyncio.create_task(retire(clear=False))

        @reactive.effect
        @reactive.event(input.reset)
        def reset() -> None:
            nonlocal maintenance
            if maintenance is None:
                status.set("Starting")
                maintenance = asyncio.create_task(retire(clear=True))

        async def cleanup() -> None:
            nonlocal ending
            ending = True
            if maintenance is not None:
                await maintenance
            await retire(clear=False, disconnected=True)

        session.on_ended(cleanup)

        @reactive.effect
        def controls() -> None:
            current = status.get()
            ui.update_action_button(
                "stop", disabled=current not in ("Starting", "Working")
            )
            ui.update_action_button("reset", disabled=current == "Stopping")

        @render.text
        def connection_status() -> str:
            return status.get()

        @render.text
        def session_info() -> str:
            return identity.get()

        @reactive.calc
        def selected_view():
            key = input.table_view()
            if key in originals:
                return originals[key]
            saved = views.get()
            req(key in saved)  # The select input settles after New session clears it.
            return saved[key]

        @render.ui
        def data_header():
            shown = selected_view()
            return ui.div(
                ui.h2(shown["title"]),
                ui.tags.details(
                    ui.tags.summary("View SQL query"),
                    ui.pre(ui.code(shown["query"], class_="language-sql")),
                ),
                class_="view-heading",
            )

        @render.data_frame
        def data_preview():
            shown = selected_view()
            return render.DataGrid(
                shown["data"], width="100%", filters=True, summary=True
            )

        @render.ui
        def data_caption():
            shown = selected_view()
            displayed, total = len(shown["data"]), shown["rows"]
            text = (
                f"{total:,} rows"
                if displayed == total
                else f"First {displayed:,} of {total:,} rows"
            )
            return ui.p(
                text
                + ". Table filters apply to this preview; ask the agent to filter the full dataset.",
                class_="data-caption",
            )

        @reactive.calc
        def downloadable():
            return reports.get() if status.get() in ("Ready", "Error") else {}

        @render.ui
        def export():
            if not downloadable():
                return None
            return ui.download_button(
                "download_analysis",
                "Download last completed report"
                if status.get() == "Error"
                else "Download report",
                class_="btn-sm btn-quiet",
                title="Download a zip containing a Quarto (.qmd) report and its Parquet data",
            )

        @render.download_button(
            filename="console-chat-analysis.zip", media_type="application/zip"
        )
        def download_analysis():
            snapshot = req(downloadable())
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, report in snapshot.items():
                    archive.writestr(f"console-chat-analysis/{name}", report)
                for table in TABLES:
                    archive.write(
                        DATA / f"{table}.parquet",
                        f"console-chat-analysis/nycflights13/{table}.parquet",
                    )
            yield buffer.getvalue()

    app = App(app_ui, server, static_assets=HERE / "www")

    @app.on_shutdown
    def cleanup_catalog() -> None:
        catalog.connection.close()
        catalog_files.cleanup()

    return app


binary = os.environ.get("CONSOLE_CHAT_BINARY") or shutil.which("mcp-console")
if binary is None:
    raise RuntimeError(
        "Install mcp-console or set CONSOLE_CHAT_BINARY to its executable."
    )

app = create_app(
    root=Path(os.environ.get("CONSOLE_CHAT_RUNTIME", HERE / ".runtime" / "server")),
    binary=Path(binary),
    private_paths=[
        Path(x) for x in json.loads(os.environ.get("CONSOLE_CHAT_PRIVATE_PATHS", "[]"))
    ],
    r=Path(os.environ["CONSOLE_CHAT_R"]) if os.environ.get("CONSOLE_CHAT_R") else None,
    offer_dynamic=os.environ.get("CONSOLE_CHAT_DYNAMIC_PACKAGES", "1") == "1",
)
